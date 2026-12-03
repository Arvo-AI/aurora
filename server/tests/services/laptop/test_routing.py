"""Which laptop a command goes to, and what the agent is told when none can take it."""

from datetime import datetime, timezone

import pytest

from services.laptop import routing
from services.laptop.store import Install


def _install(install_id, user_id="owner", *, tools, seen=1, shared=False):
    return Install(
        id=install_id, org_id="org-1", user_id=user_id, name=install_id,
        inventory={"tools": tools},
        last_seen_at=datetime.fromtimestamp(seen, tz=timezone.utc), shared=shared,
    )


def _aws(*profiles, runnable=True):
    return {"id": "aws", "runnable": runnable,
            "accounts": [{"name": p, "in_scope": True} for p in profiles]}


@pytest.fixture
def org(monkeypatch):
    state = {"installs": [], "live": set()}
    monkeypatch.setattr(routing, "org_installs", lambda user_id, org_id: state["installs"])
    monkeypatch.setattr(routing.channel, "live_ids", lambda ids: set(ids) & state["live"])
    monkeypatch.setattr(routing, "runner_enabled", lambda: True)
    return state


def test_no_laptop_at_all(org):
    route = routing.pick("owner", "org-1", ["aws", "s3", "ls"])
    assert route.install is None and route.code == routing.NOT_CONNECTED


def test_a_laptop_without_the_program_is_not_asked(org):
    org["installs"] = [_install("a", tools=[_aws("work")])]
    org["live"] = {"a"}
    route = routing.pick("owner", "org-1", ["kubectl", "get", "pods"])
    assert route.code == routing.TOOL_MISSING


def test_a_program_the_laptop_only_found_is_not_runnable(org):
    org["installs"] = [_install("a", tools=[_aws("work", runnable=False)])]
    org["live"] = {"a"}
    assert routing.pick("owner", "org-1", ["aws", "s3", "ls"]).code == routing.TOOL_MISSING
    assert routing.has_usable_install(org["installs"]) is False


def test_a_profile_no_laptop_has_in_scope_is_named_in_the_refusal(org):
    org["installs"] = [_install("a", tools=[_aws("work")])]
    org["live"] = {"a"}
    route = routing.pick("owner", "org-1", ["aws", "s3", "ls", "--profile", "personal"])
    assert route.code == routing.OUT_OF_SCOPE
    assert "personal" in route.reason and "work" in route.reason


def test_the_command_goes_to_the_laptop_that_has_the_named_profile(org):
    org["installs"] = [_install("a", tools=[_aws("work")]), _install("b", tools=[_aws("eu")])]
    org["live"] = {"a", "b"}
    assert routing.pick("owner", "org-1", ["aws", "s3", "ls", "--profile=eu"]).install.id == "b"


def test_a_closed_laptop_is_offline_not_an_error_in_the_command(org):
    org["installs"] = [_install("a", tools=[_aws("work")])]
    route = routing.pick("owner", "org-1", ["aws", "s3", "ls"])
    assert route.install is None and route.code == routing.OFFLINE
    assert routing.any_online("owner", "org-1") is False


def test_the_askers_own_laptop_is_preferred_then_the_shared_one_seen_last(org):
    org["installs"] = [
        _install("old", "someone", tools=[_aws("work")], seen=10, shared=True),
        _install("new", "someone", tools=[_aws("work")], seen=20, shared=True),
        _install("mine", "owner", tools=[_aws("work")], seen=5),
    ]
    org["live"] = {"old", "new", "mine"}
    assert routing.pick("owner", "org-1", ["aws", "s3", "ls"]).install.id == "mine"
    assert routing.pick("another", "org-1", ["aws", "s3", "ls"]).install.id == "new"


def test_a_colleagues_laptop_runs_nothing_for_anyone_else_until_it_is_shared(org):
    org["installs"] = [_install("theirs", "someone", tools=[_aws("work")])]
    org["live"] = {"theirs"}
    route = routing.pick("another", "org-1", ["aws", "s3", "ls"])
    assert route.install is None and route.code == routing.NOT_SHARED
    assert "shares it" in route.reason
    assert routing.any_online("another", "org-1") is False
    assert routing.usable_installs("another", "org-1") == []
    # Its owner is not affected.
    assert routing.pick("someone", "org-1", ["aws", "s3", "ls"]).install.id == "theirs"
    assert routing.any_online("someone", "org-1") is True

    org["installs"] = [_install("theirs", "someone", tools=[_aws("work")], shared=True)]
    assert routing.pick("another", "org-1", ["aws", "s3", "ls"]).install.id == "theirs"
    assert routing.any_online("another", "org-1") is True


def test_an_unshared_laptop_does_not_take_a_command_a_shared_one_cannot(org):
    """The named profile is only on a colleague's private laptop: out of scope, not theirs to use."""
    org["installs"] = [
        _install("private", "someone", tools=[_aws("prod")]),
        _install("shared", "someone-else", tools=[_aws("work")], shared=True),
    ]
    org["live"] = {"private", "shared"}
    route = routing.pick("another", "org-1", ["aws", "s3", "ls", "--profile", "prod"])
    assert route.install is None and route.code == routing.OUT_OF_SCOPE
    assert "(in scope: work)" in route.reason


def test_whose_checks_can_run_follows_the_laptops_that_are_open(org):
    org["installs"] = [
        _install("a", "ana", tools=[_aws("work")]),
        _install("b", "ben", tools=[_aws("work")]),
        _install("c", "cy", tools=[_aws("work")], shared=True),
    ]
    assert routing.reach("anyone", "org-1") == []
    org["live"] = {"a", "b"}
    assert routing.reach("anyone", "org-1") == ["ana", "ben"]
    # A shared laptop that is open runs anyone's.
    org["live"] = {"a", "c"}
    assert routing.reach("anyone", "org-1") is None


def test_the_switch_turns_routing_off(org, monkeypatch):
    org["installs"] = [_install("a", tools=[_aws("work")])]
    org["live"] = {"a"}
    monkeypatch.setattr(routing, "runner_enabled", lambda: False)
    assert routing.pick("owner", "org-1", ["aws", "s3", "ls"]).install is None
    assert routing.any_online("owner", "org-1") is False


def _gh(*hosts):
    return {"id": "gh", "runnable": True, "accounts": [{"name": h, "in_scope": True} for h in hosts]}


def test_a_github_server_is_named_in_the_repository_and_picks_the_laptop_signed_in_to_it(org):
    org["installs"] = [_install("public", tools=[_gh("github.com")]),
                       _install("company", tools=[_gh("ghe.acme.com")])]
    org["live"] = {"public", "company"}
    # Most gh commands take no --hostname: the server is the first part of --repo.
    for argv in (["gh", "pr", "list", "--repo", "ghe.acme.com/Acme/api"],
                 ["gh", "pr", "list", "-R", "GHE.Acme.com/Acme/api"],
                 ["gh", "api", "repos/Acme/api", "--hostname", "ghe.acme.com"]):
        assert routing.pick("owner", "org-1", argv).install.id == "company", argv
    route = routing.pick("owner", "org-1", ["gh", "pr", "list", "--repo", "other.example/Acme/api"])
    assert route.code == routing.OUT_OF_SCOPE
    # OWNER/REPO names no server.
    assert routing._named_scope(["gh", "pr", "list", "--repo", "Acme/api"]) is None
