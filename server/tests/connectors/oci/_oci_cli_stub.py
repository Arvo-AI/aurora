"""For the real-CLI contract tests: a stored connection, a loopback stub API and runners.

Nothing here talks to Oracle. The stub listens on 127.0.0.1 only, and a command
that is not pointed at it fails name resolution (the tests run with no network).
"""

from __future__ import annotations

import base64
import http.server
import json
import re
import shutil
import subprocess
import threading
from pathlib import Path
from typing import NamedTuple

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding

from _oci_helpers import TENANCY, USER, pem, rsa_key

OCI_PYTHON = Path("/opt/oci-cli/bin/python")
FINGERPRINT = "aa:bb:cc:dd:ee:ff:00:11:22:33:44:55:66:77:88:99"
KEY_ID = f"{TENANCY}/{USER}/{FINGERPRINT}"
# The environment of a helper script run by the CLI's interpreter: no credentials, no home.
_BARE_ENV = {"PATH": "/usr/bin:/bin", "HOME": "/nonexistent"}


def cli_available() -> bool:
    return shutil.which("oci") is not None and OCI_PYTHON.is_file()


def token_blob() -> dict:
    """The fields of a stored connection that running a command needs."""
    return {"tenancy_ocid": TENANCY, "user_ocid": USER, "fingerprint": FINGERPRINT,
            "region": "us-ashburn-1", "private_key": pem(rsa_key())}


def run_oci(args, env) -> subprocess.CompletedProcess:
    """Run the real CLI with stdin closed, so a prompt cannot wait for input."""
    return subprocess.run(["oci", *args], env=env, stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, timeout=60)


def cli_python(script: str, payload: str = ""):
    """The JSON *script* prints when the CLI's own interpreter runs it with *payload* on stdin."""
    proc = subprocess.run([str(OCI_PYTHON), "-I", "-c", script], input=payload, env=_BARE_ENV,
                          cwd="/tmp", capture_output=True, text=True, timeout=600)
    assert proc.returncode == 0, proc.stderr[-2000:]
    return json.loads(proc.stdout)


class Seen(NamedTuple):
    method: str
    path: str
    headers: dict  # lower-cased names


class StubApi:
    """A loopback HTTP server that records each GET and answers it with `body`, an empty list."""

    def __init__(self):
        self.seen = seen = []
        self.body = b"[]"
        stub = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append(Seen(self.command, self.path, {k.lower(): v for k, v in self.headers.items()}))
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(stub.body)))
                self.end_headers()
                self.wfile.write(stub.body)

            def log_message(self, *args):
                pass

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"

    def close(self):
        self._server.shutdown()
        self._server.server_close()


def parse_authorization(value: str) -> dict:
    """`Signature k="v",...` -> {k: v}."""
    assert value.startswith("Signature "), value[:30]
    return dict(re.findall(r'(\w+)="([^"]*)"', value))


def signing_key_id(seen: Seen) -> str:
    """The keyId of a request, after checking the test key signed the headers it lists."""
    fields = parse_authorization(seen.headers["authorization"])
    values = {**seen.headers, "(request-target)": f"{seen.method.lower()} {seen.path}"}
    message = "\n".join(f"{name}: {values[name]}" for name in fields["headers"].split(" "))
    rsa_key().public_key().verify(base64.b64decode(fields["signature"]), message.encode("utf-8"),
                                  padding.PKCS1v15(), hashes.SHA256())
    return fields["keyId"]


_SDK_SIGN = r"""
import json, sys
from oci._vendor import requests
from oci.signer import Signer
data = json.load(sys.stdin)
signer = Signer(data["tenancy"], data["user"], data["fingerprint"], None,
                private_key_content=data["pem"])
signer.create_signers(signer.api_key, signer.private_key, data["order"],
                      ["content-length", "content-type", "x-content-sha256"])
req = requests.Request("GET", data["url"], headers={"date": data["date"]}).prepare()
signer.do_request_sign(req)
print(json.dumps({k.lower(): v for k, v in req.headers.items()}))
"""


def sdk_sign(url: str, date: str, header_order: list) -> dict:
    """Headers the SDK's own `oci.signer.Signer` produces for a GET, signing *header_order*.

    The SDK's default order is `date (request-target) host`; the in-house signer
    uses another, so the comparison gives the SDK that one. The key travels on stdin.
    """
    return cli_python(_SDK_SIGN, json.dumps({
        "tenancy": TENANCY, "user": USER, "fingerprint": FINGERPRINT, "pem": pem(rsa_key()),
        "url": url, "date": date, "order": header_order}))
