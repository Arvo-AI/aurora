"""The server's copy of the laptop rules against the cases the CLI's copy runs.

A command has to pass both copies, and a saved monitor is checked against this
one alone, so the two must refuse the same things. The cases live with the CLI
(cli/test/vectors.json) and are run there by cli/test/vectors.test.js.

The lists the two copies read (the tools read through their API, the gcloud and
az groups) are files, and the server has its own copy of each because its image
has no cli/ in it. They must be the same file.
"""

import json
import shlex
from pathlib import Path

import pytest

from services.laptop import readonly

_REPO = Path(__file__).resolve().parents[4]
_VECTORS = _REPO / "cli" / "test" / "vectors.json"

if not _VECTORS.is_file():  # the server tree on its own, with no cli/ beside it
    pytest.skip("cli/test/vectors.json is not in this tree", allow_module_level=True)

_CASES = json.loads(_VECTORS.read_text(encoding="utf-8"))
_REFUSED = [(why, command) for why, commands in _CASES["refused"].items() for command in commands]
_ARGV_ALLOWED = _CASES["argv_cases"]["allowed"]
_ARGV_REFUSED = [(why, argv) for why, cases in _CASES["argv_cases"]["refused"].items() for argv in cases]


def _as_sent(case: str) -> str:
    """A case is split on single spaces; quote it so the server splits it the same way."""
    return shlex.join(case.split(" "))


def test_the_cases_are_there():
    assert len(_CASES["allowed"]) > 60
    assert len(_REFUSED) > 200
    assert len(_ARGV_ALLOWED) > 5 and len(_ARGV_REFUSED) > 10
    for program in ("aws", "kubectl", "gh", "gcloud", "az", "api"):
        assert any(case.startswith(program + " ") for case in _CASES["allowed"]), program
        assert any(case.startswith(program) for _, case in _REFUSED), program


@pytest.mark.parametrize("command", _CASES["allowed"])
def test_a_read_in_the_shared_cases_may_be_sent(command):
    assert readonly.rejection(_as_sent(command)) == ""


@pytest.mark.parametrize("why,command", _REFUSED)
def test_what_the_laptop_refuses_is_never_sent(why, command):
    assert readonly.rejection(_as_sent(command)) != "", why


@pytest.mark.parametrize("argv", _ARGV_ALLOWED, ids=lambda argv: " ".join(argv)[:70])
def test_a_read_with_a_space_inside_a_word_may_be_sent(argv):
    command = shlex.join(argv)
    assert readonly.rejection(command) == ""
    # And the laptop is handed exactly the words that were checked.
    assert readonly.to_argv(command) == argv


@pytest.mark.parametrize("why,argv", _ARGV_REFUSED, ids=lambda value: " ".join(value)[:70] if isinstance(value, list) else value[:40])
def test_what_the_laptop_refuses_with_a_space_inside_a_word_is_never_sent(why, argv):
    assert readonly.rejection(shlex.join(argv)) != "", why


@pytest.mark.parametrize("name", ["apis.json", "clouds.json"])
def test_the_server_reads_the_same_list_as_the_laptop(name):
    ours = Path(readonly.__file__).with_name(name).read_bytes()
    theirs = (_REPO / "cli" / "src" / name).read_bytes()
    assert ours == theirs, "copy cli/src/%s to server/services/laptop/%s" % (name, name)
