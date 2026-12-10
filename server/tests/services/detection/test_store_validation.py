"""What may be saved as a check.

A check runs unattended with the org's cloud access, so the definition is the
only place a write could get in. These cases are the ways one could.
"""

import pytest

from services.detection.store import normalize_definition, normalize_origin


def _definition(**overrides):
    raw = {
        "name": "checkout crashloops",
        "prediction": "checkout pods enter CrashLoopBackOff",
        "asset": "checkout",
        "pattern": "Pod-CrashLoop",
        "provider": "GCP",
        "command": "kubectl get pods -n checkout --no-headers | grep -c CrashLoopBackOff",
        "assertion": {"expect": "number", "op": "eq", "value": 0},
        "interval_seconds": 300,
    }
    raw.update(overrides)
    return raw


def test_a_read_only_check_is_accepted_and_keys_are_normalised():
    definition, problem = normalize_definition(_definition())
    assert problem == ""
    # Pattern and provider are grouping keys: case drift in model output must
    # not split one pattern's record in two.
    assert definition["pattern"] == "pod-crashloop"
    assert definition["provider"] == "gcp"


@pytest.mark.parametrize("command", [
    "kubectl delete pod checkout-1 -n checkout",
    "kubectl get pods -n checkout && kubectl delete pod checkout-1 -n checkout",
    "kubectl get cm script -o jsonpath='{.data.sh}' | bash",
    "kubectl get pods -n checkout > /tmp/pods",
    "kubectl get secrets -n checkout",
])
def test_a_command_that_writes_or_reads_credentials_is_refused(command):
    definition, problem = normalize_definition(_definition(command=command))
    assert definition is None
    assert "not read-only" in problem


@pytest.mark.parametrize("interval", [60, 299, True, "300", 300.0, 2 ** 31])
def test_an_interval_below_the_floor_or_not_an_integer_is_refused(interval):
    definition, problem = normalize_definition(_definition(interval_seconds=interval))
    assert definition is None
    assert "interval_seconds" in problem


def test_a_check_with_no_stated_failure_is_refused():
    definition, problem = normalize_definition(_definition(prediction="   "))
    assert definition is None
    assert "prediction" in problem


def test_origin_must_be_a_known_kind():
    assert normalize_origin({"kind": "incident", "ref": "INC 12"})[0] == {"kind": "incident", "ref": "INC 12"}
    assert normalize_origin({"kind": "because", "ref": ""})[0] is None


def test_an_onprem_check_needs_its_cluster_and_pipes_only_into_filters_aurora_applies():
    # That executor has no shell. A pipe into grep, wc, head, tail, sort or uniq
    # is applied by Aurora to kubectl's output; anything else would reach kubectl
    # as arguments and the check would error on every run, forever.
    onprem = dict(provider="onprem_kubectl", command="kubectl get pods -n checkout --no-headers",
                  assertion={"expect": "lines", "op": "gte", "value": 1})
    assert normalize_definition(_definition(**onprem))[0] is None
    assert normalize_definition(_definition(**onprem, target="cluster-7"))[1] == ""
    counted = dict(onprem, target="cluster-7", assertion={"expect": "number", "op": "gte", "value": 1},
                   command="kubectl get pods -n checkout --no-headers | grep -c Running")
    assert normalize_definition(_definition(**counted))[1] == ""
    for command in ("kubectl get pods -n checkout | cut -d' ' -f1",
                    "kubectl get pods -n checkout && kubectl get nodes",
                    "kubectl get pods -n checkout | grep -f /etc/passwd"):
        refused = dict(onprem, target="cluster-7", command=command)
        assert normalize_definition(_definition(**refused))[0] is None, command


@pytest.mark.parametrize("field", ["name", "asset", "pattern"])
def test_an_identifier_cannot_carry_chat_mention_syntax(field):
    # These reach an incident title that the agent posting to chat reads.
    definition, problem = normalize_definition(_definition(**{field: "checkout <!channel>"}))
    assert definition is None
    assert field in problem


def test_a_run_that_names_no_claim_releases_none():
    # A task queued by an earlier version carries no claim. It must not clear
    # the claim of the run that has since replaced it.
    from services.detection.store import _release_claim

    class Cursor:
        statements = []

        def execute(self, sql, params=None):
            self.statements.append(sql)

    cursor = Cursor()
    _release_claim(cursor, "check-1", None)
    assert cursor.statements == []
    _release_claim(cursor, "check-1", "2026-11-20T10:00:00+00:00")
    assert len(cursor.statements) == 1


