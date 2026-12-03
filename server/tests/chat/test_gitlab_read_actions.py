"""Tests for the GitLab tool's code-reading actions.

Pins what lets an investigation read a GitLab project's code: a file read
that is verbatim and paged (never summarized), in-file search, a directory
listing that follows GitLab's pages, and project code search. GitLab itself
is replaced by a fake ``gitlab_api_request`` that records every call.
"""

import base64
import json
import os
import re
import sys

import pytest

_server_dir = os.path.join(os.path.dirname(__file__), os.pardir, os.pardir)
if os.path.abspath(_server_dir) not in sys.path:
    sys.path.insert(0, os.path.abspath(_server_dir))

from chat.backend.agent.tools import gitlab_tool as gl  # noqa: E402
from chat.backend.agent.tools.bitbucket.utils import PAGE_CONTENT_BUDGET  # noqa: E402

_SHA = "a" * 40
_PROJECT = "group/sub/app"

_HEADER_RE = re.compile(
    r"^\[lines (\d+)-(\d+) of (\d+) — "
    r"(?:pass start_line=(\d+)(?: start_char=(\d+))?(?: commit_sha=([0-9a-f]{40}))?"
    r" to continue|end of file)\]\n"
)


class FakeGitLab:
    """Stands in for gitlab_api_request; answers from a table of handlers."""

    def __init__(self):
        self.calls = []
        self.files = {}
        self.tree_pages = {}
        self.search_hits = []
        self.status = {}

    def file(self, path, text=None, raw_bytes=None, commit=_SHA):
        data = raw_bytes if raw_bytes is not None else text.encode("utf-8")
        self.files[path] = {
            "file_path": path, "encoding": "base64", "size": len(data), "commit_id": commit,
            "content": base64.b64encode(data).decode("ascii"),
        }

    def __call__(self, method, endpoint, user_id, params=None, json_body=None, timeout=30, raw_response=False):
        self.calls.append({"method": method, "endpoint": endpoint, "params": dict(params or {})})
        if endpoint in self.status:
            return {"error": f"GitLab API error ({self.status[endpoint]})"}
        prefix = "/projects/group%2Fsub%2Fapp"
        if endpoint.startswith(prefix + "/repository/files/"):
            from urllib.parse import unquote
            path = unquote(endpoint[len(prefix + "/repository/files/"):])
            return self.files.get(path, {"error": "GitLab API error (404)"})
        if endpoint == prefix + "/repository/tree":
            pages = self.tree_pages.get((params or {}).get("path", ""))
            if pages is None:
                return {"error": "GitLab API error (404)"}
            entries = [entry for batch in pages for entry in batch]
            per_page = (params or {}).get("per_page", 20)
            page = (params or {}).get("page", 1)
            return entries[(page - 1) * per_page:page * per_page]
        if endpoint == prefix + "/search":
            return self.search_hits
        return {"error": "GitLab API error (404)"}


@pytest.fixture
def fake(monkeypatch):
    f = FakeGitLab()
    monkeypatch.setattr(gl, "gitlab_api_request", f)
    monkeypatch.setattr(gl, "is_gitlab_connected", lambda user_id: True)
    monkeypatch.setattr(gl, "_resolve_repository", lambda user_id, repo=None: (repo or _PROJECT, "explicit parameter"))
    return f


def _run(**kwargs):
    return json.loads(gl.gitlab_tool(user_id="u1", **kwargs))


# ---- get_file_contents ------------------------------------------------------

def test_reads_a_file_verbatim_at_the_default_ref(fake):
    text = "const a = 1;\n// naïve — ünïcode\nmodule.exports = a;\n"
    fake.file("src/app/index.js", text)

    out = _run(action="get_file_contents", file_path="/src/app/index.js")

    assert out["status"] == "success" and out["project"] == _PROJECT
    assert out["results"]["content"] == text
    assert out["results"]["commit"] == _SHA
    call = fake.calls[-1]
    assert call["endpoint"] == "/projects/group%2Fsub%2Fapp/repository/files/src%2Fapp%2Findex.js"
    assert call["params"] == {"ref": "HEAD"}


