"""Agent tool: github_code. Search and read the code of connected GitHub repositories.

Why this exists beside GitHub's own search: the hosted code search answers
from an index that covers only default branches, leaves out large files and
forks, and can return nothing for a repository it has not indexed yet. An
investigation that reads "0 results" as "the code is not there" reaches the
wrong conclusion. This tool searches the code itself (see
``github_code_snapshots``), across every connected repository at once, each
with the credential that can read it.

Every answer says how much was searched. Three outcomes are kept apart:

- searched, nothing found: "no matches in N files of owner/repo@sha";
- could not search: "search unavailable: <reason>";
- searched part of it: "search incomplete: ...".

Only the first one is evidence that the code is absent.
"""

from __future__ import annotations

import json
import logging
import re
import time
import uuid
from typing import Any, Dict, List, Literal, Optional, Tuple
from urllib.parse import quote

import requests
from pydantic import BaseModel, Field

from connectors.github_connector.hosts import github_api_url, github_web_url
from utils.auth.github_auth_router import NoGitHubAuthError, get_auth_for_user_repo, make_auth_header

from . import github_code_snapshots as snapshots
from .github_code_snapshots import SnapshotTooLarge, SnapshotUnavailable

logger = logging.getLogger(__name__)

TOOL_NAME = "github_code"
HOSTED_RESULTS_PER_STRING = 20

MAX_REPOS_PER_SEARCH = 10
MAX_NEEDLES = 8
MAX_NEEDLE_CHARS = 200
MATCHES_PER_REPO = 40
MAX_TOTAL_MATCHES = 100
# One call, downloads included. Repositories it does not reach are reported.
CALL_BUDGET_SECONDS = 90
MAX_READ_BYTES = 5 * 1024 * 1024
MAX_TREE_ENTRIES = 400
# The serialized answer stays under the size at which tool output is handed to
# a summarizer, which could drop the notes that say what was not searched.
MAX_OUTPUT_CHARS = 30_000

_REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,199}$")
_ABSENCE_WARNING = (
    "Some repositories were not fully searched. Do not conclude the code is absent from them."
)


DESCRIPTION = (
    "Search and read the code of the connected GitHub repositories. Read-only. "
    "action='search' looks for literal text in the code itself, in every connected repository "
    "at once (or one, with repo=), and says how many files it searched. Use it instead of "
    "GitHub's hosted code search, which can return nothing for code that exists. "
    "action='read_file' returns a file verbatim, a page at a time. "
    "action='find_in_file' returns the matching lines of one file. "
    "Reading results: 'no matches in N files' means the text is not in the files that were searched, at that commit. "
    "Dependency directories (node_modules, vendor, ...), binary files and files over 1 MB are not searched; "
    "the result says how many files that left out. "
    "'search unavailable' and 'search incomplete' mean the repository was not (fully) searched: "
    "never report the code as absent on those, say what could not be searched. "
    "'hosted search' means the repository was too large to fetch and GitHub's own index answered: "
    "its matches are real, but no match there is not evidence of absence. "
    "Every result has a 'link' pattern: cite code in the report as a link built from it, so a "
    "reader can open the exact line. "
    "The default branch is read unless you pass commit=: when the alert, a deployment or an image "
    "tag names the commit that is running, pass it, so you read the code that is in production."
    " When the failing code calls another service (an HTTP route, a host name, a queue or topic, "
    "an RPC method), the cause is often on the other side of that call: search every connected "
    "repository for the route, host or name to find the repository that implements it, and read "
    "that code before you conclude."
)


class GitHubCodeArgs(BaseModel):
    action: Literal["search", "read_file", "find_in_file"] = Field(
        description=(
            "'search': find text in the code of connected repositories. "
            "'read_file': read a file, a page at a time, never summarised. "
            "'find_in_file': find the lines of one file that match."
        )
    )
    repo: Optional[str] = Field(
        default=None,
        description="'owner/repo'. Required except for 'search', which covers every connected repository when it is omitted.",
    )
    query: Optional[str] = Field(
        default=None,
        description="Text to find on one line, matched literally (not a regular expression) and case-insensitively unless case_sensitive is set.",
    )
    any_of: Optional[List[str]] = Field(
        default=None,
        description="For 'search': several literal strings; a line matching any of them is returned. Use it instead of a regular expression, e.g. ['/v1/payments', 'payments-service'].",
    )
    path: Optional[str] = Field(
        default=None,
        description="For 'read_file' and 'find_in_file': the file's path in the repository.",
    )
    path_glob: Optional[str] = Field(
        default=None,
        description="For 'search': only paths matching this glob, e.g. 'src/*.py' or '*.tf' ('*' also crosses directories).",
    )
    commit: Optional[str] = Field(
        default=None,
        description=(
            "Commit SHA, branch or tag. Pass the commit that is running when the alert, a deployment or an "
            "image tag names it. Default: the commit this investigation is already reading, else the default branch."
        ),
    )
    case_sensitive: bool = Field(default=False, description="For 'search' and 'find_in_file': match case exactly.")
    start_line: Optional[int] = Field(default=None, description="For 'read_file': first line of the page (from a previous page's header).")
    start_char: Optional[int] = Field(default=None, description="For 'read_file': offset inside a very long line (from a previous page's header).")


