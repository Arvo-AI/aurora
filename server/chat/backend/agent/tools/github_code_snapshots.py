"""A repository's code at one commit, kept as the tarball GitHub serves.

GitHub's hosted code search indexes only a repository's default branch, skips
large files and forks, and can lag or return nothing for a repository it has
not indexed. "No results" from it does not mean the code is not there. To
answer "is this string in the repository" Aurora reads the code itself.

The tarball is never unpacked. It is read as a stream, member by member, and
only regular files are opened, so a symlink or a ``../`` path inside an archive
has nothing to act on, and a repository costs its compressed size on disk.

Where a snapshot lives:

    <root>/org_<org>/session_<session>/<owner>__<repo>@<sha>.tar.gz

Both ids come from the server's own context, never from the model, and a
snapshot is read only by the session that fetched it. A session's directory is
removed when its investigation ends. The store is local to the process's
machine, so anything a crashed investigation leaves behind is removed by the
next fetch on the same machine once it is old enough (a beat task would run on
one worker and miss the others).
"""

from __future__ import annotations

import fnmatch
import hashlib
import logging
import os
import re
import shutil
import tarfile
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterator, List, Optional, Sequence

logger = logging.getLogger(__name__)

# A compressed repository larger than this is not fetched.
MAX_TARBALL_BYTES = 150 * 1024 * 1024
# All snapshots on this machine together. The worker's ephemeral storage is
# capped by the chart; this stays well inside it.
MAX_STORE_BYTES = 512 * 1024 * 1024
# A session directory untouched for this long belongs to an investigation that
# ended without cleaning up.
STALE_AFTER_SECONDS = 3 * 3600
DOWNLOAD_DEADLINE_SECONDS = 60
# A file larger than this is generated or data, not code someone wrote.
MAX_FILE_BYTES = 1024 * 1024
MAX_LINE_CHARS = 200

_SAFE_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_SHA = re.compile(r"^[0-9a-f]{40}$")
_REPO_PART = re.compile(r"^[A-Za-z0-9_.-]{1,100}$")

# Directories that hold installed dependencies, never code the team wrote.
# Deliberately short: `build`, `dist`, `target` and `out` are ordinary source
# directory names too, and a file skipped here is a file a search cannot find.
# Every skipped file is counted and the count is shown with the result.
SKIPPED_DIRS = frozenset({
    ".git", "node_modules", "vendor", "bower_components", "__pycache__",
    ".venv", "venv", ".tox", ".terraform", "Pods",
})
SKIPPED_SUFFIXES = (
    ".min.js", ".min.css", ".map", ".png", ".jpg", ".jpeg", ".gif", ".ico", ".webp", ".pdf",
    ".zip", ".gz", ".tgz", ".tar", ".jar", ".war", ".class", ".so", ".dylib", ".dll", ".exe",
    ".woff", ".woff2", ".ttf", ".eot", ".mp3", ".mp4", ".mov", ".pyc", ".parquet", ".sqlite",
)
# The most snapshots one session may hold: a commit= steered to many values
# must not fill the store that every organization on this machine shares.
MAX_SNAPSHOTS_PER_SESSION = 8
# A session idle this long may be evicted when the store is full.
EVICTABLE_AFTER_SECONDS = 15 * 60


class SnapshotUnavailable(Exception):
    """The repository could not be fetched. The message says why, for the model."""


class SnapshotTooLarge(SnapshotUnavailable):
    """The repository is over the size that is fetched. Not a failure to retry."""


def snapshot_root() -> Path:
    return Path(tempfile.gettempdir()) / "aurora-code-snapshots"


def _id_segment(value: str) -> str:
    """An id as one path segment. Anything unusual is hashed, never trusted."""
    value = str(value)
    if _SAFE_ID.fullmatch(value):
        return value
    return "h" + hashlib.sha256(value.encode("utf-8", "replace")).hexdigest()[:40]


def _under_root(*segments: str) -> Path:
    """A path below the snapshot root. Every path this module writes comes from here.

    The segments are already validated or hashed; this is the second lock, and
    the one place that proves nothing built from them leaves the store.
    """
    root = os.path.abspath(snapshot_root())
    path = os.path.normpath(os.path.join(root, *segments))
    if not path.startswith(root + os.sep):
        raise ValueError("path leaves the snapshot store")
    return Path(path)


def session_dir(org_id: str, session_id: str) -> Path:
    return _under_root(f"org_{_id_segment(org_id)}", f"session_{_id_segment(session_id)}")


def valid_repo(repo_full_name: str) -> bool:
    parts = repo_full_name.split("/") if isinstance(repo_full_name, str) else []
    return (len(parts) == 2 and all(_REPO_PART.fullmatch(p) for p in parts)
            and not any(p in (".", "..") for p in parts))


def valid_sha(sha: str) -> bool:
    return isinstance(sha, str) and bool(_SHA.fullmatch(sha))


def _snapshot_name(repo_full_name: str, sha: str) -> str:
    owner, repo = repo_full_name.split("/")
    return f"{owner}__{repo}@{sha}.tar.gz"