@pytest.mark.parametrize("kwargs,expected_ref", [
    ({"branch": "release"}, "release"),
    ({"commit_sha": "b" * 40}, "b" * 40),
    ({"branch": "release", "commit_sha": "b" * 40}, "b" * 40),
])
def test_commit_wins_over_branch(fake, kwargs, expected_ref):
    fake.file("a.txt", "x")
    _run(action="get_file_contents", file_path="a.txt", **kwargs)
    assert fake.calls[-1]["params"] == {"ref": expected_ref}


def test_a_large_file_is_paged_and_the_pages_rebuild_it(fake):
    text = "\n".join(f"line {i:05d} " + "x" * 70 for i in range(1, 3001))
    assert len(text) > PAGE_CONTENT_BUDGET * 3
    fake.file("big.log", text)

    pages, start_line, start_char, commit = [], None, None, None
    for _ in range(100):
        out = _run(action="get_file_contents", file_path="big.log", start_line=start_line, start_char=start_char, commit_sha=commit)
        page = out["results"]["content"]
        m = _HEADER_RE.match(page)
        assert m, page[:120]
        pages.append(page[m.end():])
        if m.group(4) is None:
            break
        # The hint names this tool's own argument and pins the commit that was read.
        assert m.group(6) == _SHA and " commit=" not in page[:m.end()]
        start_line, start_char, commit = int(m.group(4)), int(m.group(5) or 0), m.group(6)
    else:
        pytest.fail("paging did not terminate")

    assert len(pages) > 3
    assert "".join(pages) == text
    assert fake.calls[-1]["params"] == {"ref": _SHA}


def test_a_page_never_exceeds_the_verbatim_budget(fake):
    fake.file("big.log", "\n".join("y" * 90 for _ in range(4000)))
    out = _run(action="get_file_contents", file_path="big.log")
    assert len(json.dumps(out["results"]["content"])) <= PAGE_CONTENT_BUDGET + 200


def test_a_binary_file_is_refused_not_garbled(fake):
    fake.file("logo.png", raw_bytes=b"\x89PNG\r\n\x1a\n\xff\xfe\x00")
    out = _run(action="get_file_contents", file_path="logo.png")
    assert out["status"] == "error" and "not a text file" in out["error"]


def test_a_missing_file_points_at_the_directory_listing(fake):
    out = _run(action="get_file_contents", file_path="nope/missing.py", branch="release")
    assert out["status"] == "error"
    assert "'nope/missing.py' was not found at 'release'" in out["error"]
    assert "get_directory_tree" in out["error"] and "branch or commit may not exist" in out["error"]


def test_a_name_that_ends_with_a_space_is_read_as_named(fake):
    fake.file("conf/settings.py", "plain")
    fake.file("conf/settings.py ", "trailing space")

    out = _run(action="get_file_contents", file_path="/conf/settings.py ")

    assert out["results"]["content"] == "trailing space"
    assert fake.calls[-1]["endpoint"].endswith("/repository/files/conf%2Fsettings.py%20")


def test_file_path_is_required(fake):
    out = _run(action="get_file_contents")
    assert out["status"] == "error" and "file_path is required" in out["error"]
    assert fake.calls == []


def test_other_gitlab_errors_are_passed_on(fake):
    fake.file("a.txt", "x")
    fake.status["/projects/group%2Fsub%2Fapp/repository/files/a.txt"] = 403
    out = _run(action="get_file_contents", file_path="a.txt")
    assert out["status"] == "error" and "(403)" in out["error"]


# ---- find_in_file -----------------------------------------------------------

def test_find_in_file_returns_numbered_lines_and_a_pinned_hint(fake):
    fake.file("pkg/limits.ts", "a\nif (queueDepth > MAX_DEPTH) {\n  raise()\n}\nconst MAX_DEPTH = 180\n")

    out = _run(action="find_in_file", file_path="pkg/limits.ts", query="MAX_DEPTH")

    r = out["results"]
    assert r["total_matches"] == 2 and r["shown"] == 2
    assert r["matches"] == ["L2: if (queueDepth > MAX_DEPTH) {", "L5: const MAX_DEPTH = 180"]
    assert f"commit_sha={_SHA}" in r["hint"]


