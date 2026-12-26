"""Filters Aurora applies to kubectl's output, since no shell runs the command.

Each case is one a monitor or an investigation reads a log with, or one a
shell would have run and this must refuse.
"""

import json
import shlex
import time
from unittest.mock import MagicMock

import pytest

from utils.kubectl import text_filters as tf

LOG = "\n".join([
    "INFO change_gating=investigate_pr repo=a/b status=completed",
    "INFO change_gating=investigate_pr repo=c/d status=agent_failed",
    "DEBUG heartbeat",
    "ERROR change_gating=investigate_bitbucket_pr repo=e/f status=bitbucket_error",
    "INFO change_gating=investigate_pr repo=g/h status=completed",
]) + "\n"


def run(command, output=LOG):
    head, filters = tf.parse(command)
    return head, tf.apply(filters, output)


def test_a_command_with_no_pipe_reaches_kubectl_as_it_was():
    assert tf.parse("get pods -n prod -o jsonpath='{.items[*].metadata.name}'") == (
        "get pods -n prod -o jsonpath='{.items[*].metadata.name}'", [])


def test_kubectl_gets_only_what_is_before_the_first_pipe():
    head, out = run("logs -n prod -l app=worker --since=1h --tail=-1 | grep -c 'status=agent_failed'")
    assert head == "logs -n prod -l app=worker --since=1h --tail=-1"
    assert out == "1"


@pytest.mark.parametrize("command, expected", [
    # Basic syntax: \\| is alternation, as in grep.
    (r"logs x | grep -c 'status=\(agent_failed\|bitbucket_error\|github_error\)'", "2"),
    ("logs x | grep -cE 'status=(agent_failed|bitbucket_error|github_error)'", "2"),
    ("logs x | egrep -c 'status=(agent_failed|bitbucket_error)'", "2"),
    ("logs x | grep -c -e agent_failed -e bitbucket_error", "2"),
    ("logs x | grep change_gating | grep -vc status=completed", "2"),
    ("logs x | grep -ic 'ERROR change'", "1"),
    ("logs x | grep -c nothing-like-this", "0"),
    ("logs x | grep -F -c 'a/b'", "1"),
    ("logs x | grep -c 'repo=[[:alpha:]]/[[:alpha:]]'", "4"),
    ("logs x | wc -l", "5"),
    ("logs x | grep change_gating | wc -l", "4"),
    ("logs x | grep status= | tail -n 1", "INFO change_gating=investigate_pr repo=g/h status=completed"),
    ("logs x | head -2 | tail -1", "INFO change_gating=investigate_pr repo=c/d status=agent_failed"),
])
def test_filters_read_the_log_the_way_the_command_says(command, expected):
    assert run(command)[1] == expected


def test_sort_and_uniq_count():
    text = "b\na\nb\nc\nb\n"
    assert tf.apply(tf.parse("x | sort | uniq -c")[1], text) == "      1 a\n      3 b\n      1 c"
    assert tf.apply(tf.parse("x | sort -r -u")[1], text) == "c\nb\na"
    assert tf.apply(tf.parse("x | sort -n")[1], "10\n9\n100\n") == "9\n10\n100"


@pytest.mark.parametrize("command", [
    "get pods ; rm -rf /",
    "get pods && get nodes",
    "get pods || true",
    "get pods > /tmp/out",
    "get pods | bash",
    "get pods | sh -c 'id'",
    "get pods | awk '{system(\"id\")}'",
    "get pods | sed -n 1p",
    "get pods | xargs kubectl delete pod",
    "get pods | grep -f /etc/passwd",
    "get pods | grep x /etc/passwd",
    "get pods | grep",
    "get pods |",
    "get pods $(id)",
    "get pods `id`",
    "get pods | grep 'unbalanced",
    "get pods | grep -P x",
])
def test_anything_a_shell_would_have_run_is_refused(command):
    with pytest.raises(tf.FilterError):
        tf.parse(command)


def test_a_pipe_inside_quotes_is_part_of_the_pattern_not_a_pipe():
    head, filters = tf.parse("logs x | grep -cE 'a|b' | grep -v '|'")
    assert head == "logs x" and len(filters) == 2
    assert filters[0].patterns == ["a|b"] and filters[1].patterns == ["|"]


def test_a_pattern_that_backtracks_forever_is_stopped(monkeypatch):
    monkeypatch.setattr(tf, "TIME_BUDGET_SECONDS", 0.2)
    # (a|aa)+$ against a run of a's that ends in something else backtracks
    # exponentially, in this regex engine too.
    _head, filters = tf.parse("x | grep -E '(a|aa)+$'")
    started = time.monotonic()
    with pytest.raises(tf.FilterError):
        tf.apply(filters, ("a" * 34 + "!\n") * 5)
    assert time.monotonic() - started < 2


