"""github_code: searching and reading the code of connected repositories.

GitHub is replaced by a fake that serves a tarball built in tmp_path, so the
tests cover what the tool does with an archive and what it says when it cannot
get one. The point of the tool is the wording: "nothing found" and "could not
search" must never read the same.
"""

import io
import json
import os
import tarfile
import time

import pytest

from chat.backend.agent.tools import github_code_snapshots as snapshots
from chat.backend.agent.tools import github_code_tool as tool

USER, ORG, SESSION = "user-1", "org-1", "session-1"
SHA = "a" * 40
OTHER_SHA = "b" * 40

CALLER_FILES = {
    "src/checkout.py": "import requests\n\ndef pay(order):\n    return requests.post(PAYMENTS_URL + '/v1/payments', json=order)\n",
    "src/config.py": "PAYMENTS_URL = 'http://payments-service'\n",
    "README.md": "# storefront\n",
    "node_modules/left-pad/index.js": "module.exports = '/v1/payments'\n",
    "assets/logo.png": b"\x89PNG\x00\x00binary /v1/payments",
    "dist/bundle.min.js": "var a='/v1/payments'\n",
}
SERVICE_FILES = {
    "app/routes.py": "@app.post('/v1/payments')\ndef create_payment():\n    amount = body['amount'] / 0  # planted bug\n",
    "app/big.py": "\n".join(f"line_{i} = {i}" for i in range(1, 6001)) + "\n",
}


def _tarball(files, top="acme-repo-aaaaaaa", extra=None) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, content in files.items():
            data = content if isinstance(content, bytes) else content.encode()
            info = tarfile.TarInfo(f"{top}/{name}")
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
        for info in extra or []:
            archive.addfile(info)
    return buffer.getvalue()


class FakeResponse:
    def __init__(self, body=b"", headers=None, status_code=200):
        self.status_code = status_code
        self._body = body if isinstance(body, bytes) else body.encode()
        self.headers = headers or {}
        self.text = self._body.decode("utf-8", "replace")
        self.closed = False

    def iter_content(self, chunk_size=65536):
        for start in range(0, len(self._body), chunk_size):
            yield self._body[start:start + chunk_size]

    def json(self):
        return json.loads(self._body)

    def close(self):
        self.closed = True


class FakeGitHub:
    """Stands in for tool._get. Records calls; serves repos from dicts of files."""

    def __init__(self):
        self.repos = {"acme/storefront": dict(CALLER_FILES), "acme/payments": dict(SERVICE_FILES)}
        self.head = {"acme/storefront": SHA, "acme/payments": SHA}
        self.calls = []
        self.fail = {}        # (repo, kind) -> exception
        self.tarballs = {}    # repo -> bytes, overrides the built one

    def __call__(self, user_id, repo, path, **kwargs):
        kind = path.split("/")[1]
        self.calls.append((repo, kind, path))
        if (repo, kind) in self.fail:
            raise self.fail[(repo, kind)]
        if repo not in self.repos:
            raise tool._NotFound("GitHub returned 404")
        if kind == "commits":
            ref = path[len("/commits/"):]
            if len(ref) == 40 and ref not in (SHA, OTHER_SHA):
                raise tool._NotFound("GitHub returned 404")  # an id GitHub does not know
            return FakeResponse(ref if len(ref) == 40 else self.head[repo])
        if kind == "tarball":
            return FakeResponse(self.tarballs.get(repo) or _tarball(self.repos[repo]))
        if kind == "contents":
            name = path[len("/contents/"):]
            if name not in self.repos[repo]:
                raise tool._NotFound("GitHub returned 404")
            return FakeResponse(self.repos[repo][name], {"Content-Type": "application/vnd.github.raw+json"})
        raise AssertionError(path)

    def count(self, kind):
        return sum(1 for _, k, _ in self.calls if k == kind)


@pytest.fixture
def github(monkeypatch, tmp_path):
    fake = FakeGitHub()
    monkeypatch.setattr(snapshots, "snapshot_root", lambda: tmp_path / "snapshots")
    monkeypatch.setattr(tool, "_get", fake)
    monkeypatch.setattr(tool, "_org_segment", lambda user_id: ORG)
    monkeypatch.setattr(tool, "_connected_repos", lambda user_id: {
        name.lower(): (name, "main") for name in ("acme/storefront", "acme/payments")})
    return fake


