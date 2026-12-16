"""Loading and normalising an uploaded OCI API signing key.

Users paste keys in every shape: with CRLF line endings, with literal ``\\n``
sequences from a JSON or .env file, indented, on one line, with Oracle's
trailing ``OCI_API_KEY`` line, or next to the public key. ``load_private_key``
accepts all of those, refuses everything that is not an RSA private key with a
specific message, and re-serialises the key as unencrypted PKCS#8.

Nothing raised or logged here contains key material or the passphrase.
"""

import base64
import hashlib
import re
import textwrap
from dataclasses import dataclass, field

from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from connectors.oci_connector.errors import OciInputError

MAX_KEY_BYTES = 16384
MIN_RSA_BITS = 2048
# An encrypted key names its own key-derivation function and that function's
# cost, and the cost is paid before the passphrase can be checked: a 2 KB key
# asking for 2**31 rounds holds a server thread for minutes. No number in those
# parameters may be larger than this (OpenSSL writes 2048 rounds), and scrypt,
# whose cost is memory, is refused by its object identifier (1.3.6.1.4.1.11591.4.11).
MAX_KDF_ROUNDS = 1_000_000
_SCRYPT = bytes.fromhex("2b06010401da47040b")

_PEM_BEGIN = "-----BEGIN "
_PEM_LABEL_RE = re.compile(r"[A-Z0-9 ]{1,40}")
_FINGERPRINT_RE = re.compile(r"[0-9a-f]{32}|([0-9a-f]{2}:){15}[0-9a-f]{2}")
# Control characters other than tab/newline/carriage return, and the Unicode
# replacement character a lossy byte decode leaves behind.
_BINARY_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\ufffd]")
_SSH_KEY_TYPES = ("ssh-rsa", "ssh-ed25519", "ssh-dss", "ecdsa-sha2-")
_PUBLIC_LABELS = {"PUBLIC KEY", "RSA PUBLIC KEY"}
_CERT_LABELS = {"CERTIFICATE", "TRUSTED CERTIFICATE", "X509 CERTIFICATE"}


@dataclass(frozen=True)
class LoadedKey:
    private_key_pem: str = field(repr=False)  # keep the PEM out of tracebacks and debug output
    fingerprint: str


def _colon_pairs(hex_digits: str) -> str:
    return ":".join(hex_digits[i:i + 2] for i in range(0, len(hex_digits), 2))


def fingerprint_of_public_key(public_key) -> str:
    """OCI fingerprint: MD5 of the DER SubjectPublicKeyInfo, as colon-separated hex pairs."""
    der = public_key.public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    return _colon_pairs(hashlib.md5(der, usedforsecurity=False).hexdigest())


def normalize_fingerprint(value: str) -> str:
    """Accept upper case and missing colons; return the lowercase colon form."""
    text = value.strip().lower()
    if not _FINGERPRINT_RE.fullmatch(text):
        raise OciInputError("invalid_fingerprint")
    return _colon_pairs(text.replace(":", ""))


def _normalise_text(text: str) -> str:
    text = text.replace("\ufeff", "").strip().strip("\"'").strip()
    text = text.replace("\\r\\n", "\n").replace("\\n", "\n").replace("\\r", "\n")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return "\n".join(line.strip() for line in text.split("\n"))


def _rewrap_body(raw_body: str) -> str:
    """Rebuild a PEM body: keep RFC 1421 header lines, re-wrap base64 at 64 columns."""
    lines = [line for line in raw_body.split("\n") if line]
    headers = [line for line in lines if ":" in line]
    if len(lines) == 1 and not headers:
        lines = raw_body.split()  # header, body and footer were on one line
    data = "".join(line.replace(" ", "") for line in lines if ":" not in line)
    wrapped = "\n".join(textwrap.wrap(data, 64)) + "\n" if data else ""
    return "\n".join(headers) + "\n\n" + wrapped if headers else wrapped


def _pem_blocks(text: str) -> list:
    """The (label, raw body) of each PEM block in ``text``.

    Found with ``str.find``, not one regular expression over the whole upload:
    a pattern that can match the body is slow on input written to make it backtrack.
    """
    blocks, at = [], 0
    while (begin := text.find(_PEM_BEGIN, at)) != -1:
        at = begin + len(_PEM_BEGIN)
        label_end = text.find("-----", at)
        label, body_start = text[at:label_end], label_end + 5
        footer = f"-----END {label}-----"
        end = text.find(footer, body_start)
        if label_end != -1 and end != -1 and _PEM_LABEL_RE.fullmatch(label):
            blocks.append((label.strip(), text[body_start:end]))
            at = end + len(footer)
    return blocks