def test_find_in_file_falls_back_to_a_regex(fake):
    fake.file("a.py", "foo1 = 1\nbar = 2\nfoo22 = 3\n")
    out = _run(action="find_in_file", file_path="a.py", query=r"foo\d+ =")
    assert out["results"]["matches"] == ["L1: foo1 = 1", "L3: foo22 = 3"]


def test_find_in_file_needs_a_query_and_reports_a_bad_pattern(fake):
    fake.file("a.py", "x = 1\n")
    assert "query is required" in _run(action="find_in_file", file_path="a.py")["error"]
    bad = _run(action="find_in_file", file_path="a.py", query="([unclosed")
    assert bad["status"] == "error" and "does not compile" in bad["error"]


# ---- get_directory_tree -----------------------------------------------------

def test_directory_tree_follows_gitlab_pages_and_names_types(fake):
    first = [{"path": f"src/f{i}.ts", "type": "blob"} for i in range(100)]
    second = [{"path": "src/lib", "type": "tree"}, {"path": "src/vendor", "type": "commit"}]
    fake.tree_pages["src"] = [first, second]

    out = _run(action="get_directory_tree", file_path="/src/", branch="main")

    r = out["results"]
    assert r["count"] == 102 and "truncated" not in r
    assert r["entries"][0] == {"path": "src/f0.ts", "type": "file"}
    assert r["entries"][-2:] == [{"path": "src/lib", "type": "dir"}, {"path": "src/vendor", "type": "submodule"}]
    tree_calls = [c["params"] for c in fake.calls]
    assert [c["page"] for c in tree_calls] == [1, 2]
    assert tree_calls[0] == {"ref": "main", "per_page": 100, "recursive": "false", "path": "src", "page": 1}


def test_directory_tree_of_the_root_can_be_recursive(fake):
    fake.tree_pages[""] = [[{"path": "package.json", "type": "blob"}, {"path": "apps/web/package.json", "type": "blob"}]]
    out = _run(action="get_directory_tree", recursive=True)
    assert out["results"]["path"] == "/" and out["results"]["recursive"] is True
    assert fake.calls[-1]["params"] == {"ref": "HEAD", "per_page": 100, "recursive": "true", "page": 1}


def test_directory_tree_stops_at_the_cap_and_says_so(fake):
    full = [{"path": f"f{i}", "type": "blob"} for i in range(100)]
    fake.tree_pages[""] = [full] * 30

    out = _run(action="get_directory_tree", recursive=True)

    r = out["results"]
    assert r["count"] == gl._TREE_MAX_ENTRIES and r["truncated"] is True and "subdirectory" in r["hint"]
    # The pages up to the cap, then one request for the single entry after it.
    assert len(fake.calls) == gl._TREE_MAX_ENTRIES // 100 + 1
    assert fake.calls[-1]["params"] == {
        "ref": "HEAD", "per_page": 1, "recursive": "true", "page": gl._TREE_MAX_ENTRIES + 1,
    }