def run(**kwargs):
    kwargs.setdefault("user_id", USER)
    kwargs.setdefault("session_id", SESSION)
    return json.loads(tool.github_code(**kwargs))


def by_repo(result):
    return {entry["repo"]: entry for entry in result["repos"]}


# --- search -------------------------------------------------------------------

def test_finds_match_when_hosted_search_returns_zero(github):
    """The customer's case: the text is in the repository; searching the code finds it."""
    result = run(action="search", query="import", repo="acme/storefront")

    entry = result["repos"][0]
    assert result["status"] == "success"
    assert entry["total_matches"] == 1
    assert entry["matches"] == [{"path": "src/checkout.py", "line": 1, "text": "import requests"}]
    assert entry["commit"] == SHA


def test_search_covers_every_connected_repo_and_finds_the_callee(github):
    result = run(action="search", query="/v1/payments")

    repos = by_repo(result)
    assert result["status"] == "success"
    assert [m["path"] for m in repos["acme/storefront"]["matches"]] == ["src/checkout.py"]
    assert [m["path"] for m in repos["acme/payments"]["matches"]] == ["app/routes.py"]
    assert "warning" not in result


def test_zero_hits_reports_files_searched(github):
    result = run(action="search", query="no_such_symbol_anywhere", repo="acme/storefront")

    entry = result["repos"][0]
    assert entry["status"] == "searched"
    # checkout.py, config.py, README.md: vendored, built and binary files are not code to search.
    assert entry["note"].startswith(f"no matches in 3 files of acme/storefront@{SHA[:10]} (default branch main).")


def test_every_answer_carries_a_link_to_the_exact_code(github):
    search = run(action="search", query="/v1/payments", repo="acme/payments")["repos"][0]
    read = run(action="read_file", repo="acme/payments", path="app/routes.py")
    found = run(action="find_in_file", repo="acme/payments", path="app/routes.py", query="planted")

    assert search["link"] == f"https://github.com/acme/payments/blob/{SHA}/<path>#L<line>"
    assert read["link"] == f"https://github.com/acme/payments/blob/{SHA}/app/routes.py#L<line>"
    assert found["link"] == read["link"]


def test_a_search_at_the_running_commit_does_not_call_it_the_default_branch(github):
    entry = run(action="search", query="planted bug", repo="acme/payments", commit=OTHER_SHA)["repos"][0]

    assert entry["commit"] == OTHER_SHA
    assert "default branch" not in entry["note"]
    assert f"/blob/{OTHER_SHA}/" in entry["link"]


def test_download_failure_says_unavailable_not_absent(github):
    github.fail[("acme/payments", "tarball")] = tool._Unavailable("GitHub could not be reached (ConnectionError)")

    result = run(action="search", query="/v1/payments")

    repos = by_repo(result)
    assert result["status"] == "partial"
    assert repos["acme/payments"]["status"] == "unavailable"
    assert repos["acme/payments"]["note"].startswith("search unavailable: ")
    assert "no matches" not in repos["acme/payments"]["note"]
    assert "matches" not in repos["acme/payments"]
    assert "Do not conclude the code is absent" in result["warning"]
    # The other repository's answer is still given.
    assert repos["acme/storefront"]["status"] == "searched"


def test_rate_limit_says_unavailable(github):
    github.fail[("acme/storefront", "commits")] = tool._Unavailable("GitHub's rate limit is used up; try again later")

    entry = run(action="search", query="x", repo="acme/storefront")["repos"][0]

    assert entry["note"] == "search unavailable: GitHub's rate limit is used up; try again later"


@pytest.fixture
def hosted(monkeypatch):
    """GitHub's hosted code search, which answers for a repository too large to fetch."""
    asked = {"queries": [], "answer": {"items": [{
        "path": "src/checkout.py",
        "text_matches": [{"fragment": "import requests\n\ndef pay(order):"}],
    }]}}

    def get(url, headers=None, params=None, timeout=None):
        assert url == "https://api.github.com/search/code"
        asked["queries"].append(params["q"])
        if isinstance(asked["answer"], int):
            return FakeResponse("{}", status_code=asked["answer"])
        return FakeResponse(json.dumps(asked["answer"]))

    monkeypatch.setattr(tool, "_headers", lambda user_id, repo, accept: {"Accept": accept})
    monkeypatch.setattr(tool.requests, "get", get)
    monkeypatch.setattr(snapshots, "MAX_TARBALL_BYTES", 64)
    return asked


