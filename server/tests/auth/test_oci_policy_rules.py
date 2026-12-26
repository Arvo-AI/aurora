"""The Oracle Cloud allow rule in the command-policy templates.

The rule lets `oci` reads through an org allowlist that would otherwise deny
every `oci` command, and it must not let a write through. It is not what makes
the connector read-only: the connector refuses on its own grammar in every
mode, before the policy is asked. So what the rule matches beyond a write (a
credential read, an identity option) is pinned here as the connector's to refuse.
"""
import re
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import pytest

from connectors.oci_connector.exec_env import OciRefused, join_continued_lines, parse_oci_command
from utils.auth import command_policy
from utils.auth.command_policy import (
    OCI_READ_RULE, _split_compound_command, ensure_oci_read_rule, get_policy_templates, validate_pattern,
)
from utils.security.read_only_classifier import describe_rejection

PATTERN = OCI_READ_RULE["pattern"]
RULE = re.compile(PATTERN)
C = "--compartment-id ocid1.compartment.oc1..aaaa"

WRITES = [
    # An unknown boolean root option used to swallow the action after it.
    "oci logging log-group --no-retry delete --log-group-id x --force",
    # A resource named after a read verb used to satisfy the read check.
    "oci logging log-group change-compartment --log-group-id x",
    "oci log-analytics namespace offboard --namespace-name n",
    # `export` and `query` are generic read verbs; here they write.
    "oci compute image export to-object --image-id x -bn b --name n",
    "oci nosql query execute --statement 'DELETE FROM t'",
    # Ordinary writes.
    "oci compute instance action --action STOP --instance-id x",
    "oci compute instance terminate --instance-id x",
    "oci os object put -bn b --file /etc/hostname",
    "oci os object bulk-download -bn b --download-dir /tmp/x",
    "oci ce node-pool update --node-pool-id x --size 9",
    "oci ce cluster create-kubeconfig --cluster-id x",
    # Credential minting.
    "oci ce cluster generate-token --cluster-id x",
    "oci db autonomous-database generate-wallet --autonomous-database-id x --file w.zip --password p",
    # A read word that is not the action: mid-path, part of a word, an option's value.
    "oci compute instance list terminate --instance-id x",
    "oci compute instance relist --instance-id x",
    "oci compute instance terminate --instance-id x --display-name get",
    "oci compute instance action --instance-id x --action STOP --query list",
    # A leading --region does not make the next word an action.
    "oci --region us-ashburn-1 compute instance terminate --instance-id x",
    "oci --region list",
    # No action at all, or commands that only manage the CLI.
    "oci", "oci setup config", "oci session authenticate",
    "oci raw-request --http-method GET --target-uri https://example.test",
    # Wrappers and other programs.
    "command oci log-analytics namespace offboard --namespace-name n",
    "sudo oci compute instance list",
]


def _rule(rule_id, mode, raw):
    return command_policy.PolicyRule(
        id=rule_id, mode=mode, pattern=raw["pattern"], description=raw["description"],
        priority=raw["priority"], compiled=re.compile(raw["pattern"]))


def test_the_rule_is_in_every_template_and_is_one_an_admin_could_save():
    for template in get_policy_templates():
        assert [rule for rule in template["allow"] if rule["pattern"].startswith("^oci")] == [OCI_READ_RULE]
    # The settings page validates a rule when it is edited.
    assert validate_pattern(PATTERN) is None


def test_rule_cannot_lift_ask_mode():
    # Only a rule of scope "read_only" is read by read_only_allow_covers.
    assert "scope" not in OCI_READ_RULE
    assert _rule(1, "allow", OCI_READ_RULE).scope == "agent"


@pytest.mark.parametrize("command", WRITES)
def test_rule_matches_no_write(command):
    assert describe_rejection(command), command
    # What the policy engine tests the rule against: the part before a pipe.
    assert not RULE.search((_split_compound_command(command) or [command])[0]), command


@pytest.mark.parametrize("command", [
    "OCI compute instance list",
    "oci compute instance LIST",
    # Not writes, and not commands the rule is for: no command path, another program.
    "oci list", "ocistuff compute instance list",
])
def test_rule_leaves_unusual_spellings_of_a_read_unmatched(command):
    assert not RULE.search(command), command


@pytest.mark.parametrize("command", [
    "oci iam region-subscription list --region us-ashburn-1",
    f"oci compute instance list {C} --region us-ashburn-1 --all",
    (f"oci monitoring metric-data summarize-metrics-data {C} --namespace oci_lbaas "
     "--query-text 'HttpResponses[1m].sum()' --start-time 2026-12-16T09:00:00Z"),
    ("oci logging-search search-logs --time-start a --time-end b --search-query "
     "\"search \\\"ocid1.compartment.oc1..a\\\" | sort by datetime desc\""),
    f"oci network ip-sec-connection list {C}",
    "oci certificates certificate get --certificate-id x",
    "oci lb load-balancer-health get --load-balancer-id x --output table",
    "oci os ns get",
    "oci os object head -bn b --name k",
    "oci search resource structured-search --query-text 'query instance resources'",
    "oci usage-api usage-summary request-summarized-usages --tenant-id x",
    f"oci --region sa-saopaulo-1 compute instance list {C}",
    f"oci --region=sa-saopaulo-1 ce cluster list {C}",
    f"oci --region us-ashburn-1 --no-retry compute instance list {C}",
    f"oci --no-retry logging log-group list {C}",
    "oci compute --help",
    "oci goldengate deployment list --compartment-id x",
])
def test_rule_matches_common_reads_which_the_connector_runs(command):
    assert RULE.search(command), command
    assert describe_rejection(command) == "", command
    assert parse_oci_command(command)[0][0] == "oci"