class _Unavailable(Exception):
    """A GitHub call could not answer. The message is written for the model."""


class _NotFound(_Unavailable):
    """GitHub answered 404. That also covers "this credential cannot see it"."""


class _NoSuchFile(Exception):
    """The commit was read and the path is not in it."""


def _connected_repos(user_id: str) -> Dict[str, Tuple[str, Optional[str]]]:
    """The org's connected GitHub repositories: lower-cased name -> (name, default branch).

    Read on every call. A repository disconnected a minute ago is no longer
    searched, and a name the model made up is not looked for on GitHub at all.
    """
    from utils.auth.stateless_auth import set_rls_context
    from utils.db.connection_pool import db_pool

    with db_pool.get_admin_connection() as conn, conn.cursor() as cursor:
        if not set_rls_context(cursor, conn, user_id, log_prefix="[GithubCode:repos]"):
            # Without it the query returns no rows, which would read as "nothing connected".
            raise RuntimeError("no organization for this user")
        cursor.execute(
            "SELECT repo_full_name, MAX(default_branch) FROM connected_repos "
            "WHERE provider = 'github' GROUP BY repo_full_name ORDER BY repo_full_name"
        )
        rows = cursor.fetchall()
    return {name.lower(): (name, branch) for name, branch in rows if snapshots.valid_repo(name)}


def _org_segment(user_id: str) -> str:
    from utils.db.org_scope import resolve_org

    return resolve_org(user_id) or f"user-{user_id}"


def _headers(user_id: str, repo: str, accept: str) -> Dict[str, str]:
    try:
        auth = get_auth_for_user_repo(user_id, repo)
    except NoGitHubAuthError as exc:
        raise _Unavailable(f"Aurora has no GitHub credential that can read {repo}") from exc
    except Exception as exc:
        logger.exception("[GithubCode] Auth resolution failed")
        raise _Unavailable(f"GitHub sign-in failed ({type(exc).__name__})") from exc
    return {**make_auth_header(auth), "Accept": accept, "X-GitHub-Api-Version": "2022-11-28"}


def _get(user_id: str, repo: str, path: str, *, accept: str = "application/vnd.github+json",
         params: Optional[Dict[str, Any]] = None, stream: bool = False, timeout: float = 30) -> requests.Response:
    """One GitHub REST read for ``repo``. Raises _Unavailable with the reason on anything but 200."""
    url = f"{github_api_url()}/repos/{repo}{path}"
    try:
        response = requests.get(url, headers=_headers(user_id, repo, accept), params=params or {},
                                stream=stream, timeout=(10, timeout))
    except requests.RequestException as exc:
        raise _Unavailable(f"GitHub could not be reached ({type(exc).__name__})") from exc
    if response.status_code == 200:
        return response
    remaining = response.headers.get("X-RateLimit-Remaining")
    status = response.status_code
    response.close()
    if status == 404:
        raise _NotFound("GitHub returned 404")
    if status == 429 or (status == 403 and remaining == "0"):
        raise _Unavailable("GitHub's rate limit is used up; try again later")
    if status in (401, 403):
        raise _Unavailable(f"GitHub refused the request ({status}): a rate limit, or the connection cannot read this repository")
    raise _Unavailable(f"GitHub answered {status}")