def test_a_repository_too_large_to_fetch_is_answered_by_hosted_search_and_says_so(github, hosted):
    result = run(action="search", any_of=["import", "pay("], repo="acme/storefront")

    entry = result["repos"][0]
    assert entry["status"] == "hosted"
    assert entry["note"].startswith("hosted search: the repository is larger than")
    assert "may still exist" in entry["note"]
    assert entry["matches"] == [{"path": "src/checkout.py", "text": "import requests … def pay(order):"}]
    assert hosted["queries"] == ['"import" repo:acme/storefront', '"pay(" repo:acme/storefront']
    # Not a full search: the answer must not read as "everything was looked at".
    assert result["status"] == "partial"
    assert result["warning"]
    # Nothing half-downloaded is left behind.
    assert not [p for p in snapshots.snapshot_root().rglob("*") if p.is_file() and p.suffix != ".pin"]


def test_a_large_repository_whose_hosted_search_fails_is_unavailable_not_empty(github, hosted):
    hosted["answer"] = 403

    entry = run(action="search", query="import", repo="acme/storefront")["repos"][0]

    assert entry["status"] == "unavailable"
    assert "larger than" in entry["note"]
    assert "hosted search answered 403" in entry["note"]


def test_deadline_says_incomplete(github, monkeypatch):
    real_scan = snapshots.scan

    def slow_scan(path, needles, **kwargs):
        kwargs["deadline"] = time.monotonic() - 1
        return real_scan(path, needles, **kwargs)

    monkeypatch.setattr(snapshots, "scan", slow_scan)

    entry = run(action="search", query="import", repo="acme/storefront")["repos"][0]

    assert entry["status"] == "incomplete"
    assert entry["note"].startswith("search incomplete: scanned 0 files")


def test_any_of_matches_either_literal(github):
    result = run(action="search", any_of=["PAYMENTS_URL =", "create_payment"])

    repos = by_repo(result)
    assert [m["path"] for m in repos["acme/storefront"]["matches"]] == ["src/config.py"]
    assert [m["path"] for m in repos["acme/payments"]["matches"]] == ["app/routes.py"]


def test_query_is_literal_not_a_pattern(github):
    github.repos["acme/storefront"]["src/re.py"] = "value = arr[0].get('a.b')\n"

    assert run(action="search", query="arr[0].get('a.b')", repo="acme/storefront")["repos"][0]["total_matches"] == 1
    assert run(action="search", query=".*", repo="acme/storefront")["repos"][0]["total_matches"] == 0


def test_search_is_case_insensitive_unless_asked(github):
    assert run(action="search", query="payments_url", repo="acme/storefront")["repos"][0]["total_matches"] == 2
    assert run(action="search", query="payments_url", repo="acme/storefront",
               case_sensitive=True)["repos"][0]["total_matches"] == 0


def test_path_glob_narrows_the_search(github):
    entry = run(action="search", query="payments", repo="acme/storefront", path_glob="*.md")["repos"][0]
    assert entry["note"].startswith("no matches in 1 file of ")


def test_match_cap_still_counts_every_match(github):
    entry = run(action="search", query="line_", repo="acme/payments")["repos"][0]

    assert entry["total_matches"] == 6000
    assert len(entry["matches"]) == tool.MATCHES_PER_REPO
    assert "showing the first" in entry["note"]


def test_search_needs_something_to_look_for(github):
    assert run(action="search", query="  ")["status"] == "error"
    assert github.calls == []


def test_second_search_reuses_the_snapshot_and_the_commit(github):
    run(action="search", query="import", repo="acme/storefront")
    github.head["acme/storefront"] = OTHER_SHA  # someone pushed mid-investigation
    entry = run(action="search", query="import", repo="acme/storefront")["repos"][0]

    assert entry["commit"] == SHA
    assert github.count("tarball") == 1
    assert github.count("commits") == 1


