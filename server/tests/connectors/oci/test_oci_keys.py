"""OCI API signing key loading: every refusal and every tolerated variant."""

import base64
import datetime
import time

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, rsa
from cryptography.hazmat.primitives.serialization import pkcs12
from cryptography.x509.oid import NameOID

from _oci_helpers import pem, public_pem, rsa_key
from connectors.oci_connector import keys
from connectors.oci_connector.errors import OciInputError
from connectors.oci_connector.keys import (
    MAX_KDF_ROUNDS, MAX_KEY_BYTES, fingerprint_of_public_key, load_private_key, normalize_fingerprint,
)

PKCS8 = serialization.PrivateFormat.PKCS8
TRADITIONAL = serialization.PrivateFormat.TraditionalOpenSSL

# A public key only (no private half exists anywhere), with the fingerprint computed by
#   openssl rsa -pubin -in pub.pem -outform DER | openssl md5 -c
REFERENCE_PUBLIC_KEY = """-----BEGIN PUBLIC KEY-----
MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEAs+EwnhWVGmNWEu6J2Zbb
7sBYrfD1RqhwSHtoomCkIIbQeX798O63fMsmhnKiHdKYwfj+z+Ru2lqv3I/urRP5
IHb305vLsuntXPxTxqRj+Roim4x/4oj+4B2ugRstwYd4aNa2UYvcmA3fePy5ESk0
IkMF9kYr8B6n6Odvuh7Ye9yPe//qJarvaT7jymJlbGKCrmXutvpHxvBkoMVEFUyq
8DOdmx/Kzp6Q6FV/eZQOlcY6bqGHMloGGmA67W5Pa8BNXslwQf94A9yvv5q446Mi
vz0y9AVijmaYHYAK1alWiXk6pWhrx9qax5uYNsvpj8gyqnix+bJ2wVgMyoRJ7pFB
YQIDAQAB
-----END PUBLIC KEY-----
"""
REFERENCE_FINGERPRINT = "0d:a9:3b:3c:96:01:3a:a4:c0:c3:4f:50:e1:7f:70:cf"
PASSPHRASE = "pässwörd-ключ"
BOM = chr(0xFEFF)


def _certificate(key) -> x509.Certificate:
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "oci-test")])
    now = datetime.datetime.now(datetime.timezone.utc)
    return (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(1)
            .not_valid_before(now).not_valid_after(now + datetime.timedelta(days=1))
            .sign(key, hashes.SHA256()))


def _public(encoding, fmt) -> str:
    return KEY.public_key().public_bytes(encoding, fmt).decode()


def _on_one_line(text: str) -> str:
    lines = text.strip().splitlines()
    return lines[0] + " " + "".join(lines[1:-1]) + " " + lines[-1]


def _corrupted(text: str) -> str:
    lines = text.splitlines()
    lines[5] = "!!!!" + lines[5][4:]
    return "\n".join(lines)


KEY = rsa_key()
PEM = pem(KEY)
ENCRYPTION = serialization.BestAvailableEncryption(PASSPHRASE.encode("utf-8"))
ENCRYPTED = pem(KEY, PKCS8, ENCRYPTION)
LEGACY_ENCRYPTED = pem(KEY, TRADITIONAL, ENCRYPTION)
RSA_PUBLIC = _public(serialization.Encoding.PEM, serialization.PublicFormat.PKCS1)
CERTIFICATE = _certificate(KEY).public_bytes(serialization.Encoding.PEM).decode()
DER = KEY.private_bytes(serialization.Encoding.DER, PKCS8, serialization.NoEncryption())
PKCS12 = pkcs12.serialize_key_and_certificates(b"x", KEY, _certificate(KEY), None, serialization.NoEncryption())
EC_KEY = ec.generate_private_key(ec.SECP256R1())


def test_fixtures_are_the_formats_they_claim():
    assert "BEGIN ENCRYPTED PRIVATE KEY" in ENCRYPTED
    assert "Proc-Type: 4,ENCRYPTED" in LEGACY_ENCRYPTED
    assert "BEGIN RSA PUBLIC KEY" in RSA_PUBLIC


# Fingerprint


def test_fingerprint_matches_openssl_for_a_reference_public_key():
    public = serialization.load_pem_public_key(REFERENCE_PUBLIC_KEY.encode())
    assert fingerprint_of_public_key(public) == REFERENCE_FINGERPRINT


@pytest.mark.parametrize("value", [
    REFERENCE_FINGERPRINT, REFERENCE_FINGERPRINT.upper(), REFERENCE_FINGERPRINT.replace(":", ""),
    "  " + REFERENCE_FINGERPRINT + " ",
])
def test_normalize_fingerprint_accepts_case_and_missing_colons(value):
    assert normalize_fingerprint(value) == REFERENCE_FINGERPRINT


