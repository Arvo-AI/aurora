"""Verify every connector route has RBAC decorators.

This test statically inspects all Python files under ``server/routes/`` that
define Flask connector blueprints and asserts that every route function is
wrapped with ``@require_permission`` (or ``@require_auth_only`` for routes
that intentionally skip permission checks, like event webhooks).

If a new connector is added without RBAC decorators, this test fails in CI
before code review even starts.
"""

import ast
import os
import re
from pathlib import Path
from typing import List, Set, Tuple

import pytest

from utils.providers import CONNECTOR_DIRS

ROUTES_DIR = Path(__file__).resolve().parent.parent.parent / "routes"

# Files that are legitimately exempt from RBAC (webhook receivers that
# validate via HMAC/signing secret, internal task modules, helpers, etc.).
EXEMPT_FILES: Set[str] = {
    "slack_events.py",
    "slack_events_helpers.py",
    "google_chat_events.py",
    "google_chat_events_helpers.py",
    "teams_events.py",
    "teams_events_helpers.py",
    "tasks.py",
    "config.py",
    "helpers.py",
    "oauth_utils.py",
    "oauth2_auth_code_flow.py",
    "pagerduty_helpers.py",
    "runbook_utils.py",
    "root_project_service.py",
    "root_project_tasks.py",
    # The API the aurora CLI calls from a laptop. There is no session: every
    # route but account creation resolves the laptop's own bearer token
    # (require_install), and identity headers are refused outright.
    "laptop_cli_routes.py",
}

RBAC_DECORATORS = {"require_permission", "require_auth_only"}

# Known RBAC violations tracked for follow-up.  Each entry is
# "relative/path.py:func_name".  Remove entries as they're fixed.
KNOWN_VIOLATIONS: Set[str] = set()

# Function names that are legitimately exempt from RBAC:
#  - OAuth callbacks: called by provider redirects, auth is via state param
#  - Webhooks: called by external services, auth is via HMAC/signing secret
#  - Setup scripts: static shell scripts served without auth
EXEMPT_FUNCTIONS: Set[str] = {
    # OAuth callbacks (provider redirect — state param validates user)
    "callback",
    "oauth_callback",
    "github_callback",
    "github_app_install_callback",
    # One-click signup (hosted only) — start redirects to GitHub with a signed
    # state; callback validates that state + GitHub-verified installation.
    "github_app_signup_start",
    "github_app_signup_callback",
    # Second hop of the same flow: a signed, single-use token from the callback.
    "github_app_signup_complete",
    # Card's Connect, first half: swaps the install cookie for a short ticket.
    "github_app_link_pending_confirm",
    # Website "Add to Slack" — start redirects to Slack with a signed state;
    # the signup branch of slack_callback validates it.
    "slack_signup_start",
    # "Sign in with Slack" — start redirects to Slack's OpenID page with a
    # signed state + nonce; available only reports whether it is configured.
    "slack_signin_start",
    "slack_signin_available",
    # A laptop's claim link, opened by someone with no session: the link is the
    # proof (single use, one hour) and the answer is a one-time sign-in token.
    "laptop_enter",
    "bitbucket_callback",
    "slack_callback",
    "teams_callback",
    "teams_messages",
    "google_chat_callback",
    # Webhooks (external service push — HMAC/secret validates sender)
    "webhook",
    "github_webhook",
    "bitbucket_webhook",
    "alert_webhook",
    "cloudwatch_alarm_webhook",
    "deployment_webhook",
    # Setup scripts (static content, no user data)
    "home",
    "aws_setup_script",
    "aws_setup_role_script",
    "aws_setup_script_ps1",
    "aws_setup_role_script_ps1",
    "azure_setup_script",
    "azure_setup_script_ps1",
}


def _find_route_functions(filepath: Path) -> List[Tuple[str, int, bool]]:
    """Parse a Python file and return (func_name, lineno, has_rbac) for each
    function decorated with ``@<bp>.route(...)``."""
    try:
        tree = ast.parse(filepath.read_text(), filename=str(filepath))
    except SyntaxError:
        return []

    results: List[Tuple[str, int, bool]] = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        has_route = False
        has_rbac = False
        for dec in node.decorator_list:
            dec_name = _decorator_name(dec)
            if dec_name and "route" in dec_name:
                has_route = True
            if dec_name and dec_name in RBAC_DECORATORS:
                has_rbac = True
        if has_route:
            results.append((node.name, node.lineno, has_rbac))
    return results


def _decorator_name(node: ast.expr) -> str:
    """Extract the callable name from a decorator AST node."""
    if isinstance(node, ast.Call):
        return _decorator_name(node.func)
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Name):
        return node.id
    return ""


def _collect_violations() -> List[str]:
    """Walk connector route files and collect RBAC violations."""
    violations: List[str] = []

    for dirname in sorted(CONNECTOR_DIRS):
        dirpath = ROUTES_DIR / dirname
        if not dirpath.is_dir():
            continue
        for filepath in sorted(dirpath.glob("*.py")):
            if filepath.name.startswith("_"):
                continue
            if filepath.name in EXEMPT_FILES:
                continue
            routes = _find_route_functions(filepath)
            for func_name, lineno, has_rbac in routes:
                if not has_rbac and func_name not in EXEMPT_FUNCTIONS:
                    rel = filepath.relative_to(ROUTES_DIR.parent)
                    key = f"{rel}:{func_name}"
                    if key in KNOWN_VIOLATIONS:
                        continue
                    violations.append(
                        f"{rel}:{lineno} — {func_name}() is missing "
                        f"@require_permission or @require_auth_only"
                    )
    return violations


def test_all_connector_routes_have_rbac():
    """Every connector route function must be wrapped with an RBAC decorator."""
    violations = _collect_violations()
    if violations:
        msg = (
            "Connector routes missing RBAC decorators:\n\n"
            + "\n".join(f"  • {v}" for v in violations)
            + "\n\nSee CLAUDE.md § 'New Connector Checklist' for requirements."
        )
        pytest.fail(msg)