def _resolve_commit(user_id: str, org: str, session: str, repo: str, default_branch: Optional[str],
                    commit: Optional[str]) -> str:
    """The full SHA to read, known to exist in the repository.

    With no ``commit``: the one this session pinned, else the default branch's
    head, which becomes the pin. With one: that commit, checked with GitHub
    unless this session already fetched it. An id GitHub does not know would
    otherwise make every later 404 look like a missing file.
    """
    if not commit:
        pinned = snapshots.pinned_sha(org, session, repo)
        if pinned:
            return pinned
    ref = commit or default_branch or "HEAD"
    if not _REF.fullmatch(ref) or ".." in ref:
        raise _Unavailable(f"'{ref[:80]}' is not a valid commit, branch or tag name")
    if snapshots.valid_sha(ref.lower()) and snapshots.holds(org, session, repo, ref.lower()):
        return ref.lower()
    try:
        response = _get(user_id, repo, f"/commits/{quote(ref, safe='')}", accept="application/vnd.github.sha")
    except _NotFound as exc:
        raise _Unavailable(f"no commit, branch or tag '{ref[:80]}' in {repo}, or the repository cannot be read") from exc
    sha = response.text.strip().lower()
    response.close()
    if not snapshots.valid_sha(sha):
        raise _Unavailable("GitHub did not return a commit id")
    return sha if commit else snapshots.pin(org, session, repo, sha)


def _fetch_snapshot(user_id: str, org: str, session: str, repo: str, sha: str, deadline: float):
    def download(write) -> None:
        remaining = deadline - time.monotonic()
        if remaining <= 1:
            raise SnapshotUnavailable("the time limit was reached before the download started")
        limit = time.monotonic() + min(remaining, snapshots.DOWNLOAD_DEADLINE_SECONDS)
        # GitHub redirects to a signed download URL on another host; requests
        # does not send the Authorization header there.
        response = _get(user_id, repo, f"/tarball/{sha}", stream=True, timeout=30)
        try:
            for chunk in response.iter_content(chunk_size=64 * 1024):
                if time.monotonic() > limit:
                    raise SnapshotUnavailable("the download did not finish in time")
                if chunk:
                    write(chunk)
        except requests.RequestException as exc:
            raise SnapshotUnavailable(f"the download was interrupted ({type(exc).__name__})") from exc
        finally:
            response.close()

    return snapshots.ensure(org, session, repo, sha, download)


def _n(count: int, noun: str) -> str:
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"


def _needles(query: Optional[str], any_of: Optional[List[str]]) -> Tuple[List[str], Optional[str]]:
    """The strings to look for, or the reason the request cannot be searched as asked.

    Nothing is trimmed or dropped silently: a shortened needle matches more
    than was asked for, and a dropped one is a search that never ran.
    """
    needles: List[str] = []
    for value in [query, *(any_of or [])]:
        text = value.strip() if isinstance(value, str) else ""
        if not text or text in needles:
            continue
        if "\n" in text or "\r" in text:
            return [], "the search matches one line at a time: pass each line as its own entry in any_of"
        if len(text) > MAX_NEEDLE_CHARS:
            return [], f"a search string is longer than {MAX_NEEDLE_CHARS} characters; search for a shorter part of it"
        needles.append(text)
    if not needles:
        return [], "query or any_of is required"
    if len(needles) > MAX_NEEDLES:
        return [], f"at most {MAX_NEEDLES} strings per search"
    return needles, None


def _link(repo: str, sha: str, path: str = "<path>", line: str = "<line>") -> str:
    """Where a reader opens the code: a permalink at the commit that was read."""
    return f"{github_web_url()}/{repo}/blob/{sha}/{path}#L{line}"


def _hosted_search(user_id: str, repo: str, needles: List[str], too_large: str) -> Dict[str, Any]:
    """GitHub's own code search, for a repository too large to fetch.

    It answers from an index of the default branch and can miss code, which is
    why it is the fallback and why its "nothing found" is never reported as
    absence. One request per string, since the index has no OR for phrases.
    """
    found: Dict[str, List[str]] = {}
    try:
        for needle in needles:
            response = requests.get(
                f"{github_api_url()}/search/code",
                headers=_headers(user_id, repo, "application/vnd.github.text-match+json"),
                params={"q": f'"{needle}" repo:{repo}', "per_page": HOSTED_RESULTS_PER_STRING},
                timeout=(10, 20),
            )
            if response.status_code != 200:
                raise _Unavailable(f"GitHub's hosted search answered {response.status_code}")
            for item in response.json().get("items") or []:
                fragments = [m.get("fragment", "") for m in item.get("text_matches") or [] if isinstance(m, dict)]
                lines = [line.strip()[:snapshots.MAX_LINE_CHARS] for f in fragments for line in f.split("\n")
                         if needle.casefold() in line.casefold()]
                found.setdefault(str(item.get("path")), []).extend(lines[:3])
    except (requests.RequestException, ValueError) as exc:
        return {"repo": repo, "status": "unavailable",
                "note": f"search unavailable: {too_large}, and GitHub's hosted search failed ({type(exc).__name__})"}
    except _Unavailable as exc:
        return {"repo": repo, "status": "unavailable", "note": f"search unavailable: {too_large}, and {exc}"}
    return {
        "repo": repo,
        "status": "hosted",
        "note": (
            f"hosted search: {too_large}, so GitHub's own index of the default branch answered. "
            f"{_n(len(found), 'file')} matched. The matches are real; a file or string it does not list "
            "may still exist. Read a file it names with action='read_file' or 'find_in_file'."
        ),
        "link": f"{github_web_url()}/{repo}/blob/HEAD/<path>",
        "matches": [{"path": path, "text": " … ".join(lines)} for path, lines in list(found.items())[:MATCHES_PER_REPO]],
    }


