"""Options that choose where a command connects, or who it acts as.

A read that carries one sends Aurora's own credential to an address the command
names: `kubectl get pods --server=https://elsewhere`. Saved checks
(services/detection/execution.py) refuse all of them. Ask mode
(read_only_classifier.py) refuses them for the CLI they belong to, because the
same name can be ordinary elsewhere (`az sql db list --server db1`).
"""

KUBECTL_FLAGS = frozenset({
    "--server", "--kubeconfig", "--kuberc", "--proxy-url",
    "--token", "--username", "--password", "--as", "--as-group", "--as-uid",
    "--client-certificate", "--client-key", "--certificate-authority", "--tls-server-name",
    "--insecure-skip-tls-verify",
})
CLOUD_FLAGS = frozenset({
    "--no-verify-ssl", "--ca-bundle", "--cert-bundle",  # aws, oci
    "--endpoint-url", "--api-endpoint-overrides",  # aws, gcloud
    "--impersonate-service-account", "--access-token-file", "--flags-file",  # gcloud
})
BQ_FLAGS = frozenset({
    "--api", "--apilog", "--universe_domain", "--discovery_file", "--flagfile", "--bigqueryrc",
    "--proxy_address", "--proxy_port", "--proxy_username", "--proxy_password",
    "--disable_ssl_validation", "--ca_certificates_file", "--mtls",
    "--oauth_access_token", "--credential_file", "--application_default_credential_file",
    "--service_account", "--service_account_credential_file", "--service_account_private_key_file",
    "--use_gce_service_account", "--use_google_auth", "--use_gcloud_config",
})
TARGET_FLAGS = KUBECTL_FLAGS | CLOUD_FLAGS | BQ_FLAGS | {"--endpoint"}  # oci
# helm names its own after kubectl's: --kube-apiserver, --kube-token, --kube-as-user, ...
HELM_PREFIX = "--kube-"
# OpenShift's CLI is kubectl with commands added.
KUBECTL_CLIS = frozenset({"kubectl", "oc"})
# These CLIs take any unambiguous start of an option's name: `--e https://elsewhere`.
_SHORTENED_FLAGS = {
    "aws": ("--endpoint-url", "--no-verify-ssl", "--ca-bundle"),
    "gsutil": ("--impersonate-service-account", "--option"),
}
# Per CLI: the one-letter options that take no value, and the ones that are
# refused. In a cluster (`-As x`) the letter after a valueless one is another
# option; any other letter takes the rest of the word as its value.
SHORTHANDS = {
    "kubectl": ("AwRitqh", "s"),  # --server; to az, -s is --subscription
    # -i acts as another service account; -o overrides a boto setting (host, proxy)
    "gsutil": ("dD?mqv", "io"),
}


def shortened_target_flag(flag: str, cli: str) -> str:
    """The refused option of *cli* that *flag* is the start of, or ''."""
    if len(flag) < 3 or not flag.startswith("--"):
        return ""
    return next((name for name in _SHORTENED_FLAGS.get(cli, ()) if name.startswith(flag)), "")


def shorthands(cli: str, words) -> tuple:
    """SHORTHANDS for the command *words* of *cli*."""
    if cli not in KUBECTL_CLIS:
        return SHORTHANDS.get(cli, ("", ""))
    valueless, refused = SHORTHANDS["kubectl"]
    # In `logs`, -f and -p take no value (--follow, --previous). Elsewhere they do.
    return (valueless + "fp" if "logs" in words else valueless), refused


def refused_shorthand(word: str, valueless: str, refused: str) -> str:
    """The one-letter option of *refused* that *word* sets, or '': `-s`, `-shttps://host`, `-As host`."""
    if not word.startswith("-") or word.startswith("--"):
        return ""
    for letter in word[1:]:
        if letter in refused:
            return "-" + letter
        if letter not in valueless:
            return ""  # it takes the rest of the word as its value
    return ""
