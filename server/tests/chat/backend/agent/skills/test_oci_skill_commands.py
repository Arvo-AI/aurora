"""Every command the Oracle Cloud skills teach must be one the connector runs.

The skill files are prompt text: a command the connector refuses teaches the agent
a command that always fails. Commands are taken from SKILL.md code blocks (one per
line, without the `oci` prefix), from inline `cloud_exec('oci', '...')` calls, and
from inline backticks that start with an OCI service. `<PLACEHOLDER>` values are
filled in first, since a bare `<` reads as a redirect.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

from connectors.oci_connector.exec_env import parse_oci_command
from utils.security.read_only_classifier import describe_rejection

_SKILLS_DIR = Path(__file__).resolve().parents[5] / "chat" / "backend" / "agent" / "skills"
SKILL_MD = _SKILLS_DIR / "integrations" / "oci" / "SKILL.md"
PROVIDER_MD = _SKILLS_DIR / "rca" / "provider_oci.md"

# ~4 characters per token: both files load into the RCA prompt, which shares
# RCA_TOKEN_BUDGET (12,000 tokens) across every connected skill.
MAX_CHARS = {SKILL_MD: 9000, PROVIDER_MD: 3000}

_OCI_SERVICES = (
    "audit", "bv", "ce", "compute", "db", "dns", "fs", "iam", "lb",
    "logging-search", "monitoring", "os", "search",
)
_FRONTMATTER = re.compile(r"^---\s*\n(.*?)\n---\s*\n(.*)", re.DOTALL)
_CODE_BLOCK = re.compile(r"```[^\n]*\n(.*?)```", re.DOTALL)
_CLOUD_EXEC = re.compile(r"""cloud_exec\(\s*['"]oci['"]\s*,\s*(?:'([^']*)'|"([^"]*)")""")
_INLINE = re.compile(r"`([^`\n]+)`")
_PLACEHOLDER = re.compile(r"<([A-Za-z_][A-Za-z0-9_ ]*)>")


def _split(path: Path) -> tuple[dict, str]:
    match = _FRONTMATTER.match(path.read_text(encoding="utf-8"))
    assert match, f"{path} has no YAML frontmatter"
    return yaml.safe_load(match.group(1)), match.group(2)


def _fill(match: re.Match) -> str:
    name = match.group(1).upper()
    if "OCID" in name:
        return "ocid1.compartment.oc1..aaaaexample"
    return "sa-saopaulo-1" if name == "REGION" else "example"


def _extract(path: Path) -> list[str]:
    body = _split(path)[1]
    found = [line for block in _CODE_BLOCK.findall(body) for line in block.splitlines() if line.strip()]
    prose = _CODE_BLOCK.sub("", body)
    found += [single or double for single, double in _CLOUD_EXEC.findall(prose)]
    for snippet in _INLINE.findall(_CLOUD_EXEC.sub("", prose)):
        if len(snippet.split()) >= 3 and snippet.split()[0] in _OCI_SERVICES:
            found.append(snippet)
    return ["oci " + _PLACEHOLDER.sub(_fill, command.strip()) for command in found]


_BY_FILE = {path.name: _extract(path) for path in MAX_CHARS}
every_command = pytest.mark.parametrize(
    "command", [command for commands in _BY_FILE.values() for command in commands]
)


@pytest.mark.parametrize("name,fewest", [("SKILL.md", 25), ("provider_oci.md", 8)])
def test_extractor_finds_the_commands(name, fewest):
    # A regex change that matched nothing would let the tests below pass vacuously.
    assert len(_BY_FILE[name]) >= fewest, _BY_FILE[name]


@every_command
def test_command_is_a_read_in_ask_mode(command):
    assert describe_rejection(command) == ""


@every_command
def test_command_is_run_by_the_connector(command):
    # Raises OciRefused, with the reason, for a command or filter the connector will not run.
    assert parse_oci_command(command)[0][0] == "oci"


@pytest.mark.parametrize("path,expected", [
    # Terraform is not supported for OCI in v1: cloud_exec is the only tool.
    (SKILL_MD, {"id": "oci", "name": "oci", "category": "cloud_provider", "tools": ["cloud_exec"],
                "allowed-tools": "cloud_exec", "rca_priority": 10,
                "connection_check": {"method": "provider_in_preference"}}),
    (PROVIDER_MD, {"id": "provider_oci", "category": "rca_provider"}),
])
def test_frontmatter(path, expected):
    meta = _split(path)[0]
    assert {key: meta.get(key) for key in expected} == expected


@pytest.mark.parametrize("path", list(MAX_CHARS), ids=lambda path: path.name)
def test_file_stays_within_budget(path):
    assert len(path.read_text(encoding="utf-8")) < MAX_CHARS[path]