def snapshot_path(org_id: str, session_id: str, repo_full_name: str, sha: str) -> Path:
    if not valid_repo(repo_full_name) or not valid_sha(sha):
        raise ValueError("invalid repository or commit")
    return _under_root(*session_dir(org_id, session_id).parts[-2:], _snapshot_name(repo_full_name, sha))


def _pin_path(org_id: str, session_id: str, repo_full_name: str) -> Path:
    owner, repo = repo_full_name.split("/")
    return _under_root(*session_dir(org_id, session_id).parts[-2:], f"{owner}__{repo}.pin")


def _make_private(directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    for path in (snapshot_root(), directory.parent, directory):
        os.chmod(path, 0o700)


def pinned_sha(org_id: str, session_id: str, repo_full_name: str) -> Optional[str]:
    """The commit this session reads the repository at, if it has chosen one.

    A session keeps reading the commit it first saw, so two reads in one
    investigation cannot disagree because someone pushed in between. Asking
    for another commit explicitly reads that one and does not move the pin.
    """
    if not valid_repo(repo_full_name):
        return None
    try:
        sha = _pin_path(org_id, session_id, repo_full_name).read_text().strip()
    except OSError:
        return None
    return sha if valid_sha(sha) else None


def pin(org_id: str, session_id: str, repo_full_name: str, sha: str) -> str:
    """Record ``sha`` as the session's commit for the repository unless one is recorded.

    Returns the pinned commit, which is an earlier one when another reader of
    the same session got there first.
    """
    if not valid_repo(repo_full_name) or not valid_sha(sha):
        raise ValueError("invalid repository or commit")
    path = _pin_path(org_id, session_id, repo_full_name)
    _make_private(path.parent)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return pinned_sha(org_id, session_id, repo_full_name) or sha
    with os.fdopen(fd, "w") as handle:
        handle.write(sha)
    return sha


def holds(org_id: str, session_id: str, repo_full_name: str, sha: str) -> bool:
    """Whether the session already fetched this commit (so it is known to exist)."""
    try:
        return snapshot_path(org_id, session_id, repo_full_name, sha).is_file()
    except ValueError:
        return False


def _tree_size(path: Path) -> int:
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.lstat(os.path.join(root, name)).st_size
            except OSError:
                continue
    return total


def _session_dirs() -> Iterator[Path]:
    try:
        orgs = [p for p in snapshot_root().iterdir() if p.is_dir() and not p.is_symlink()]
    except OSError:
        return
    for org in orgs:
        try:
            yield from (p for p in org.iterdir() if p.is_dir() and not p.is_symlink())
        except OSError:
            continue


def sweep(now: Optional[float] = None, stale_after: float = STALE_AFTER_SECONDS) -> int:
    """Remove session directories nothing has touched for ``stale_after`` seconds."""
    now = time.time() if now is None else now
    removed = 0
    for directory in _session_dirs():
        try:
            if now - directory.stat().st_mtime < stale_after:
                continue
        except OSError:
            continue
        shutil.rmtree(directory, ignore_errors=True)
        removed += 1
    if removed:
        logger.info("[CodeSnapshots] Removed %d stale session director%s", removed, "y" if removed == 1 else "ies")
    return removed


def remove_session(org_id: Optional[str], session_id: Optional[str]) -> None:
    """Delete everything a session fetched. Safe to call when it fetched nothing."""
    if not org_id or not session_id:
        return
    directory = session_dir(org_id, session_id)
    if directory.exists():
        shutil.rmtree(directory, ignore_errors=True)
        logger.info("[CodeSnapshots] Removed the snapshots of one session")


def remove_session_everywhere(session_id: Optional[str]) -> None:
    """Delete a session's snapshots when the caller does not know its org."""
    if not session_id:
        return
    name = f"session_{_id_segment(session_id)}"
    for directory in [d for d in _session_dirs() if d.name == name]:
        shutil.rmtree(directory, ignore_errors=True)


def _make_room(keep: Path) -> bool:
    """Whether one more snapshot fits, after evicting idle sessions if it does not."""
    needed = MAX_STORE_BYTES - MAX_TARBALL_BYTES
    if _tree_size(snapshot_root()) <= needed:
        return True
    now = time.time()
    idle = []
    for directory in _session_dirs():
        try:
            age = now - directory.stat().st_mtime
        except OSError:
            continue
        if directory != keep and age > EVICTABLE_AFTER_SECONDS:
            idle.append((age, directory))
    for _age, directory in sorted(idle, key=lambda item: item[0], reverse=True):
        shutil.rmtree(directory, ignore_errors=True)
        if _tree_size(snapshot_root()) <= needed:
            return True
    return False


def ensure(org_id: str, session_id: str, repo_full_name: str, sha: str,
           download: Callable[[Callable[[bytes], None]], None]) -> Path:
    """The snapshot's path, fetching it first if this session does not hold it.

    ``download`` is called with a ``write(chunk)`` function and streams the
    tarball into it. The size cap is enforced here, on the bytes as they
    arrive, so a wrong ``Content-Length`` cannot get past it.
    """
    path = snapshot_path(org_id, session_id, repo_full_name, sha)
    if path.is_file():
        os.utime(path.parent, None)
        return path

    sweep()
    _make_private(path.parent)
    held = sum(1 for p in path.parent.iterdir() if p.name.endswith(".tar.gz"))
    if held >= MAX_SNAPSHOTS_PER_SESSION:
        raise SnapshotUnavailable(
            f"this investigation already holds {held} repository snapshots, the most it may; "
            "search the commits already fetched")
    if not _make_room(path.parent):
        raise SnapshotUnavailable("the code snapshot store on this worker is full; try again in a few minutes")
    fd, partial = tempfile.mkstemp(dir=path.parent, prefix=".partial-")
    written = 0

    def write(chunk: bytes) -> None:
        nonlocal written
        written += len(chunk)
        if written > MAX_TARBALL_BYTES:
            raise SnapshotTooLarge(
                f"the repository is larger than {MAX_TARBALL_BYTES // (1024 * 1024)} MB compressed")
        os.write(fd, chunk)

    try:
        try:
            download(write)
        finally:
            os.close(fd)
        if written == 0:
            raise SnapshotUnavailable("GitHub returned an empty archive")
        os.replace(partial, path)
    except BaseException:
        try:
            os.unlink(partial)
        except OSError:
            pass  # already gone; the failure being raised is the one that matters
        raise
    return path


@dataclass
class Match:
    path: str
    line_no: int
    line: str


@dataclass
class ScanResult:
    files_scanned: int = 0
    # Files the glob selected that were not read: dependency directories,
    # binaries, files over MAX_FILE_BYTES. A match inside one is not found.
    files_skipped: int = 0
    matches: List[Match] = field(default_factory=list)
    total_matches: int = 0
    # False when the deadline passed before the archive's end.
    complete: bool = True


def _skipped(path: str, size: int) -> bool:
    parts = path.split("/")
    if any(part in SKIPPED_DIRS for part in parts[:-1]):
        return True
    return size > MAX_FILE_BYTES or parts[-1].lower().endswith(SKIPPED_SUFFIXES)


_UTF16_BOMS = (b"\xff\xfe", b"\xfe\xff")


def decode_text(data: bytes) -> Optional[str]:
    """The bytes as text, or None for a binary file. UTF-16 with a byte-order mark is text."""
    if data[:2] in _UTF16_BOMS:
        try:
            return data.decode("utf-16")
        except UnicodeDecodeError:
            return None
    if b"\x00" in data[:8192]:
        return None
    return data.decode("utf-8", errors="replace")


def _printable(text: str) -> str:
    return "".join(ch if ch.isprintable() or ch == "\t" else "?" for ch in text)


def repo_path(member_name: str) -> str:
    """A member's path inside the repository: GitHub wraps everything in one top directory."""
    _top, _sep, rest = member_name.partition("/")
    return rest


def scan(path: Path, needles: Sequence[str], *, path_glob: Optional[str] = None,
         case_sensitive: bool = False, max_matches: int = 50,
         deadline: Optional[float] = None) -> ScanResult:
    """Search every text file of a snapshot for any of ``needles``, literally.

    No regular expressions: the needles come from the model, and a literal
    search cannot be made to backtrack. Matching lines are returned up to
    ``max_matches``; every match is still counted.
    """
    fold = (lambda text: text) if case_sensitive else str.casefold
    wanted = [fold(n) for n in needles if n]
    result = ScanResult()
    if not wanted:
        return result
    with tarfile.open(path, mode="r:gz") as archive:
        for member in archive:
            if deadline is not None and time.monotonic() > deadline:
                result.complete = False
                break
            name = repo_path(member.name)
            if not member.isfile() or not name or (path_glob and not fnmatch.fnmatch(name, path_glob)):
                continue
            text = _member_text(archive, member, name)
            if text is None:
                result.files_skipped += 1
                continue
            result.files_scanned += 1
            if any(n in fold(text) for n in wanted):
                _collect(result, name, text, wanted, fold, max_matches)
    return result


def _member_text(archive: tarfile.TarFile, member: tarfile.TarInfo, name: str) -> Optional[str]:
    """The file's text, or None for a file that is not searched (see ``_skipped``, ``decode_text``)."""
    if _skipped(name, member.size):
        return None
    handle = archive.extractfile(member)
    return decode_text(handle.read()) if handle is not None else None


def _collect(result: ScanResult, name: str, text: str, wanted: Sequence[str], fold, max_matches: int) -> None:
    """Count every matching line of one file; keep lines while there is room."""
    for line_no, line in enumerate(text.split("\n"), start=1):
        if not any(n in fold(line) for n in wanted):
            continue
        result.total_matches += 1
        if len(result.matches) < max_matches:
            result.matches.append(Match(_printable(name), line_no, _printable(line.strip())[:MAX_LINE_CHARS]))
