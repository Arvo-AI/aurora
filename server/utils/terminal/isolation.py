"""Shared execution-mode policy for terminal command runners."""
import os


SAFE_ENV_KEYS = frozenset({
    "PATH", "HOME", "USER", "SHELL", "TERM", "LANG", "LC_ALL", "LC_CTYPE", "TZ",
    "HOSTNAME", "PWD", "LOGNAME", "ENABLE_POD_ISOLATION", "TMPDIR", "TEMP", "TMP",
    "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE",
})


def pod_isolation_enabled() -> bool:
    # On when unset or "true", as in earlier releases; any other value turns it off.
    return os.getenv("ENABLE_POD_ISOLATION", "true").strip().lower() == "true"


def terminal_environment() -> dict[str, str]:
    return {key: os.environ[key] for key in SAFE_ENV_KEYS if key in os.environ}
