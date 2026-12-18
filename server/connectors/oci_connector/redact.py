"""Remove secret values from the JSON an `oci` read prints.

Many reads return a secret beside the state they report: a volume attachment
carries its CHAP secret, a virtual circuit its BGP key, a function its
configuration, an instance its `user_data`. Refusing each such command would
cost the reads an investigation starts with, so the values are removed from the
result and the rest is kept.

This only works for a result whose fields someone has looked at, which is why
the connector reads a fixed list of services (`CONNECTOR_SERVICES` in
utils/security/oci_cli_grammar.py). A test walks every field those services can
return, in the installed CLI, and fails on a free-form map or a field described
as a secret that is neither removed here nor named there as looked at
(tests/connectors/oci/test_oci_cli_contract.py).

Applied at every depth:

- A field whose name says it is a secret (`chap-secret`, `bgp-md5-auth-key`,
  `token`, `DB_PASSWORD`, an `Authorization` header) loses its value.
- A free-form field where people keep secrets under any name (a function's
  `config`, a container's environment and arguments, an instance's metadata,
  Resource Manager variables and Terraform outputs, the headers a health
  check sends) keeps its names and loses every value. These are listed by service, because
  `metadata` and `value` are ordinary structured fields elsewhere.
- An address that can carry a token in its path (a notification
  subscription's webhook) keeps its scheme and host.
- In any other text: a private key block is removed whole, a URL loses the
  password written into it (`postgres://app:...@db`) and the value of a
  query parameter named as a secret (`?api_key=...`), the path of a
  pre-authenticated Object Storage request loses its token, and SQL loses
  the password after `IDENTIFIED BY`.

Numbers, booleans and nulls stay in a field named as a secret:
`is-password-required: true` and `chap-secret: null` tell an investigator
something and reveal nothing. In a free-form field only nulls stay. A field
that only points at a secret (`secret-id`, `password-secret-id`) stays too.

A secret stored in an ordinary field, such as a description, a tag or a
firewall rule's condition, is not recognised. The IAM policy is what keeps
such a resource from being read.
"""

from __future__ import annotations

import re

REMOVED = "[removed by Aurora]"

# `bgpMd5AuthKey`, `bgp-md5-auth-key` and `BGP_MD5_AUTH_KEY` all give the same words.
_WORDS = re.compile(r"[A-Z]?[a-z0-9]+|[A-Z]+(?![a-z])")
# Anywhere in the name, however it is split (`adminPassword`, `dbpasswd`, `pass-phrase`).
_SECRET_PARTS = ("password", "passwd", "secret", "token", "passphrase", "credential", "keytab")
# The whole name, as its words joined by hyphens.
_SECRET_NAMES = frozenset({"authorization", "proxy-authorization", "cookie", "set-cookie", "pwd", "psk",
                           "auth-header", "auth-headers", "user-data"})
# Object Storage returns an object's user metadata as `opc-meta-<name>` headers.
_SECRET_PREFIX = "opc-meta-"
# `key` and `url` name identifiers and addresses far more often than secrets
# (`region-key`, `object-key`, `console-url`), so each counts only beside a
# word that says what kind it is. A pre-authenticated request URL is a
# credential by itself. A public key is not a secret.
_KINDS = (
    ({"key", "keys"}, {"private", "auth", "api", "access", "account", "shared", "signing", "license",
                       "md5", "activation", "installation", "integration", "master", "server", "ssh",
                       "entitlement"}),
    ({"url", "uri"}, {"par", "webhook"}),
)
# A field that points at a secret, not one that holds it.
_REFERENCES = frozenset({"id", "ids", "ocid", "ocids"})

# Free-form fields whose every value is removed, by the first word of the
# command. Names are written as the CLI prints them; a name inside a free-form
# map keeps the API's own spelling (`extendedMetadata`) and is matched by its words.
USER_SETTINGS = {
    # The header and query values a gateway adds to what it sends a backend.
    "api-gateway": {"values"},
    "audit": {"metadata", "extended-metadata", "environment-variables", "variables"},
    "ce": {"node-metadata", "configurations"},
    "compute": {"metadata", "extended-metadata", "ipxe-script"},
    "compute-management": {"metadata", "extended-metadata", "ipxe-script"},
    "container-instances": {"environment-variables", "command", "arguments", "headers", "configs"},
    # The values bound into a SQL job.
    "database-management": {"values"},
    # What a recovery plan step sends a function, and the command line a step runs.
    "disaster-recovery": {"request-body", "script-command"},
    "fn": {"config"},
    # Kafka client settings (`sasl.jaas.config` carries a password) and the extra
    # parameters of a database connection string. The rest are only accepted when
    # a connection is written, and are listed in case a read ever returns them.
    "goldengate": {"consumer-properties", "producer-properties", "additional-attributes", "properties",
                   "ssl-key", "key-store", "trust-store", "wallet", "ssl-client-keystash",
                   "ssl-client-keystoredb", "tls-certificate-key-file"},
    "health-checks": {"headers"},
    "iam": {"freeform-attributes"},
    "lb": {"value", "prefix", "suffix"},
    # What a TCP or UDP health check sends a backend, which can be a login.
    "nlb": {"request-data"},
    # The command line of a process on a monitored host.
    "opsi": {"command"},
    "logging-search": {"metadata", "extended-metadata", "environment-variables", "variables"},
    "os": {"metadata"},
    # A cache user's ACL string is written in Redis's grammar, password included.
    "redis": {"acl-string"},
    # `attributes` is every property of a resource Terraform manages, and an
    # output is whatever the configuration chose to print, sensitive or not.
    "resource-manager": {"variables", "actual-properties", "expected-properties", "attributes", "output-value"},
}
# Addresses that keep only their scheme and host.
URL_SETTINGS = {
    "fn": {"syslog-url"},
    "ons": {"endpoint"},
    "opsi": {"awr-mailbox-url", "source-mail-box-url"},
}