def test_another_session_does_not_read_this_sessions_snapshot(github):
    run(action="search", query="import", repo="acme/storefront")
    run(action="search", query="import", repo="acme/storefront", session_id="session-2")

    assert github.count("tarball") == 2


def test_symlinks_and_escaping_paths_in_an_archive_are_never_followed(github, tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_text("TOP_SECRET_VALUE")
    link = tarfile.TarInfo("acme-repo-aaaaaaa/link.txt")
    link.type = tarfile.SYMTYPE
    link.linkname = str(secret)
    escape = tarfile.TarInfo("acme-repo-aaaaaaa/../../escape.txt")
    escape.type = tarfile.SYMTYPE
    escape.linkname = "/etc/passwd"
    github.tarballs["acme/storefront"] = _tarball(CALLER_FILES, extra=[link, escape])

    entry = run(action="search", any_of=["TOP_SECRET_VALUE", "root:"], repo="acme/storefront")["repos"][0]

    assert entry["total_matches"] == 0
    # Only the archive itself is on disk: nothing was unpacked.
    files = [p for p in snapshots.snapshot_root().rglob("*") if p.is_file() and p.suffix != ".pin"]
    assert [p.suffixes[-2:] for p in files] == [[".tar", ".gz"]]


def test_corrupt_archive_says_unavailable(github):
    github.tarballs["acme/storefront"] = b"this is not a gzip file"

    entry = run(action="search", query="import", repo="acme/storefront")["repos"][0]

    assert entry["status"] == "unavailable"
    assert entry["note"].startswith("search unavailable: ")


def test_more_repos_than_one_call_searches_are_named_not_dropped(github, monkeypatch):
    monkeypatch.setattr(tool, "MAX_REPOS_PER_SEARCH", 1)

    result = run(action="search", query="/v1/payments")

    skipped = [r for r in result["repos"] if r["status"] == "unavailable"]
    assert result["status"] == "partial"
    assert len(result["repos"]) == 2
    assert len(skipped) == 1
    assert "pass repo=" in skipped[0]["note"]


# --- access ---------------------------------------------------------------------

def test_repo_without_access_is_refused(github):
    result = run(action="search", query="x", repo="someone-else/private")

    assert result["status"] == "error"
    assert "not a connected repository" in result["error"]
    # Not looked for on GitHub at all.
    assert github.calls == []


def test_repo_disconnected_between_calls_is_no_longer_read(github, monkeypatch):
    run(action="search", query="import", repo="acme/storefront")
    monkeypatch.setattr(tool, "_connected_repos", lambda user_id: {"acme/payments": ("acme/payments", "main")})

    assert run(action="search", query="import", repo="acme/storefront")["status"] == "error"


@pytest.mark.parametrize("model_input", [
    {"repo": "../../etc"}, {"repo": "acme/storefront/../.."}, {"repo": "acme/..", "path": "x"},
])
def test_snapshot_path_ignores_model_input(github, model_input):
    """Nothing the model sends becomes part of a path on disk."""
    result = run(action="search", query="x", **model_input)

    assert result["status"] == "error"
    assert not snapshots.snapshot_root().exists()


def test_snapshot_lives_under_the_servers_own_ids(github):
    run(action="search", query="import", repo="acme/storefront")

    expected = snapshots.snapshot_root() / "org_org-1" / "session_session-1" / f"acme__storefront@{SHA}.tar.gz"
    assert expected.is_file()
    assert oct(expected.parent.stat().st_mode & 0o777) == "0o700"


def test_unusual_ids_are_hashed_not_used_as_paths(monkeypatch, tmp_path):
    monkeypatch.setattr(snapshots, "snapshot_root", lambda: tmp_path / "snapshots")

    directory = snapshots.session_dir("../../org", "a/b")

    assert directory.parent.parent == tmp_path / "snapshots"
    assert ".." not in directory.parts
    assert "/" not in directory.name


def test_commit_must_look_like_a_ref(github):
    result = run(action="read_file", repo="acme/storefront", path="src/config.py", commit="main..evil")
    assert result["status"] == "unavailable"
    assert "not a valid commit" in result["note"]


# --- reading ----------------------------------------------------------------------

def test_read_file_returns_the_file_verbatim(github):
    result = run(action="read_file", repo="acme/storefront", path="src/config.py")

    assert result["status"] == "success"
    assert result["content"] == CALLER_FILES["src/config.py"]
    assert result["commit"] == SHA
    assert github.count("tarball") == 0  # reading one file does not fetch the repository


def test_large_file_is_paged_not_summarised(github):
    from chat.backend.agent.utils.tool_output_cap import PASS_THROUGH_CHARS

    raw = tool.github_code(action="read_file", repo="acme/payments", path="app/big.py",
                           user_id=USER, session_id=SESSION)
    first = json.loads(raw)

    assert len(raw) < PASS_THROUGH_CHARS  # under the size at which tool output is summarised
    header, _, body = first["content"].partition("\n")
    assert header.startswith("[lines 1-")
    assert f"commit={SHA}" in header
    assert body.startswith("line_1 = 1\n")
    next_line = int(header.split("start_line=")[1].split()[0])
    second = run(action="read_file", repo="acme/payments", path="app/big.py", start_line=next_line, commit=SHA)
    assert second["content"].partition("\n")[2].startswith(f"line_{next_line} = {next_line}\n")


def test_missing_file_is_not_found_and_says_where_it_looked(github):
    result = run(action="read_file", repo="acme/storefront", path="src/nope.py")

    assert result["status"] == "not_found"
    assert result["note"] == f"no file at 'src/nope.py' in acme/storefront@{SHA[:10]}"


def test_read_failure_is_unavailable_not_missing(github):
    github.fail[("acme/storefront", "contents")] = tool._Unavailable("GitHub answered 502")

    result = run(action="read_file", repo="acme/storefront", path="src/config.py")

    assert result["status"] == "unavailable"
    assert result["note"] == "read_file unavailable: GitHub answered 502"


@pytest.mark.parametrize("path", ["../secrets", "src/../../x", "/", "a//b"])
def test_read_refuses_a_path_that_is_not_inside_the_repo(github, path):
    result = run(action="read_file", repo="acme/storefront", path=path)

    assert result["status"] == "unavailable"
    assert github.count("contents") == 0


def test_binary_file_is_not_returned(github):
    result = run(action="read_file", repo="acme/storefront", path="assets/logo.png")
    assert result["status"] == "unavailable"
    assert "binary" in result["note"]


def test_find_in_file(github):
    result = run(action="find_in_file", repo="acme/payments", path="app/routes.py", query="amount")

    assert result["total_matches"] == 1
    assert result["matches"][0].startswith("L3: ")


def test_find_in_file_with_no_match_says_how_much_it_read(github):
    result = run(action="find_in_file", repo="acme/payments", path="app/routes.py", query="zzz_not_here")
    assert result["note"].startswith("no matching lines in app/routes.py of acme/payments@")


def test_repo_is_required_when_several_are_connected(github):
    assert "repo is required" in run(action="read_file", path="README.md")["error"]


def test_no_user_no_answer(github):
    assert json.loads(tool.github_code(action="search", query="x"))["status"] == "error"


# --- cleanup ------------------------------------------------------------------------

def test_session_cleanup_removes_snapshots(github):
    run(action="search", query="import")
    run(action="search", query="import", session_id="session-2")

    snapshots.remove_session(ORG, SESSION)

    assert not snapshots.session_dir(ORG, SESSION).exists()
    assert snapshots.session_dir(ORG, "session-2").exists()


def test_cleanup_by_session_alone_finds_it_under_any_org(github):
    run(action="search", query="import")

    snapshots.remove_session_everywhere(SESSION)

    assert not snapshots.session_dir(ORG, SESSION).exists()


def test_cleanup_runs_when_the_investigation_raises():
    """The background task removes snapshots in its finally block, whatever happened in the body."""
    import ast
    import pathlib

    source = pathlib.Path(__file__).resolve().parents[2] / "chat" / "background" / "task.py"
    tree = ast.parse(source.read_text())
    function = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "run_background_chat")
    in_finally = [
        ast.unparse(statement)
        for node in ast.walk(function) if isinstance(node, ast.Try)
        for statement in node.finalbody
    ]
    assert any("remove_session_everywhere(session_id)" in text for text in in_finally)


