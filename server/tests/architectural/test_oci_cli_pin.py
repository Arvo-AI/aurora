"""The Oracle Cloud CLI is pinned once and kept out of the system interpreter.

The server image and Dockerfile-user-terminal both ship `oci` and have to agree
on its version. oci-cli needs a `click` that conflicts with the one in
requirements.txt, so it lives in /opt/oci-cli, and its top-level `services`
package would be shadowed by Aurora's under PYTHONPATH=/app, so the `oci`
wrapper runs the venv's Python with `-I`. The Dockerfiles are read as text.
"""
import re
from pathlib import Path

import pytest

_SERVER = Path(__file__).resolve().parents[2]
_DOCKERFILES = [_SERVER / "Dockerfile", _SERVER / "Dockerfile-user-terminal"]

# The Dockerfiles are not part of the server image, where this suite also runs.
pytestmark = pytest.mark.skipif(
    not all(path.is_file() for path in _DOCKERFILES), reason="Dockerfiles not present")


def test_both_images_pin_the_same_oci_cli_version():
    pins = [re.findall(r"^ARG OCI_CLI_VERSION=(\S+)\s*$", path.read_text(), re.MULTILINE)
            for path in _DOCKERFILES]
    assert pins[0] == pins[1], pins
    assert len(pins[0]) == 1, pins
    assert re.fullmatch(r"\d+\.\d+\.\d+", pins[0][0]), pins


@pytest.mark.parametrize("path", _DOCKERFILES, ids=lambda path: path.name)
def test_oci_runs_the_venv_python_isolated(path):
    assert "exec /opt/oci-cli/bin/python -I /opt/oci-cli/bin/oci " in path.read_text()


def test_requirements_do_not_list_oci_cli():
    requirements = (_SERVER / "requirements.txt").read_text()
    assert not re.search(r"^\s*oci[-_]cli\b", requirements, re.MULTILINE | re.IGNORECASE)