_PRIVATE_KEY_MARK = "PRIVATE KEY-----"
# `code` is how an Azure Functions URL carries its key, and an OAuth grant.
_QUERY_SECRET = re.compile(r"key|sig|auth|token|secret|passw|pwd|credential|code|jwt|assertion|session|otp|hmac|nonce",
                           re.I)
_SQL_WORD = r"""(?:"[^"]{0,256}"|'[^']{0,256}'|[^\s;,]{1,256})"""


def _without_secret(parameter) -> str:
    return parameter.group(1) + REMOVED if _QUERY_SECRET.search(parameter.group(2)) else parameter.group(0)


def _without_passwords(statement) -> str:
    new, old = statement.groups()
    return new + REMOVED + (old + REMOVED if old else "")


# Secrets recognised by their shape in any text: what the text must contain
# for the search to be worth making, the pattern, what replaces a match. The
# counts keep each search linear.
_SHAPES = (
    # `scheme://user:password@host`, with or without the user, up to the last `@` before the path.
    ("://", re.compile(r"(://[^/\s:@?#]{0,256}):[^/\s?#]{1,1024}@"), r"\1:%s@" % REMOVED),
    # `/p/<token>/n/<namespace>/b/<bucket>/o/<object>`: the token is the credential.
    ("/p/", re.compile(r"(/p/)[^/\s]{16,1024}(/n/)"), r"\g<1>%s\g<2>" % REMOVED),
    # `?api_key=...`: a query parameter is judged by its name, and so is a
    # JDBC URL's `;password=...`.
    ("=", re.compile(r"([?&;]([\w.-]{1,64})=)[^&#;\s]{1,2048}"), _without_secret),
    # SQL that sets a password, as a database records it: the new one, and
    # the old one Oracle asks for after REPLACE.
    ("", re.compile(r"(identified\s{1,8}by\s{1,8}(?:values\s{1,8})?)%s(?:(\s{1,8}replace\s{1,8})%s)?"
                    % (_SQL_WORD, _SQL_WORD), re.I), _without_passwords),
)
_URL_HOST = re.compile(r"([A-Za-z][A-Za-z0-9+.-]{0,30}://)(?:[^/?#@\s]{0,1024}@)?([^/?#@\s]{1,512})(.*)", re.S)


def _hyphenated(field: str) -> list:
    return [word.lower() for word in _WORDS.findall(field)]


def names_a_secret(field: str) -> bool:
    words = _hyphenated(field)
    if not words or words[-1] in _REFERENCES:
        return False
    lowered, joined = field.lower(), "".join(words)
    if "-".join(words) in _SECRET_NAMES or lowered.startswith(_SECRET_PREFIX):
        return True
    if any(part in lowered or part in joined for part in _SECRET_PARTS):
        return True
    if "public" in words:
        return False
    return any(nouns.intersection(words) and kinds.intersection(words) for nouns, kinds in _KINDS)


def _blank(value, scalars: bool = False):
    """*value* with every string in it replaced. Names and nulls stay.

    Numbers and booleans stay too, unless *scalars*: in a free-form setting a
    number can be the secret (a PIN), while `is-password-required: true` beside
    a field named as a secret only says how the resource is set up.
    """
    if isinstance(value, str):
        return REMOVED if value else value
    if isinstance(value, dict):
        return {name: _blank(inner, scalars) for name, inner in value.items()}
    if isinstance(value, list):
        return [_blank(inner, scalars) for inner in value]
    if scalars and isinstance(value, (bool, int, float)):
        return REMOVED
    return value


def _host_only(value):
    """A URL cut down to its scheme and host; anything that is not a URL as it was."""
    if isinstance(value, list):
        return [_host_only(inner) for inner in value]
    match = _URL_HOST.fullmatch(value) if isinstance(value, str) else None
    if not match:
        return _blank(value) if isinstance(value, dict) else value
    scheme, host, rest = match.groups()
    return scheme + host + ("/" + REMOVED if rest.strip("/") else rest)


def _text(value: str) -> str:
    """Ordinary text without the secrets that can be recognised by their shape."""
    if _PRIVATE_KEY_MARK in value:
        return REMOVED
    for mark, shape, replacement in _SHAPES:
        if mark in value:
            value = shape.sub(replacement, value)
    return value


def redact(data, service: str = ""):
    """A copy of *data*, the parsed output of an `oci <service> ...` read, without secret values."""
    settings = USER_SETTINGS.get(service, ())
    addresses = URL_SETTINGS.get(service, ())

    def field(name, value):
        spelled = "-".join(_hyphenated(name))
        if spelled in settings:
            return _blank(value, scalars=True)
        if names_a_secret(name):
            return _blank(value)
        return _host_only(value) if spelled in addresses else walk(value)

    def walk(value):
        if isinstance(value, dict):
            return {name: field(name, inner) for name, inner in value.items()}
        if isinstance(value, list):
            return [walk(inner) for inner in value]
        return _text(value) if isinstance(value, str) else value

    return walk(data)