@pytest.mark.parametrize("value", ["", "zz" * 16, "0d:a9", REFERENCE_FINGERPRINT + ":00",
                                   "0da9:3b3c:9601:3aa4:c0c3:4f50:e17f:70cf"])
def test_normalize_fingerprint_rejects_anything_else(value):
    with pytest.raises(OciInputError) as info:
        normalize_fingerprint(value)
    assert info.value.code == "invalid_fingerprint"


# Tolerated variants. Explicit ids keep the key text out of the test names.


@pytest.mark.parametrize("text, passphrase", [
    pytest.param(PEM, None, id="pkcs8"),
    pytest.param(pem(KEY, TRADITIONAL), None, id="traditional_rsa"),
    pytest.param(PEM.replace("\n", "\r\n"), None, id="crlf"),
    pytest.param(PEM.replace("\n", "\\n"), None, id="literal_backslash_n"),
    pytest.param(BOM + '  "' + PEM + '"  \n', None, id="bom_quotes_and_whitespace"),
    pytest.param("\n".join("    " + line for line in PEM.splitlines()), None, id="indented"),
    pytest.param(_on_one_line(PEM), None, id="single_line"),
    pytest.param(PEM.rstrip("\n"), None, id="no_final_newline"),
    pytest.param("Downloaded from the console\n" + PEM + "OCI_API_KEY\n", None, id="console_trailer"),
    pytest.param(public_pem(KEY) + PEM + CERTIFICATE, None, id="next_to_public_key_and_certificate"),
    pytest.param(PEM, "unused", id="passphrase_for_an_unencrypted_key"),
    pytest.param(ENCRYPTED, PASSPHRASE, id="encrypted_pkcs8_non_ascii_passphrase"),
    pytest.param(LEGACY_ENCRYPTED, PASSPHRASE, id="legacy_encrypted"),
])
def test_tolerated_variants_load_as_unencrypted_pkcs8(text, passphrase):
    loaded = load_private_key(text, passphrase)
    assert loaded.fingerprint == fingerprint_of_public_key(KEY.public_key())
    assert loaded.private_key_pem.startswith("-----BEGIN PRIVATE KEY-----\n")
    assert "ENCRYPTED" not in loaded.private_key_pem
    assert "PRIVATE KEY" not in repr(loaded)


# Refusals