def _not_searched(count: int) -> str:
    if not count:
        return ""
    return (f" {_n(count, 'file')} not searched (dependency directories, binary files, files over 1 MB): "
            "a match inside those would not be found.")


def _search_one(user_id: str, org: str, session: str, repo: str, default_branch: Optional[str],
                commit: Optional[str], needles: List[str], args: Dict[str, Any], deadline: float,
                matches_left: int) -> Dict[str, Any]:
    entry: Dict[str, Any] = {"repo": repo}
    try:
        sha = _resolve_commit(user_id, org, session, repo, default_branch, commit)
        entry["commit"] = sha
        path = _fetch_snapshot(user_id, org, session, repo, sha, deadline)
        result = snapshots.scan(
            path, needles, path_glob=args.get("path_glob"), case_sensitive=bool(args.get("case_sensitive")),
            max_matches=max(0, min(MATCHES_PER_REPO, matches_left)), deadline=deadline,
        )
    except SnapshotTooLarge as exc:
        return _hosted_search(user_id, repo, needles, str(exc))
    except (_Unavailable, SnapshotUnavailable) as exc:
        entry.update(status="unavailable", note=f"search unavailable: {exc}")
        return entry
    except Exception as exc:
        logger.exception("[GithubCode] Search failed")
        entry.update(status="unavailable", note=f"search unavailable: {type(exc).__name__} while reading the archive")
        return entry

    where = f"{repo}@{sha[:10]}"
    if not commit:
        # Say which code this is, so a report does not present the default
        # branch as what production runs.
        where += f" (default branch{f' {default_branch}' if default_branch else ''})"
    entry["link"] = _link(repo, sha)
    skipped = _not_searched(result.files_skipped)
    if not result.complete:
        entry.update(status="incomplete", note=(
            f"search incomplete: scanned {_n(result.files_scanned, 'file')} of {where} before the time limit; "
            "the rest was not searched. Narrow it with repo= or path_glob= and search again."))
    elif result.total_matches == 0:
        entry.update(status="searched", note=f"no matches in {_n(result.files_scanned, 'file')} of {where}.{skipped}")
    else:
        shown = len(result.matches)
        more = f" (showing the first {shown})" if shown < result.total_matches else ""
        entry.update(status="searched", note=(
            f"{_n(result.total_matches, 'matching line')} in {_n(result.files_scanned, 'file')} of {where}{more}.{skipped}"))
    # The note comes before the matches: it is what must survive if the output is cut.
    entry.update(
        files_searched=result.files_scanned,
        files_not_searched=result.files_skipped,
        total_matches=result.total_matches,
        matches=[{"path": m.path, "line": m.line_no, "text": m.line} for m in result.matches],
    )
    return entry