def test_a_directory_of_exactly_the_cap_is_not_called_cut(fake):
    full = [{"path": f"f{i}", "type": "blob"} for i in range(100)]
    fake.tree_pages[""] = [full] * (gl._TREE_MAX_ENTRIES // 100)

    out = _run(action="get_directory_tree", recursive=True)

    r = out["results"]
    assert r["count"] == gl._TREE_MAX_ENTRIES and "truncated" not in r and "hint" not in r


def test_the_cap_is_called_a_cut_when_gitlab_will_not_say_what_is_left(fake, monkeypatch):
    full = [{"path": f"f{i}", "type": "blob"} for i in range(100)]
    fake.tree_pages[""] = [full] * (gl._TREE_MAX_ENTRIES // 100)

    def flaky(method, endpoint, user_id, params=None, **kwargs):
        if (params or {}).get("per_page") == 1:
            return {"error": "GitLab API error (500)"}
        return fake(method, endpoint, user_id, params=params, **kwargs)

    monkeypatch.setattr(gl, "gitlab_api_request", flaky)
    out = _run(action="get_directory_tree", recursive=True)

    assert out["results"]["count"] == gl._TREE_MAX_ENTRIES and out["results"]["truncated"] is True


def test_a_directory_name_keeps_its_spaces(fake):
    fake.tree_pages["docs /img"] = [[{"path": "docs /img/a.png", "type": "blob"}]]
    out = _run(action="get_directory_tree", file_path="/docs /img/")
    assert out["results"]["path"] == "docs /img" and out["results"]["count"] == 1
    assert fake.calls[-1]["params"]["path"] == "docs /img"


def test_directory_tree_of_a_missing_path_is_an_error(fake):
    out = _run(action="get_directory_tree", file_path="nope")
    assert out["status"] == "error" and "was not found" in out["error"]


# ---- search_code ------------------------------------------------------------

def test_search_code_searches_blobs_and_shapes_the_hits(fake):
    fake.search_hits = [
        {"path": "src/queue.ts", "startline": 41, "ref": "main", "data": "function check(v) {\n\n  if (v > 180) alert()\n", "project_id": 7},
        {"path": "README.md", "startline": 3, "ref": "main", "data": "z" * 2000},
    ]

    out = _run(action="search_code", query="alert")

    r = out["results"]
    assert r["shown"] == 2
    # GitLab gives the line the snippet starts at; every line is numbered so
    # the match (two lines below) cannot be reported as line 41.
    assert r["hits"][0] == {
        "path": "src/queue.ts", "start_line": 41, "ref": "main",
        "snippet": "L41: function check(v) {\nL42: \nL43:   if (v > 180) alert()",
    }
    assert len(r["hits"][1]["snippet"]) == gl._SEARCH_SNIPPET_LIMIT + 3
    assert "get_file_contents" in r["hint"]
    assert fake.calls[-1] == {
        "method": "GET", "endpoint": "/projects/group%2Fsub%2Fapp/search",
        "params": {"scope": "blobs", "search": "alert", "per_page": 20},
    }


def test_a_snippet_without_a_start_line_is_left_as_is(fake):
    fake.search_hits = [{"path": "a.txt", "data": "one\ntwo\n"}]
    out = _run(action="search_code", query="one")
    assert out["results"]["hits"][0]["snippet"] == "one\ntwo\n"


@pytest.mark.parametrize("kwargs,expected_ref", [
    ({"branch": "develop"}, "develop"),
    ({"commit_sha": "b" * 40}, "b" * 40),
    ({"branch": "develop", "commit_sha": "b" * 40}, "b" * 40),
])
def test_search_code_searches_the_branch_or_commit_asked_for(fake, kwargs, expected_ref):
    _run(action="search_code", query="x", **kwargs)
    assert fake.calls[-1]["params"] == {"scope": "blobs", "search": "x", "per_page": 20, "ref": expected_ref}


def test_no_hits_at_a_commit_names_the_commit(fake):
    # GitLab answers a commit or branch it does not know with no hits, not an error.
    out = _run(action="search_code", query="x", commit_sha="c" * 40)
    hint = out["results"]["hint"]
    assert "c" * 40 in hint and "does not know" in hint and "default branch" not in hint


def test_search_code_with_no_hits_says_what_to_try(fake):
    out = _run(action="search_code", query="nothing_here")
    assert out["status"] == "success" and out["results"]["shown"] == 0
    assert "find_in_file" in out["results"]["hint"] and "default branch" in out["results"]["hint"]


def test_search_code_needs_a_query(fake):
    out = _run(action="search_code")
    assert out["status"] == "error" and "query is required" in out["error"]


# ---- dispatch ---------------------------------------------------------------

def test_read_actions_are_in_the_schema():
    for action in gl._CODE_READ_ACTIONS:
        assert gl.GitLabToolArgs(action=action).action == action


def test_an_unknown_action_is_still_rejected(fake):
    out = _run(action="read_everything")
    assert out["status"] == "error" and "Invalid action" in out["error"]


def test_a_read_needs_a_resolved_project(fake, monkeypatch):
    monkeypatch.setattr(gl, "_resolve_repository", lambda user_id, repo=None: (None, "multiple repos connected (a/b, c/d)"))
    out = _run(action="get_file_contents", file_path="a.txt")
    assert out["status"] == "error" and "multiple repos connected" in out["error"]
    assert fake.calls == []


def test_a_read_needs_gitlab_connected(fake, monkeypatch):
    monkeypatch.setattr(gl, "is_gitlab_connected", lambda user_id: False)
    out = _run(action="search_code", query="x")
    assert out["status"] == "error" and "not connected" in out["error"]