@pytest.mark.parametrize("code, text, passphrase", [
    pytest.param("empty", "", None, id="empty"),
    pytest.param("empty", '""', None, id="only_quotes"),
    pytest.param("too_large", "é" * (MAX_KEY_BYTES // 2 + 1), None, id="too_large_in_bytes"),
    pytest.param("public_key", public_pem(KEY), None, id="public_key"),
    pytest.param("public_key", RSA_PUBLIC, None, id="rsa_public_key"),
    pytest.param("public_key", _public(serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH),
                 None, id="openssh_public_key_line"),
    pytest.param("certificate", CERTIFICATE, None, id="certificate"),
    pytest.param("openssh_format", pem(KEY, serialization.PrivateFormat.OpenSSH), None, id="openssh_private_key"),
    pytest.param("putty_format", "PuTTY-User-Key-File-3: ssh-rsa\nEncryption: none\nComment: x\n", None,
                 id="putty"),
    pytest.param("binary_or_pkcs12", DER.decode("utf-8", "replace"), None, id="der_read_as_lossy_utf8"),
    pytest.param("binary_or_pkcs12", PKCS12.decode("utf-8", "replace"), None, id="pkcs12"),
    pytest.param("not_pem", "this is not a key", None, id="no_pem_at_all"),
    pytest.param("not_pem", "-----BEGIN A-----" * 900, None, id="headers_without_a_footer"),
    pytest.param("encrypted_no_passphrase", ENCRYPTED, None, id="encrypted_pkcs8_without_passphrase"),
    pytest.param("encrypted_no_passphrase", LEGACY_ENCRYPTED, None, id="legacy_encrypted_without_passphrase"),
    pytest.param("wrong_passphrase", ENCRYPTED, "wrong-pass", id="wrong_passphrase_pkcs8"),
    pytest.param("wrong_passphrase", ENCRYPTED, "\ud800", id="passphrase_that_cannot_be_encoded"),
    pytest.param("unsupported_key_type", pem(EC_KEY), None, id="ec"),
    pytest.param("unsupported_key_type", pem(ed25519.Ed25519PrivateKey.generate()), None, id="ed25519"),
    pytest.param("unparseable", _corrupted(PEM), None, id="corrupt_body"),
    pytest.param("multiple_private_keys",
                 PEM + pem(rsa.generate_private_key(public_exponent=65537, key_size=2048)), None,
                 id="two_private_keys"),
])
def test_refused_keys_get_their_code_and_a_message_without_the_input(code, text, passphrase):
    with pytest.raises(OciInputError) as info:
        load_private_key(text, passphrase)
    assert info.value.code == code
    message = str(info.value)
    assert PASSPHRASE not in message
    assert (passphrase or PASSPHRASE) not in message
    assert not any(line in message for line in text.splitlines() if len(line) > 40)


def test_a_key_shorter_than_the_minimum_is_refused(monkeypatch):
    # The minimum is raised instead of a weak key being generated: the comparison is what is tested.
    assert keys.MIN_RSA_BITS == 2048
    monkeypatch.setattr(keys, "MIN_RSA_BITS", 2049)
    with pytest.raises(OciInputError) as info:
        load_private_key(PEM)
    assert info.value.code == "key_too_small"


# An encrypted key chooses how much work unlocking it takes, and that work comes
# before the passphrase can be checked.


def _der(tag: int, *parts: bytes) -> bytes:
    body = b"".join(parts)
    size = len(body).to_bytes((len(body).bit_length() + 7) // 8 or 1, "big")
    return bytes([tag]) + (size if len(body) < 0x80 else bytes([0x80 | len(size)]) + size) + body


def _int(value: int) -> bytes:
    return _der(0x02, value.to_bytes(value.bit_length() // 8 + 1, "big"))


_PBES2, _PBKDF2, _SCRYPT, _AES_256_CBC = (bytes.fromhex(oid) for oid in (
    "2a864886f70d01050d", "2a864886f70d01050c", "2b06010401da47040b", "60864801650304012a"))


def _encrypted_key(kdf: bytes, *cost: bytes, encode=base64.encodebytes) -> str:
    """An encrypted PKCS#8 PEM whose key-derivation parameters are *kdf* and *cost*. It holds no key."""
    derivation = _der(0x30, _der(0x06, kdf), _der(0x30, _der(0x04, b"saltsalt"), *cost))
    cipher = _der(0x30, _der(0x06, _AES_256_CBC), _der(0x04, bytes(16)))
    algorithm = _der(0x30, _der(0x06, _PBES2), _der(0x30, derivation, cipher))
    body = encode(_der(0x30, algorithm, _der(0x04, bytes(1232)))).decode()
    return "-----BEGIN {0}-----\n{1}-----END {0}-----\n".format("ENCRYPTED PRIVATE KEY", body)


@pytest.mark.parametrize("key", [
    pytest.param(_encrypted_key(_PBKDF2, _int(MAX_KDF_ROUNDS + 1)), id="pbkdf2_one_round_over"),
    pytest.param(_encrypted_key(_PBKDF2, _int(2**31 - 1)), id="pbkdf2_minutes_of_cpu"),
    pytest.param(_encrypted_key(_PBKDF2, _int(2**32)), id="pbkdf2_count_that_overflows"),
    pytest.param(_encrypted_key(_SCRYPT, _int(2**21), _int(8), _int(1)), id="scrypt_two_gigabytes"),
    pytest.param(_encrypted_key(_SCRYPT, _int(2), _int(1), _int(1)), id="scrypt_at_any_cost"),
])
def test_a_key_that_asks_for_unbounded_work_is_refused_before_the_work_is_done(key):
    started = time.monotonic()
    with pytest.raises(OciInputError) as info:
        load_private_key(key, "any passphrase")
    assert info.value.code == "kdf_too_costly"
    assert time.monotonic() - started < 1


def test_a_legacy_encryption_header_cannot_wrap_the_cost_out_of_sight():
    # The library would undo the legacy layer first and then pay whatever cost is inside it.
    key = ENCRYPTED.replace("-----\n", "-----\nProc-Type: 4,ENCRYPTED\nDEK-Info: AES-256-CBC," + "0" * 32 + "\n\n", 1)
    with pytest.raises(OciInputError) as info:
        load_private_key(key, PASSPHRASE)
    assert info.value.code == "unparseable"


def test_an_ordinary_cost_goes_on_to_the_passphrase_check():
    key = _encrypted_key(_PBKDF2, _int(2048))
    with pytest.raises(OciInputError) as info:
        load_private_key(key, "any passphrase")
    assert info.value.code == "wrong_passphrase"


@pytest.mark.parametrize("key", [
    pytest.param(_encrypted_key(_PBKDF2, _int(2048), encode=lambda der: base64.encodebytes(b"\x30\x80" + der[2:])),
                 id="indefinite_length"),
    pytest.param(_encrypted_key(_PBKDF2, _int(2048), encode=lambda der: base64.encodebytes(der[:40])),
                 id="cut_short"),
    pytest.param(_encrypted_key(_PBKDF2, _int(2048), encode=lambda der: base64.encodebytes(der + der)),
                 id="two_structures"),
])
def test_encryption_parameters_that_cannot_be_read_are_refused_not_handed_on(key):
    with pytest.raises(OciInputError) as info:
        load_private_key(key, "any passphrase")
    assert info.value.code == "unparseable"
