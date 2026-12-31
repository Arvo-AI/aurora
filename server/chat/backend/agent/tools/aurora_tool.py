"""Aurora itself, by text: find what this person may do in it, then do it through the web app's own route."""

import json
import os
import re
from typing import Any, Dict, Optional

import requests
from pydantic import BaseModel, Field

from utils.auth import waiting_yes


class FindInAuroraArgs(BaseModel):
    query: str = Field(description="What they want to do, e.g. 'invite a member' or 'turn off an action'")


class CallAuroraArgs(BaseModel):
    method: str = Field(description="GET, POST, PUT, PATCH or DELETE")
    path: str = Field(description="A path find_in_aurora returned, with every <placeholder> filled in")
    query: Optional[Dict[str, Any]] = None
    body: Optional[Dict[str, Any]] = None


TOOLS = (
    ("find_in_aurora", FindInAuroraArgs,
     "Find what this person can read or change in Aurora itself: members, roles, actions, monitors, settings, "
     "incidents, connectors. Returns routes with the fields each one reads. One with not_here cannot be called: "
     "tell them where it says it is done."),
    ("call_aurora", CallAuroraArgs,
     "Call a route find_in_aurora returned, as this person. Read the item first (GET), so you name the right one. "
     "A change is not made until they say YES."),
)


def _send(user_id: str, method: str, path: str, query: Any = None, body: Any = None, **headers: str) -> tuple:
    from utils.auth.stateless_auth import get_org_id_for_user
    if not path.startswith("/") or re.search(r"\.\.|%|//|[?#<>\s]", path):
        return 400, {"error": "Send a plain path from find_in_aurora, with its placeholders filled in."}
    resp = requests.request(
        method, os.environ["BACKEND_URL"].rstrip("/") + path, params=query, json=body, timeout=60, allow_redirects=False,
        headers={"X-User-ID": user_id, "X-Org-ID": get_org_id_for_user(user_id), "X-Aurora-Client": "text",
                 "X-Internal-Secret": os.environ["INTERNAL_API_SECRET"], **headers})
    try:
        return resp.status_code, resp.json() if resp.content else {"status": "ok"}
    except ValueError:
        return resp.status_code, {"error": "Aurora did not answer with data."}


def find_in_aurora(query: str, user_id: str = "", **_: Any) -> str:
    return json.dumps(_send(user_id, "GET", "/api/routes", {"q": query})[1])


def call_aurora(method: str, path: str, query: Optional[Dict[str, Any]] = None,
                body: Optional[Dict[str, Any]] = None, user_id: str = "", **_: Any) -> str:
    method = method.upper()
    if method not in ("GET", "POST", "PUT", "PATCH", "DELETE"):
        return json.dumps({"error": "Send GET, POST, PUT, PATCH or DELETE."})
    if method != "GET":
        # Nobody is asked for a YES to what their role or the web app keeps from them.
        status, answer = _send(user_id, method, path, **{"X-Aurora-May-I": "1"})
        if status != 200:
            return json.dumps({"status": status, "answer": answer})
        # The route's own role check runs again when it is called: a viewer gets a viewer's changes.
        name, twin = _name_of(user_id, path)
        deletes = method == "DELETE" or _ENDS_IT.search(path)
        refusal = waiting_yes.hold(f"{method} {path}", any_role=True, type_back=deletes and name or "",
                                   # Two of one name: which one is meant has to show.
                                   says=answer["does"] + (f": {name}" if answer["to_one"] or deletes else "")
                                   + (f" (id {twin})" if twin else ""))
        if refusal:
            return refusal
    status, answer = _send(user_id, method, path, query, body)
    return json.dumps({"status": status, "answer": answer})


# A delete sent as a POST: it takes the item's name too.
_ENDS_IT = re.compile(r"/(disconnect|retire|cancel|cleanup|clear-|force-disconnect)[\w-]*$")


def _name_of(user_id: str, path: str) -> tuple:
    """The item a route is about: its name as Aurora lists it, else its part of the path. And its id when another there has that name."""
    path = path.rstrip("/")
    ended = _ENDS_IT.sub("", path)
    path = path if ended in ("", "/api") else ended
    parent = path
    while parent:  # /api/actions/<id>/trigger: the nearest part of the path that is an item in a list
        parent, _, item = parent.rpartition("/")
        found, names = [_send(user_id, "GET", parent)[1]] if parent and re.search(r"\d|@", item) else [], {}
        while found:
            node = found.pop()
            if isinstance(node, dict) and node.get("id"):
                named = {**(node.get("alert") if isinstance(node.get("alert"), dict) else {}), **node}
                names.setdefault(str(node["id"]), next(  # the outermost: what it holds can carry the same id
                    (str(named[k]) for k in ("name", "title", "email", "description", "pattern")
                     if named.get(k) and (len(str(named[k])) <= 60 or k in ("name", "title", "email"))), str(node["id"])))
            found.extend(node.values() if isinstance(node, dict) else node if isinstance(node, list) else [])
        if item in names:
            return " ".join(names[item].split()), item if list(names.values()).count(names[item]) > 1 else ""
    return path.rpartition("/")[2], ""
