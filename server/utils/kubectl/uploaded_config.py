"""Validate portable kubeconfigs before storage and select a pinned endpoint before use."""
import ipaddress
import os
import socket
from contextvars import ContextVar
from urllib.parse import urlsplit, urlunsplit

import yaml

MAX_BYTES = 500 * 1024
_FIELDS = {
    "cluster": {"server", "certificate-authority-data", "tls-server-name", "disable-compression",
                "insecure-skip-tls-verify"},
    "context": {"cluster", "user", "namespace"},
    "user": {"token", "username", "password", "client-certificate-data", "client-key-data"},
}
# Settings that read a file or run a program on the machine the kubeconfig came from.
_LOCAL_FILES = {"tokenFile", "client-certificate", "client-key", "certificate-authority"}
_HELPERS = {"exec", "auth-provider"}
_AGENT_HINT = "Connect this cluster with the Aurora cluster agent, or upload a kubeconfig that holds a service-account token"


_reason = ContextVar("kubeconfig_refusal", default=None)


def upload_enabled() -> bool:
    """Kubeconfig upload is off unless the operator turned it on, and it needs terminal pods.

    A saved kubeconfig is only ever used from a fresh, credential-free terminal pod, so
    without pod isolation there is nowhere to run it and the feature stays off.
    """
    from utils.terminal.isolation import pod_isolation_enabled
    return os.getenv("KUBECONFIG_UPLOAD_ENABLED", "false").strip().lower() == "true" and pod_isolation_enabled()


def _refused(message):
    """Record why a kubeconfig is turned down. Callers show this text, never an exception's."""
    _reason.set(message)
    return ValueError(message)


def _refusal(kind, name, fields):
    """Say which setting is refused and what to do about it."""
    extra = {str(key) for key in fields} - _FIELDS[kind]
    helpers = extra & _HELPERS
    if helpers:
        settings = fields.get(min(helpers))
        program = settings.get("command") if isinstance(settings, dict) else None
        ran = f" (`{program.rsplit('/', 1)[-1][:40]}`)" if isinstance(program, str) and program else ""
        return (f"User '{name}' signs in by running a helper program{ran}, the default for EKS, GKE and AKS. "
                f"Aurora does not run programs named in an uploaded kubeconfig. {_AGENT_HINT}.")
    files = extra & _LOCAL_FILES
    if files:
        return (f"The {kind} '{name}' points to a file on your machine ({min(files)}). "
                "Run `kubectl config view --flatten --minify` to inline certificates, "
                "and use a token value in place of a token file.")
    return (f"Unsupported {kind} setting '{min(extra)}' on '{name}'. "
            "Use inline credentials and certificate data.")


def public_server(url):
    if not isinstance(url, str) or any(ord(ch) <= 32 or ch in "\\%?#" for ch in url):
        raise _refused("Invalid cluster server URL")
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username is not None:
        raise _refused("Use an HTTPS cluster endpoint without embedded credentials")
    try:
        host, port = parsed.hostname, parsed.port or 443
    except ValueError as exc:
        raise _refused("Invalid cluster server URL") from exc
    try:
        records = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError) as exc:
        raise _refused("Cannot resolve the cluster endpoint") from exc
    addresses = [ipaddress.ip_address(r[4][0]) for r in records]
    for ip in addresses:
        if not ip.is_global or ip.is_multicast or ip.is_reserved:
            raise _refused("The cluster endpoint must resolve only to public addresses. "
                             "A private cluster needs the Aurora cluster agent")
        if ip.version == 6 and (ip not in ipaddress.ip_network("2000::/3") or ip.sixtofour or ip.teredo):
            raise _refused("The cluster endpoint must use public unicast addresses")
    if not addresses:
        raise _refused("Cannot resolve the cluster endpoint")
    ip = addresses[0]
    authority = f"[{ip}]:{port}" if ip.version == 6 else f"{ip}:{port}"
    return host, urlunsplit(("https", authority, parsed.path, "", ""))


def _entries(data, kind):
    rows = data.get(kind + "s")
    if not isinstance(rows, list) or len(rows) > 128:
        raise _refused(f"Invalid {kind} list")
    entries = {}
    for entry in rows:
        if not isinstance(entry, dict) or set(entry) != {"name", kind}:
            raise _refused(f"Invalid {kind} entry")
        name, fields = entry["name"], entry[kind]
        if not isinstance(name, str) or not name or name in entries:
            raise _refused(f"Invalid or duplicate {kind} name")
        if not isinstance(fields, dict):
            raise _refused(f"Invalid {kind} entry")
        if fields.keys() - _FIELDS[kind]:
            raise _refused(_refusal(kind, name, fields))
        for key, value in fields.items():
            if key in ("disable-compression", "insecure-skip-tls-verify"):
                if type(value) is not bool or (key == "insecure-skip-tls-verify" and value):
                    raise _refused("Cluster TLS verification must remain enabled")
            elif not isinstance(value, str) or "\0" in value:
                raise _refused(f"Invalid {kind} setting")
        entries[name] = dict(fields)
    return entries


def parse_config(content, selected_context=None):
    if not isinstance(content, str) or len(content.encode()) > MAX_BYTES:
        raise _refused("Invalid kubeconfig size")
    try:
        data = yaml.safe_load(content)
    except (yaml.YAMLError, RecursionError) as exc:
        raise _refused("Invalid kubeconfig YAML") from exc
    if not isinstance(data, dict) or data.get("kind", "Config") != "Config" or data.get("apiVersion", "v1") != "v1":
        raise _refused("Expected a v1 kubeconfig")
    clusters, users, contexts = (_entries(data, kind) for kind in ("cluster", "user", "context"))
    if not contexts:
        raise _refused("No contexts supplied")
    for ctx in contexts.values():
        if ctx.get("cluster") not in clusters or (ctx.get("user") and ctx["user"] not in users):
            raise _refused("Context references an unknown cluster or user")
    current = selected_context or data.get("current-context", "")
    if current and (not isinstance(current, str) or current not in contexts):
        raise _refused("Unknown kubeconfig context")
    if selected_context is not None:
        if not selected_context:
            raise _refused("Cluster context is required")
        ctx = contexts[selected_context]
        contexts = {selected_context: ctx}
        clusters = {ctx["cluster"]: clusters[ctx["cluster"]]}
        users = {ctx["user"]: users[ctx["user"]]} if ctx.get("user") else {}
    for cluster in clusters.values():
        hostname, pinned = public_server(cluster.get("server"))
        if selected_context is not None:
            cluster["server"] = pinned
            cluster["tls-server-name"] = cluster.get("tls-server-name") or hostname
    result = {"apiVersion": "v1", "kind": "Config", "current-context": current}
    for kind, entries in (("cluster", clusters), ("user", users), ("context", contexts)):
        result[kind + "s"] = [{"name": name, kind: fields} for name, fields in entries.items()]
    return result


def check_config(content, selected_context=None):
    """Return (config, None), or (None, reason) with a reason written for the person who uploaded it."""
    _reason.set(None)
    try:
        return parse_config(content, selected_context), None
    except ValueError:
        return None, _reason.get() or "Invalid kubeconfig"