def test_a_call_outside_a_session_leaves_nothing_behind(github):
    result = json.loads(tool.github_code(action="search", query="import", repo="acme/storefront", user_id=USER))

    assert result["repos"][0]["total_matches"] == 1
    assert not [p for p in snapshots.snapshot_root().rglob("*") if p.is_file()]


def test_sweeper_removes_old_snapshots(github):
    run(action="search", query="import")
    run(action="search", query="import", session_id="session-2")
    old = time.time() - snapshots.STALE_AFTER_SECONDS - 60
    os.utime(snapshots.session_dir(ORG, SESSION), (old, old))

    assert snapshots.sweep() == 1
    assert not snapshots.session_dir(ORG, SESSION).exists()
    assert snapshots.session_dir(ORG, "session-2").exists()


def test_a_fetch_sweeps_what_a_crashed_investigation_left(github):
    run(action="search", query="import")
    old = time.time() - snapshots.STALE_AFTER_SECONDS - 60
    os.utime(snapshots.session_dir(ORG, SESSION), (old, old))

    run(action="search", query="import", session_id="session-2")

    assert not snapshots.session_dir(ORG, SESSION).exists()


def test_full_store_says_unavailable(github, monkeypatch):
    monkeypatch.setattr(snapshots, "MAX_STORE_BYTES", 0)

    entry = run(action="search", query="import", repo="acme/storefront")["repos"][0]

    assert entry["status"] == "unavailable"
    assert "full" in entry["note"]


