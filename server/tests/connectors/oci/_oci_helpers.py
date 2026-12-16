"""Shared fixtures for the OCI connector tests. Keys are generated at test time."""

import functools

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

TENANCY = "ocid1.tenancy.oc1..aaaaaaaatenancyuniqueid0000000000000000000000000000000000"
USER = "ocid1.user.oc1..aaaaaaaauseruniqueid000000000000000000000000000000000000000"
COMPARTMENT = "ocid1.compartment.oc1..aaaaaaaacompartmentuniqueid0000000000000000000000000000"


@functools.lru_cache(maxsize=None)
def rsa_key(bits: int = 2048):
    return rsa.generate_private_key(public_exponent=65537, key_size=bits)


def pem(key, fmt=serialization.PrivateFormat.PKCS8, encryption=None) -> str:
    return key.private_bytes(
        serialization.Encoding.PEM, fmt, encryption or serialization.NoEncryption()
    ).decode("ascii")


def public_pem(key) -> str:
    return key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    ).decode("ascii")


class FakeResponse:
    """A response with lowercase header names. A body of None is one that is not JSON."""

    def __init__(self, status_code: int, body=None, headers=None):
        self.status_code = status_code
        self._body = body
        self.headers = headers or {}

    def json(self):
        if self._body is None:
            raise ValueError("no body")
        return self._body


class FakeTransport:
    """Answers by URL path prefix and records every call. A list answers in order, its last entry repeating."""

    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def __call__(self, url, headers, timeout):
        self.calls.append((url, dict(headers), timeout))
        path = url.split("/20160918", 1)[1]
        answer = next((a for prefix, a in self.routes.items() if path.startswith(prefix)), FakeResponse(404, {}))
        if isinstance(answer, list):
            answer = answer.pop(0) if len(answer) > 1 else answer[0]
        if isinstance(answer, BaseException):
            raise answer
        return answer