def _search(user_id: str, org: str, session: str, connected: Dict[str, Tuple[str, Optional[str]]],
            args: Dict[str, Any]) -> Dict[str, Any]:
    needles, problem = _needles(args.get("query"), args.get("any_of"))
    if problem:
        return _error(problem)
    if args.get("repo"):
        targets = [connected[args["repo"].lower()]]
    else:
        targets = list(connected.values())
    deadline = time.monotonic() + CALL_BUDGET_SECONDS
    repos: List[Dict[str, Any]] = []
    shown = 0
    for index, (repo, default_branch) in enumerate(targets):
        if index >= MAX_REPOS_PER_SEARCH:
            repos.append({"repo": repo, "status": "unavailable",
                          "note": f"search unavailable: only {MAX_REPOS_PER_SEARCH} repositories are searched per call; pass repo='{repo}'"})
            continue
        if time.monotonic() > deadline:
            repos.append({"repo": repo, "status": "unavailable",
                          "note": f"search unavailable: the time limit was reached before this repository; pass repo='{repo}'"})
            continue
        entry = _search_one(user_id, org, session, repo, default_branch, args.get("commit"),
                            needles, args, deadline, MAX_TOTAL_MATCHES - shown)
        shown += len(entry.get("matches") or [])
        repos.append(entry)

    fully = [r for r in repos if r["status"] == "searched"]
    total_files = sum(len(r.get("matches") or []) for r in repos if r["status"] == "hosted")
    total = sum(r.get("total_matches", 0) for r in repos)
    summary = (f"{_n(total, 'matching line')}; {len(fully)} of {len(repos)} connected repositories fully searched."
               if len(repos) != 1 else repos[0]["note"])
    if total_files and len(repos) != 1:
        summary += f" GitHub's hosted search named {_n(total_files, 'more file')} in repositories too large to fetch."
    out: Dict[str, Any] = {
        "status": "success" if len(fully) == len(repos) else "partial",
        "searched_for": needles,
        "summary": summary,
    }
    if len(fully) != len(repos):
        out["warning"] = _ABSENCE_WARNING
    out["repos"] = repos
    return _fit(out)


