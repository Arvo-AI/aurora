"""Connecting an AWS account starts discovery, as connecting any other connector does."""
import ast
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

# Read, not imported: the module needs boto3, which the test image does not carry.
_ROUTES = ast.parse((Path(__file__).resolve().parents[2] / "routes" / "aws" / "onboarding.py").read_text())


def _calls(name: str) -> set:
    (function,) = [node for node in _ROUTES.body if isinstance(node, ast.FunctionDef) and node.name == name]
    return {node.func.id for node in ast.walk(function) if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)}


@pytest.mark.parametrize("route", ["set_aws_role", "bulk_register_aws_accounts", "reconnect_aws_account"])
def test_every_way_of_connecting_an_account_asks_for_discovery(route):
    assert "_discover_soon" in _calls(route)


def test_disconnecting_an_account_asks_for_none():
    assert "_discover_soon" not in _calls("delete_aws_account")


def test_the_routes_ask_through_the_one_function_that_queues_discovery():
    assert "schedule_prediscovery" in _calls("_discover_soon")


def test_discovery_is_queued_once_in_ten_minutes(monkeypatch):
    import utils.auth.token_management as token_management
    import utils.cache.redis_client as redis_client

    held, queued = set(), []
    redis = MagicMock()
    redis.set.side_effect = lambda key, *_a, **_k: key not in held and not held.add(key)
    monkeypatch.setattr(redis_client, "get_redis_client", lambda: redis)
    monkeypatch.setitem(sys.modules, "chat.background.prediscovery_task", SimpleNamespace(
        run_prediscovery=SimpleNamespace(apply_async=lambda **k: queued.append(k))))
    token_management.schedule_prediscovery("u1")
    token_management.schedule_prediscovery("u1")
    assert queued == [{"kwargs": {"user_id": "u1", "trigger": "new_connector"}, "countdown": 600}]