# --- the instruction to follow a call ------------------------------------------------

def test_files_not_searched_are_counted_in_the_answer(github):
    """A match inside a skipped file is a false "no matches" unless the answer says files were skipped."""
    entry = run(action="search", query="no_such_symbol_anywhere", repo="acme/storefront")["repos"][0]

    assert entry["files_not_searched"] == 3  # node_modules, the image, the minified bundle
    assert "3 files not searched" in entry["note"]
    assert "would not be found" in entry["note"]


def test_ordinary_directory_names_are_searched(github):
    for name in ("build/handler.py", "cmd/target/main.go", "dist/app.py", "out/x.py", "db/schema.snap", "Cargo.lock"):
        github.repos["acme/payments"][name] = "NEEDLE_XYZ = 1\n"

    entry = run(action="search", query="NEEDLE_XYZ", repo="acme/payments")["repos"][0]

    assert entry["total_matches"] == 6


def test_utf16_source_is_searched(github):
    github.repos["acme/payments"]["src/Legacy.cs"] = "class NEEDLE_XYZ {}\n".encode("utf-16")

    entry = run(action="search", query="needle_xyz", repo="acme/payments")["repos"][0]

    assert [m["path"] for m in entry["matches"]] == ["src/Legacy.cs"]


def test_multi_line_query_is_refused_not_answered_with_no_matches(github):
    result = run(action="search", query="import requests\n\ndef pay", repo="acme/storefront")

    assert result["status"] == "error"
    assert "one line at a time" in result["error"]
    assert github.calls == []


def test_overlong_or_too_many_needles_are_refused_not_trimmed(github):
    assert run(action="search", query="x" * (tool.MAX_NEEDLE_CHARS + 1))["status"] == "error"
    assert run(action="search", any_of=[f"n{i}" for i in range(tool.MAX_NEEDLES + 1)])["status"] == "error"


def test_sub_agents_share_the_investigations_snapshot_and_it_is_cleaned_up(github):
    run(action="search", query="import", repo="acme/storefront", session_id="session-1::agent-7")
    run(action="search", query="import", repo="acme/storefront", session_id="session-1::agent-8")
    run(action="search", query="import", repo="acme/storefront")

    assert github.count("tarball") == 1
    snapshots.remove_session_everywhere(SESSION)
    assert not [p for p in snapshots.snapshot_root().rglob("*") if p.is_file()]


def test_an_explicit_commit_does_not_move_the_pin(github):
    run(action="search", query="import", repo="acme/storefront")          # pins SHA ("aaaa...")
    github.head["acme/storefront"] = OTHER_SHA
    explicit = run(action="search", query="import", repo="acme/storefront", commit=OTHER_SHA)["repos"][0]
    after = run(action="read_file", repo="acme/storefront", path="README.md")

    assert explicit["commit"] == OTHER_SHA
    assert after["commit"] == SHA