@pytest.mark.parametrize("pattern", [
    "-E 'a{999999999}'",
    "-E '(((((a{50}){50}){50}){50}){50})'",
    "'a\\{999999999\\}'",
    "-E 'x{100000}{100000}'",
    "-E '[0-9a-f]{200000}'",
])
def test_a_pattern_that_would_take_gigabytes_to_compile_is_refused_before_it_is_compiled(pattern):
    with pytest.raises(tf.FilterError, match="repeats too much"):
        tf.parse("logs api | grep " + pattern)


@pytest.mark.parametrize("pattern", ["(?x:((a{800, 800}){800, 800}))", "(?ix)a{9 # nine\n}", "(?V1x) a",
                                     "(?x-i)a{ 9}", "(?xi-m:a{ 9})"])
def test_the_verbose_flag_which_would_hide_a_count_from_that_check_is_refused(pattern):
    command = "logs api | grep -E " + shlex.quote(pattern)
    with pytest.raises(tf.FilterError, match="flag"):
        tf.parse(command)


def test_the_letters_of_that_flag_in_a_character_class_are_only_letters():
    _, filters = tf.parse("logs api | grep -cE '[(?x]'")
    assert tf.apply(filters, "f(1)\nplain\nwhy?\n") == "2"


def test_counts_on_separate_items_add_up_instead_of_multiplying():
    ipv6 = ":".join(["[0-9a-f]{4}"] * 8)
    _, filters = tf.parse("logs api | grep -E '%s'" % ipv6)
    assert tf.apply(filters, "from 2001:0db8:85a3:0000:0000:8a2e:0370:7334\nfrom 10.0.0.1\n") \
        == "from 2001:0db8:85a3:0000:0000:8a2e:0370:7334"


def test_ordinary_counts_and_fixed_strings_are_not_mistaken_for_one():
    uuid = "[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
    _, filters = tf.parse("logs api | grep -E '%s' | grep -F 'a{999999999}'" % uuid)
    assert tf.apply(filters, "id 123e4567-e89b-12d3-a456-426614174000 a{999999999}\nother\n") \
        == "id 123e4567-e89b-12d3-a456-426614174000 a{999999999}"


def test_output_too_large_to_filter_is_refused_not_cut(monkeypatch):
    monkeypatch.setattr(tf, "MAX_INPUT_CHARS", 10)
    with pytest.raises(tf.FilterError):
        tf.apply(tf.parse("x | wc -l")[1], "0123456789ab")


# --- the tool --------------------------------------------------------------

def _tool(monkeypatch, output="", success=True):
    from chat.backend.agent.tools import kubectl_onprem_tool as tool
    import utils.auth.command_gate as gate

    seen = {}
    monkeypatch.setattr(gate, "gate_command", lambda **kw: seen.update(gated=kw["command"]) or MagicMock(allowed=True))
    monkeypatch.setenv("CHATBOT_INTERNAL_URL", "http://chatbot:5007")

    def _post(url, json=None, headers=None, timeout=None):
        seen["sent"] = json["command"]
        response = MagicMock(ok=True)
        response.json.return_value = {"success": success, "output": output, "return_code": 0 if success else 1,
                                      "error": None if success else "boom"}
        return response

    monkeypatch.setattr(tool.requests, "post", _post)
    return tool, seen


def test_the_tool_gates_the_whole_pipeline_sends_kubectl_its_part_and_filters_the_output(monkeypatch):
    tool, seen = _tool(monkeypatch, output=LOG)
    answer = json.loads(tool.on_prem_kubectl("kubectl logs -n p -l app=w | grep -c agent_failed", "c1", user_id="u1"))
    assert seen["gated"] == "kubectl logs -n p -l app=w | grep -c agent_failed"
    assert seen["sent"] == "logs -n p -l app=w"
    assert answer["success"] and answer["output"] == "1"


def test_a_refused_pipeline_never_reaches_kubectl(monkeypatch):
    tool, seen = _tool(monkeypatch)
    answer = json.loads(tool.on_prem_kubectl("get pods | bash", "c1", user_id="u1"))
    assert not answer["success"] and "bash" in answer["error"]
    assert "sent" not in seen and "gated" not in seen