def _private_block(text: str) -> tuple:
    """The (label, raw body) of the one private key in ``text``, or the reason there is none."""
    blocks = _pem_blocks(text)
    private = [block for block in blocks if block[0].endswith("PRIVATE KEY")]
    if len(private) > 1:
        raise OciInputError("multiple_private_keys")
    if private:
        if private[0][0] == "OPENSSH PRIVATE KEY":
            raise OciInputError("openssh_format")
        return private[0]
    labels = {label for label, _ in blocks}
    if labels & _PUBLIC_LABELS:
        raise OciInputError("public_key")
    if labels & _CERT_LABELS:
        raise OciInputError("certificate")
    if not blocks:
        if "PuTTY-User-Key-File" in text:
            raise OciInputError("putty_format")
        if _BINARY_RE.search(text):
            raise OciInputError("binary_or_pkcs12")
        key_type, _, rest = text.partition(" ")
        if key_type.startswith(_SSH_KEY_TYPES) and rest.startswith("AAAA"):
            raise OciInputError("public_key")
    raise OciInputError("not_pem")


def _der_elements(data: bytes):
    """``(tag, content)`` of each element in *data*. Raises unless it is plain DER."""
    at = 0
    while at < len(data):
        tag, length = data[at], data[at + 1]
        at += 2
        if length & 0x80:
            size = length & 0x7f
            if not 1 <= size <= 3:  # indefinite, or longer than any key
                raise ValueError("not DER")
            length = int.from_bytes(data[at:at + size], "big")
            at += size
        if tag & 0x1f == 0x1f or at + length > len(data):
            raise ValueError("not DER")
        yield tag, data[at:at + length]
        at += length


def _check_kdf_cost(base64_body: str) -> None:
    """Refuse an encrypted PKCS#8 key whose parameters ask for more work than MAX_KDF_ROUNDS."""
    try:
        (_, key_info), = _der_elements(base64.b64decode(base64_body, validate=True))
        (_, algorithm), _ = _der_elements(key_info)
        pending, costly = [algorithm], False
        while pending:
            for tag, content in _der_elements(pending.pop()):
                if tag & 0x20:  # a sequence or set: look inside
                    pending.append(content)
                costly |= tag == 0x06 and content == _SCRYPT
                costly |= tag == 0x02 and int.from_bytes(content, "big") > MAX_KDF_ROUNDS
    except (ValueError, IndexError):
        raise OciInputError("unparseable") from None
    if costly:
        raise OciInputError("kdf_too_costly")


def load_private_key(text: str, passphrase: str | None = None) -> LoadedKey:
    """Parse an uploaded OCI API signing key. Raises ``OciInputError``."""
    if len(text.encode("utf-8", "replace")) > MAX_KEY_BYTES:
        raise OciInputError("too_large")
    text = _normalise_text(text)
    if not text:
        raise OciInputError("empty")
    label, body = _private_block(text)
    body = _rewrap_body(body)
    encrypted = label == "ENCRYPTED PRIVATE KEY" or "Proc-Type: 4,ENCRYPTED" in body
    # "replace": a lone surrogate (possible in JSON) cannot be encoded, and is no passphrase.
    password = passphrase.encode("utf-8", "replace") if passphrase else None
    if encrypted and password is None:
        raise OciInputError("encrypted_no_passphrase")
    if label == "ENCRYPTED PRIVATE KEY":
        # Header lines included: they are not base64, so a key that hides its
        # parameters under a legacy layer of encryption is refused as unreadable.
        _check_kdf_cost("".join(body.split()))
    try:
        key = serialization.load_pem_private_key(
            f"-----BEGIN {label}-----\n{body}-----END {label}-----\n".encode("ascii"),
            # A passphrase typed for an unencrypted key is harmless, but cryptography refuses one.
            password=password if encrypted else None,
        )
    except UnsupportedAlgorithm:
        raise OciInputError("unsupported_key_type") from None
    except (ValueError, TypeError):
        raise OciInputError("wrong_passphrase" if encrypted else "unparseable") from None
    if not isinstance(key, rsa.RSAPrivateKey):
        raise OciInputError("unsupported_key_type")
    if key.key_size < MIN_RSA_BITS:
        raise OciInputError("key_too_small")
    pem = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode("ascii")
    return LoadedKey(private_key_pem=pem, fingerprint=fingerprint_of_public_key(key.public_key()))