def test_reading_a_file_pins_the_commit_too(github):
    run(action="read_file", repo="acme/storefront", path="README.md")
    github.head["acme/storefront"] = OTHER_SHA

    assert run(action="search", query="import", repo="acme/storefront")["repos"][0]["commit"] == SHA


def test_a_commit_github_does_not_know_is_unavailable_not_file_not_found(github):
    result = run(action="read_file", repo="acme/storefront", path="src/config.py", commit="d" * 40)

    assert result["status"] == "unavailable"
    assert "no commit, branch or tag" in result["note"]


def test_find_in_file_is_literal_and_case_insensitive_like_search(github):
    github.repos["acme/payments"]["a.py"] = "Timeout = 3\nabc = 1\nfoo(bar)\n"

    assert run(action="find_in_file", repo="acme/payments", path="a.py", query="timeout")["total_matches"] == 1
    assert run(action="find_in_file", repo="acme/payments", path="a.py", query="timeout",
               case_sensitive=True)["total_matches"] == 0
    assert run(action="find_in_file", repo="acme/payments", path="a.py", query="a.c")["total_matches"] == 0
    assert run(action="find_in_file", repo="acme/payments", path="a.py", query="foo(")["matches"] == ["L3: foo(bar)"]


def test_answer_with_non_ascii_matches_stays_under_the_summariser_threshold(github):
    from chat.backend.agent.utils.tool_output_cap import PASS_THROUGH_CHARS

    line = "NEEDLE " + "\u6f22" * 190 + "\n"
    for name in ("acme/storefront", "acme/payments"):
        github.repos[name]["src/cjk.py"] = line * 60
    raw = tool.github_code(action="search", query="NEEDLE", user_id=USER, session_id=SESSION)
    result = json.loads(raw)

    assert len(raw) < PASS_THROUGH_CHARS
    for entry in result["repos"]:
        assert entry["total_matches"] == 60                    # the count is never cut
        assert "left out" in entry["note"] or len(entry["matches"]) == tool.MATCHES_PER_REPO


def test_the_warning_comes_before_the_matches(github):
    github.fail[("acme/payments", "tarball")] = tool._Unavailable("GitHub answered 502")

    raw = tool.github_code(action="search", query="/v1/payments", user_id=USER, session_id=SESSION)

    assert raw.index('"warning"') < raw.index('"repos"')
    assert raw.index('"note"') < raw.index('"matches"')


def test_one_session_cannot_fill_the_store_with_commits(github, monkeypatch):
    monkeypatch.setattr(snapshots, "MAX_SNAPSHOTS_PER_SESSION", 1)
    run(action="search", query="import", repo="acme/storefront")

    entry = run(action="search", query="import", repo="acme/storefront", commit=OTHER_SHA)["repos"][0]

    assert entry["status"] == "unavailable"
    assert "already holds" in entry["note"]


def test_a_full_store_evicts_idle_sessions_before_refusing(github, monkeypatch):
    run(action="search", query="import", repo="acme/storefront", session_id="idle")
    old = time.time() - snapshots.EVICTABLE_AFTER_SECONDS - 60
    os.utime(snapshots.session_dir(ORG, "idle"), (old, old))
    size = snapshots._tree_size(snapshots.snapshot_root())
    monkeypatch.setattr(snapshots, "MAX_TARBALL_BYTES", 10_000)
    monkeypatch.setattr(snapshots, "MAX_STORE_BYTES", 10_000 + size - 1)

    entry = run(action="search", query="import", repo="acme/storefront")["repos"][0]

    assert entry["status"] == "searched"
    assert not snapshots.session_dir(ORG, "idle").exists()


def test_failed_org_lookup_is_unavailable_not_nothing_connected(github, monkeypatch):
    def broken(user_id):
        raise RuntimeError("no organization for this user")

    monkeypatch.setattr(tool, "_connected_repos", broken)

    result = run(action="search", query="x")

    assert result["status"] == "unavailable"
    assert "No GitHub repository" not in json.dumps(result)