@pytest.mark.parametrize("asset", [
    "nginx deployment (demo namespace, kind-aurora-detect)",
    "checkout service",
    "checkout,payments",
])
def test_an_asset_must_be_the_bare_name_an_incident_would_carry(asset):
    # A check is credited only when an incident names the same asset. A
    # descriptive asset can never match one, so the check could never be promoted.
    definition, problem = normalize_definition(_definition(asset=asset))
    assert definition is None
    assert "asset" in problem


@pytest.mark.parametrize("asset", ["checkout", "orders-db", "shop/checkout", "api.v2", "queue:orders"])
def test_ordinary_service_names_are_accepted(asset):
    assert normalize_definition(_definition(asset=asset))[1] == ""


@pytest.mark.parametrize("command", [
    "kubectl get pods -n checkout -w",
    "kubectl get pods -n checkout --watch=true",
    "kubectl logs deploy/checkout -n checkout --follow",
    "kubectl logs deploy/checkout -n checkout -f",
])
def test_a_command_that_never_finishes_is_refused(command):
    # These are reads, so the read-only classifier lets them through, but each
    # run would hold a worker until the timeout.
    definition, problem = normalize_definition(_definition(command=command))
    assert definition is None
    assert "answer once" in problem


def test_only_flags_that_keep_a_command_open_are_refused():
    from services.detection.store import streaming_flag

    never_finish = (
        "kubectl get pods -w", "kubectl get pods --watch", "kubectl get pods --watch-only",
        "kubectl logs -f deploy/checkout", "kubectl logs deploy/checkout --follow=true",
    )
    answer_once = (
        "kubectl get deployments -f deployment.yaml",       # -f names a file here
        "kubectl get pods --watch=false",
        "kubectl get pods -n shop",
    )
    assert all(streaming_flag(c) for c in never_finish)
    assert not any(streaming_flag(c) for c in answer_once)


def test_a_laptop_check_must_be_one_program_with_no_shell():
    from services.detection import store

    base = dict(
        name="orders-pods-crashloop", prediction="orders pods crash", asset="orders",
        pattern="pod-crashloop", provider="laptop",
        assertion={"expect": "lines", "op": "eq", "value": 0},
    )
    good = dict(base, command="kubectl get pods -n orders --context prod --field-selector=status.phase=Failed --no-headers")
    piped = dict(base, command="kubectl get pods -n orders | grep -c CrashLoop")
    write = dict(base, command="kubectl delete pod orders-1")
    other = dict(base, command="curl https://example.com/health")

    assert store.normalize_definition(good)[1] == ""
    assert "no shell" in store.normalize_definition(piped)[1]
    assert "not read-only" in store.normalize_definition(write)[1]
    assert "not read-only" in store.normalize_definition(other)[1]


def test_due_checks_of_an_unreachable_provider_are_not_claimed():
    from services.detection import store

    class Cursor:
        def __init__(self):
            self.params = None
        def execute(self, sql, params):
            self.sql, self.params = sql, params
        def fetchall(self):
            return []

    cursor = Cursor()
    store.claim_due_checks(cursor, "org-1", 20, skip_providers=("laptop",))
    assert "NOT (provider = ANY(%s))" in cursor.sql
    assert cursor.params[2] == ["laptop"]

    store.claim_due_checks(cursor, "org-1", 20)
    assert cursor.params[2] == []


def test_laptop_checks_are_claimed_only_for_the_people_whose_laptop_is_open():
    from services.detection import store

    class Cursor:
        def execute(self, sql, params):
            self.sql, self.params = " ".join(sql.split()), params
        def fetchall(self):
            return []

    cursor = Cursor()
    store.claim_due_checks(cursor, "org-1", 20, only_creators=("laptop", ["ana", "ben"]))
    assert "AND (%s::text IS NULL OR provider <> %s OR created_by = ANY(%s))" in cursor.sql
    assert cursor.params[2:6] == ([], "laptop", "laptop", ["ana", "ben"])

    # Without it the clause lets every check through.
    store.claim_due_checks(cursor, "org-1", 20)
    assert cursor.params[2:6] == ([], None, None, [])