@pytest.mark.parametrize("command, reads", [
    ("get pods -n p", True), ("kubectl logs -n p -l app=w --tail=-1 | grep -c 'a|b'", True),
    ("describe pod web | sort | uniq -c | head -5", True), ("top nodes", True), ("cluster-info", True),
    ("get pods -l 'app in (a, b)' -o jsonpath='{range .items[*]}{.metadata.name}{end}'", True),
    ("--cache-dir '/tmp delete pod web x' get pods", False),
    ("delete pod web", False), ("rollout restart deploy/web", False), ("exec web -- ls", False),
    ("get pods --server=https://elsewhere.example", False), ("logs web -fs https://elsewhere.example", False),
    ("get pods -l 'x --token=abc y' | wc -l", False), ("get secret db -o yaml", False), ("cluster-info dump", False),
    ("cluster-info --warnings-as-errors dump --output-directory=/tmp/x", False), ("cluster-info -A 'dump'", False),
])
def test_ask_mode_only_reads_a_cluster(monkeypatch, command, reads):
    import utils.auth.command_policy as policy
    import utils.cloud.cloud_utils as cloud_utils
    monkeypatch.setattr(policy, "read_only_allow_covers", lambda *_a, **_k: False)
    tool, seen = _tool(monkeypatch)
    monkeypatch.setattr(cloud_utils, "get_mode_from_context", lambda: "ask")
    answer = json.loads(tool.on_prem_kubectl(command, "c1", user_id="u1"))
    assert answer["success"] is reads and ("sent" in seen) is reads
    if not reads:
        assert answer["code"] == "READ_ONLY_MODE" and "Ask mode" in answer["error"]
        assert "gated" not in seen, "nobody is asked to approve a command that will not run"
    monkeypatch.setattr(cloud_utils, "get_mode_from_context", lambda: "agent")
    assert json.loads(tool.on_prem_kubectl(command, "c1", user_id="u1"))["success"], "Agent mode is left to the gate"


def test_ask_mode_runs_what_the_organization_marked_read_only_on_a_cluster(monkeypatch):
    import utils.auth.command_policy as policy
    import utils.auth.stateless_auth as auth
    import utils.cloud.cloud_utils as cloud_utils
    monkeypatch.setattr(auth, "get_org_id_for_user", lambda _user: "org")
    monkeypatch.setattr(policy, "read_only_allow_covers", lambda _org, command, **_k: command == "kubectl exec web -- date")
    monkeypatch.setattr(cloud_utils, "get_mode_from_context", lambda: "ask")
    tool, seen = _tool(monkeypatch)
    assert json.loads(tool.on_prem_kubectl("exec web -- date", "c1", user_id="u1"))["success"]
    assert seen["sent"] == "exec web -- date"


def test_a_failed_kubectl_is_reported_as_it_was_not_filtered(monkeypatch):
    tool, _seen = _tool(monkeypatch, success=False)
    answer = json.loads(tool.on_prem_kubectl("logs x | grep -c y", "c1", user_id="u1"))
    assert not answer["success"] and answer["error"] == "boom"


def test_an_explicitly_empty_regexp_matches_every_line_like_dash_e_with_an_empty_pattern():
    assert run("logs x | grep -c --regexp=")[1] == run("logs x | grep -c -e ''")[1] == "5"


def test_wc_counts_bytes_for_dash_c_and_characters_for_dash_m():
    assert run("logs x | wc -c", "\u00e9\n")[1] == "3"
    assert run("logs x | wc -m", "\u00e9\n")[1] == "2"
    assert run("logs x | wc --bytes", "\u00e9\n")[1] == "3"
    assert run("logs x | wc --chars", "\u00e9\n")[1] == "2"


def test_a_later_tail_count_replaces_an_earlier_plus_count():
    assert run("logs x | tail -n +3 -n 2", "1\n2\n3\n4\n5\n")[1] == "4\n5"
    assert run("logs x | tail -n 2 -n +3", "1\n2\n3\n4\n5\n")[1] == "3\n4\n5"


def test_sort_n_tells_apart_numbers_a_float_would_make_equal():
    big, bigger = "9007199254740993", "9007199254740992"
    assert run("logs x | sort -n", big + "\n" + bigger + "\n")[1] == bigger + "\n" + big
    assert run("logs x | sort -n", "5\n-3\nabc\n")[1] == "-3\nabc\n5"


def test_wc_l_counts_newline_characters_so_an_unterminated_last_line_is_not_counted():
    assert run("logs x | wc -l", "error")[1] == "0"
    assert run("logs x | wc -l", "a\nerror")[1] == "1"
    assert run("logs x | tail -n 1 | wc -l", "a\nerror")[1] == "0"
    assert run("logs x | grep error | wc -l", "a\nerror")[1] == "1"