def _fit(out: Dict[str, Any]) -> Dict[str, Any]:
    """Drop matching lines, longest list first, until the answer fits. Counts and notes stay."""
    while len(_dump(out)) > MAX_OUTPUT_CHARS:
        longest = max(out["repos"], key=lambda r: len(r.get("matches") or []))
        if not longest.get("matches"):
            break
        longest["matches"] = longest["matches"][: len(longest["matches"]) // 2]
        longest["matches_shown"] = len(longest["matches"])
        longest["note"] += " Some matching lines were left out to keep this answer short; narrow the search to see them."
    return out


def _dump(value: Dict[str, Any]) -> str:
    return json.dumps(value, default=str, ensure_ascii=False)


def _clean_path(path: Optional[str]) -> str:
    clean = (path or "").strip().lstrip("/")
    if not clean or any(part in ("", ".", "..") for part in clean.split("/")) or any(ord(c) < 32 for c in clean):
        raise _Unavailable(f"'{(path or '')[:200]}' is not a valid file path")
    return clean


def _read_text(user_id: str, repo: str, path: Optional[str], sha: str) -> Tuple[str, str]:
    """(clean path, text) of a file at a commit that is known to exist."""
    clean = _clean_path(path)
    try:
        response = _get(user_id, repo, f"/contents/{quote(clean, safe='/')}", params={"ref": sha},
                        accept="application/vnd.github.raw+json", stream=True)
    except _NotFound as exc:
        # The commit resolved a moment ago with the same credential, so this
        # 404 is about the path.
        raise _NoSuchFile(f"no file at '{clean}' in {repo}@{sha[:10]}") from exc
    try:
        data = bytearray()
        for chunk in response.iter_content(chunk_size=64 * 1024):
            data += chunk
            if len(data) > MAX_READ_BYTES:
                raise _Unavailable(f"'{clean}' is larger than {MAX_READ_BYTES // (1024 * 1024)} MB")
        is_json = "application/json" in (response.headers.get("Content-Type") or "")
    except requests.RequestException as exc:
        raise _Unavailable(f"the download was interrupted ({type(exc).__name__})") from exc
    finally:
        response.close()
    if is_json:
        # Asked for the raw file and got the contents API's JSON form: a
        # directory, a submodule, or a host that does not serve raw files.
        raise _Unavailable(f"'{clean}' is not a file this GitHub host returns as text")
    text = snapshots.decode_text(bytes(data))
    if text is None:
        raise _Unavailable(f"'{clean}' is a binary file")
    return clean, text


def _read_file(user_id: str, repo: str, sha: str, args: Dict[str, Any]) -> Dict[str, Any]:
    from .bitbucket.utils import page_file_content

    clean, content = _read_text(user_id, repo, args.get("path"), sha)
    return {
        "status": "success", "repo": repo, "commit": sha, "path": clean, "link": _link(repo, sha, clean),
        "content": page_file_content(content, args.get("start_line") or 1, args.get("start_char") or 0, ref=sha),
    }


def _find_in_file(user_id: str, repo: str, sha: str, args: Dict[str, Any]) -> Dict[str, Any]:
    """The lines of one file that contain the query: literal, like 'search', never a pattern."""
    needles, problem = _needles(args.get("query"), None)
    if problem:
        return _error(problem)
    clean, content = _read_text(user_id, repo, args.get("path"), sha)
    exact = bool(args.get("case_sensitive"))
    needle = needles[0] if exact else needles[0].casefold()
    lines = content.split("\n")
    hits = [(number, line) for number, line in enumerate(lines, start=1)
            if needle in (line if exact else line.casefold())]
    where = f"{clean} of {repo}@{sha[:10]}"
    shown = hits[:MATCHES_PER_REPO]
    more = f" (showing the first {len(shown)})" if len(shown) < len(hits) else ""
    return {
        "status": "success", "repo": repo, "commit": sha, "path": clean, "link": _link(repo, sha, clean),
        "total_matches": len(hits),
        "note": (f"no matching lines in {where} ({_n(len(lines), 'line')} read)" if not hits
                 else f"{_n(len(hits), 'matching line')} in {where}{more}"),
        "matches": [f"L{number}: {line.strip()[:snapshots.MAX_LINE_CHARS]}" for number, line in shown],
    }


def _error(message: str) -> Dict[str, Any]:
    return {"status": "error", "error": message}


def _run(action: str, user_id: str, session_id: str, args: Dict[str, Any]) -> Dict[str, Any]:
    try:
        connected = _connected_repos(user_id)
    except Exception as exc:
        logger.exception("[GithubCode] Could not list connected repositories")
        return {"status": "unavailable", "note": f"search unavailable: could not list connected repositories ({type(exc).__name__})"}
    if not connected:
        return _error("No GitHub repository is connected.")

    repo_arg = args.get("repo")
    if repo_arg and repo_arg.lower() not in connected:
        names = ", ".join(name for name, _ in connected.values())
        return _error(f"'{repo_arg}' is not a connected repository. Connected: {names}")
    org = _org_segment(user_id)
    if action == "search":
        return _search(user_id, org, session_id, connected, args)

    if not repo_arg:
        if len(connected) != 1:
            return _error(f"repo is required for '{action}' (several repositories are connected)")
        repo_arg = next(iter(connected))
    repo, default_branch = connected[repo_arg.lower()]
    handler = {"read_file": _read_file, "find_in_file": _find_in_file}[action]
    try:
        sha = _resolve_commit(user_id, org, session_id, repo, default_branch, args.get("commit"))
        return handler(user_id, repo, sha, args)
    except _NoSuchFile as exc:
        return {"status": "not_found", "repo": repo, "commit": sha, "note": str(exc)}
    except _Unavailable as exc:
        return {"status": "unavailable", "repo": repo, "note": f"{action} unavailable: {exc}"}


def github_code(action: str, repo: Optional[str] = None, query: Optional[str] = None,
                any_of: Optional[List[str]] = None, path: Optional[str] = None,
                path_glob: Optional[str] = None, commit: Optional[str] = None,
                case_sensitive: bool = False, start_line: Optional[int] = None,
                start_char: Optional[int] = None, user_id: Optional[str] = None,
                session_id: Optional[str] = None, **_kwargs) -> str:
    """Search or read the code of connected GitHub repositories. Read-only."""
    if not user_id:
        return json.dumps(_error("No user context available"))
    if action not in ("search", "read_file", "find_in_file"):
        return json.dumps(_error(f"Invalid action '{action}'. Valid actions: search, read_file, find_in_file"))
    args = {"repo": repo.strip() if isinstance(repo, str) and repo.strip() else None,
            "query": query, "any_of": any_of, "path": path, "path_glob": path_glob,
            "commit": commit.strip() if isinstance(commit, str) and commit.strip() else None,
            "case_sensitive": case_sensitive, "start_line": start_line, "start_char": start_char}
    # Outside a session there is nothing to tie a snapshot's lifetime to, so it
    # lives for this call only.
    one_off = None if session_id else f"call-{uuid.uuid4().hex}"
    # A fan-out sub-agent's session is "<investigation>::<agent>". Its snapshots
    # belong to the investigation: one download and one pinned commit for all
    # of its agents, removed together when it ends.
    session = (session_id or one_off).split("::", 1)[0]
    try:
        return _dump(_run(action, user_id, session, args))
    except Exception as exc:
        logger.exception("[GithubCode] %s failed", action)
        return _dump({"status": "unavailable", "note": f"{action} unavailable: {type(exc).__name__}"})
    finally:
        if one_off:
            snapshots.remove_session_everywhere(one_off)