@pytest.mark.parametrize("command", [
    # Credential reads and reads that hand back stored data.
    "oci secrets secret-bundle get --secret-id x",
    "oci compute instance get-windows-initial-creds --instance-id x",
    "oci os object get -bn b --name k --file -",
    "oci compute console-history get-content --instance-console-history-id x --file /tmp/out",
    # Identity and endpoint.
    f"oci compute instance list {C} --auth instance_principal",
    f"oci compute instance list {C} --endpoint https://example.test",
    f"oci compute instance list {C} --region example.test/x",
])
def test_what_the_rule_leaves_to_the_connector_is_refused_there(command):
    assert RULE.search(command), command
    with pytest.raises(OciRefused):
        parse_oci_command(command)


def _verdict(command):
    """What the policy engine says of *command* in an org that uses the first template."""
    template = get_policy_templates()[0]
    allow = [_rule(i, "allow", raw) for i, raw in enumerate(template["allow"])]
    deny = [_rule(100 + i, "deny", raw) for i, raw in enumerate(template["deny"])]
    states = command_policy.ListStates(allowlist_enabled=True, denylist_enabled=True)
    with patch.object(command_policy, "_get_cached", return_value=(allow, deny, states)):
        return command_policy.evaluate_compound_command("org-1", command)


def test_policy_engine_allows_an_oci_read_and_denies_a_write_with_the_template():
    read = _verdict(f"oci compute instance list {C} | grep RUNNING | head -5")
    write = _verdict("oci compute instance terminate --instance-id x --display-name get")
    assert read.allowed is True
    assert write.allowed is False
    assert write.allowlist_exhausted is True


def test_policy_engine_reads_a_continued_line_as_one_command():
    # A rule is matched against one line, so the engine joins them as the shell does.
    continued = f"oci compute instance list \\\n  {C} \\\n  --query 'data[].id'"
    assert _verdict(continued).allowed is True
    assert _verdict(f"oci compute instance list {C}\noci compute instance terminate").allowed is False
    assert _verdict(join_continued_lines(continued)).allowed is True


# ensure_oci_read_rule: existing orgs get the rule when an admin connects.
@contextmanager
def _db(rowcount=0, wanted=False):
    cursor = MagicMock(rowcount=rowcount)
    cursor.fetchone.return_value = (wanted,)
    pool = MagicMock()
    pool.get_admin_connection.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value = cursor
    with patch("utils.db.connection_pool.db_pool", pool), \
         patch("routes.audit_routes.record_audit_event") as audit, \
         patch.object(command_policy, "invalidate_cache") as invalidate:
        yield cursor, audit, invalidate


def test_an_admin_adds_the_rule_to_an_org_seeded_before_oci():
    with _db(rowcount=1) as (cursor, audit, invalidate):
        assert ensure_oci_read_rule("user-1", "org-1", True) == "added"
    sql, params = cursor.execute.call_args.args
    # Only an org that has allow rules, and not one that already has this pattern.
    assert "WHERE EXISTS" in sql
    assert "AND NOT EXISTS" in sql
    assert "ON CONFLICT (org_id, mode, pattern, source) DO NOTHING" in sql
    assert params == {**OCI_READ_RULE, "org": "org-1", "user": "user-1"}
    invalidate.assert_called_once_with("org-1")
    assert audit.call_args.args[:5] == ("org-1", "user-1", "add_command_policy_rule", "command_policy", "oci")


@pytest.mark.parametrize("wanted, answer", [(True, "needed"), (False, "")])
def test_someone_who_may_not_edit_the_policy_adds_nothing(wanted, answer):
    # An admin who deleted the rule does not get it back from a member's reconnect.
    with _db(rowcount=1, wanted=wanted) as (cursor, audit, invalidate):
        assert ensure_oci_read_rule("user-1", "org-1", False) == answer
    assert not any("INSERT" in call.args[0] for call in cursor.execute.call_args_list)
    audit.assert_not_called()
    invalidate.assert_not_called()


@pytest.mark.parametrize("rowcount, org_id", [(0, "org-1"), (1, None)], ids=["nothing-inserted", "no-org"])
def test_ensure_adds_nothing(rowcount, org_id):
    with _db(rowcount) as (_cursor, audit, invalidate):
        assert ensure_oci_read_rule("user-1", org_id, True) == ""
    audit.assert_not_called()
    invalidate.assert_not_called()
