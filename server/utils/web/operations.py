"""What a person can do in Aurora, read off Flask's own routes and their permission decorators."""

import inspect
import re
from functools import lru_cache

from flask import request

from services.detection import checks_enabled
from utils.auth import mcp_access
from utils.auth.enforcer import enforce_with_reload
from utils.auth.stateless_auth import get_org_id_from_request

# The names a handler reads from its body or query, so a caller knows what to send.
_FIELDS = re.compile(r"""\b(args|data|body|payload)(?:\.get\(\s*|\[)["'](\w+)["']""")


@lru_cache(maxsize=None)
def _describe(view) -> tuple:
    source = inspect.getsource(inspect.unwrap(view))
    found = {kind: [] for kind in ("query", "body")}
    for where, name in _FIELDS.findall(source):
        names = found["query" if where == "args" else "body"]
        if name not in names:
            names.append(name)
    return (inspect.getdoc(view) or "").split("\n")[0], found


# How the words of a route's name are written.
_WRITTEN = {**{word: word.upper() for word in ("acl", "aws", "dns", "gcp", "mcp", "oci", "rca", "sa", "ssh", "vm")},
            **{word: word.capitalize() for word in ("bitbucket", "cloudflare", "confluence", "google", "jira", "notion", "scaleway",
                                                    "slack", "tailscale", "teams")},
            "github": "GitHub", "gitlab": "GitLab", "org": "organization", "pagerduty": "PagerDuty"}
_ENDS = re.compile(r"delet|remov|disconnect|clear|revok|cancel|unlink|deactivat", re.IGNORECASE)


def in_words(view, rule: str, method: str = "") -> str:
    """What a route does, short, as a person is asked about it: "Update action"."""
    named, where = view.__name__.replace("_", " "), rule.strip("/").split("/")[0]
    if " " not in named:  # "disconnect", "retire": its own docs say what
        named = re.sub(r"^[A-Z]+ /\S* - ", "", _describe(view)[0]).split(". ")[0].rstrip(".") or named
        named = re.sub(r"\s*\([^)]*\)", "", named).replace("the caller was", "you were")
    named = re.sub(r"^(.+) disconnect$", r"disconnect \1", re.sub(r"^put ", "save ", named))
    plain = re.sub(r" (?:post|put|write|detail)$", "", named)  # the method, not what it does
    if method == "DELETE" and not _ENDS.search(plain):
        plain = "delete " + re.sub(r"^(?:save|set|update) ", "", plain)
    elif plain != named and not _ENDS.search(plain):
        plain = "save " + plain
    named = " ".join(_WRITTEN.get(word, word) for word in plain.split(" "))
    if where != "api" and re.split("[_-]", where)[0] not in named.lower():
        named += " (%s)" % where.removesuffix("_api")
    return named[:1].upper() + named[1:]


def rank(operations: list, query: str, limit: int) -> list:
    """Best match first. Words are compared by their first five letters, and a rare word counts for more."""
    words = {w[:5] for w in re.findall(r"[a-z0-9]{3,}", query.lower())}
    texts = [" ".join([op["name"], op["what"], *op["query"], *op["body"]]).lower() for op in operations]
    weight = {w: 1 / (1 + sum(w in text for text in texts)) for w in words}
    scored = [
        (-sum(weight[w] * (2 if w in op["name"].lower() else 1) for w in words if w in text), len(op["name"]), i)
        for i, (op, text) in enumerate(zip(operations, texts))
    ]
    return [operations[i] for score, _, i in sorted(scored)[:max(limit, 0)] if score or not words]


def may_run(view, user_id: str) -> bool:
    """Whether the caller's role has the permission this route names."""
    permission = getattr(view, "aurora_permission", None)
    return permission is not None and (
        not permission[0] or enforce_with_reload(user_id, get_org_id_from_request(), *permission))


def find_operations(app, user_id: str, query: str, limit: int) -> list:
    may, operations = {}, []
    for rule in app.url_map.iter_rules():
        view = app.view_functions[rule.endpoint]
        permission = getattr(view, "aurora_permission", None)
        if permission not in may:
            may[permission] = may_run(view, user_id)
        if re.match(r"/api/detection/(checks|questions)", rule.rule) and not checks_enabled():
            continue  # it could only answer that the older monitoring is off
        for method in sorted(rule.methods - {"HEAD", "OPTIONS"}):
            if not may[permission]:
                continue
            where = mcp_access.only_in_web(view, method, rule.rule)
            if where or not mcp_access.route_refusal(view, method, rule.rule, request.headers):
                doc, fields = _describe(view)
                operations.append({"name": f"{method} {rule.rule}", "what": f"{view.__name__.replace('_', ' ')}. {doc}",
                                   **fields, **({"not_here": where} if where else {})})
    # What only the web app does is listed too: "remove Sam" is answered with where, rather than with nothing.
    return rank(operations, query, limit)
