#!/usr/bin/env python3
# gsd-path project runtime
"""Named checkouts for task isolation, verify sidecars, and task landing.

The orchestrator calls this helper instead of inventing git worktree, commit,
or cherry-pick commands. Every checkout this module creates is a named branch;
it never detaches HEAD.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import shlex
import shutil
import os
import re
import stat
import subprocess
import sys
from datetime import datetime, timezone

# Runtime helpers must not modify their immutable installation.
sys.dont_write_bytecode = True
import tempfile
from pathlib import Path, PurePosixPath
from typing import Dict, Iterator, List, Optional, Sequence, Set, Tuple

if __package__:
    from .pipeline_git import (
        attest_commit_body,
        attest_commit_subject,
        is_bound_branch,
        ship_commit_body,
        ship_subject,
        task_commit_body,
        task_commit_subject,
    )
    from . import _common
    from . import worktree_paths
else:
    try:
        from pipeline_git import (
            attest_commit_body,
            attest_commit_subject,
            is_bound_branch,
            ship_commit_body,
            ship_subject,
            task_commit_body,
            task_commit_subject,
        )
        import _common
        import worktree_paths
    except ImportError:  # pragma: no cover - package import used by tests
        from scripts.pipeline_git import (
            attest_commit_body,
            attest_commit_subject,
            is_bound_branch,
            ship_commit_body,
            ship_subject,
            task_commit_body,
            task_commit_subject,
        )
        from scripts import _common
        from scripts import worktree_paths


TASK_BRANCH_PREFIX = "gsd-path-task/"
TASK_AUTHORIZATION_PREFIX = "refs/gsd-path/task-authorizations/"
VERIFY_BRANCH_PREFIX = "gsd-path-verify/"
DISCUSSION_PATHS = frozenset(
    {".project/discuss/DIALOGUE.md", ".project/discuss/ANSWERS.md"}
)
VERIFY_LEDGER_PATH = _common.VERIFY_LEDGER_PATH
# recover verdicts that count as a landed task
LANDED_VERDICTS = frozenset({"recovered", "attested"})
# The withdrawn-tombstone citation rule is shared through _common (#483).
withdrawn_citations = _common.withdrawn_citations
# Orchestrator bookkeeping that may stay uncommitted in the primary while a
# parallel task lands; the next `.project` checkpoint commits it.
BOOKKEEPING_PATHS = DISCUSSION_PATHS | {
    VERIFY_LEDGER_PATH, ".project/config.json", ".project/model-policy.json",
}
# Bookkeeping path prefixes: pipeline records plus the guard's own install
# artifacts. git_guard and the post-adoption proof share this one definition.
BOOKKEEPING_PREFIXES = (
    ".project/",
    ".gsd-path/",
    ".claude/settings.json",
    ".codex/hooks.json",
    ".cursor/hooks.json",
)
TASK_ID_RE = re.compile(r"^[A-Za-z][A-Za-z0-9._-]*$")
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
FIELD_PATTERN = _common.FIELD_PATTERN
INLINE_LIST_PATTERN = _common.INLINE_LIST_PATTERN
LIST_ITEM_PATTERN = _common.LIST_ITEM_PATTERN
COLLECT_JOURNAL_SCHEMA = "gsd-path/collect-artifact/v1"
NULL_SHA = "0" * 40
RETIRE_HINT = (
    " A stale isolate or sidecar from an earlier attempt may be there; retire it first:"
    " `python3 -B <absolute isolation.py> retire --repo <absolute primary>"
    " --worktree <path> --branch <branch> --force` (retire --force exists for exactly"
    " this; a stale review sidecar must be hash-compared against its archived copy"
    " before retiring)"
)


class IsolationError(RuntimeError):
    """Raised when isolation, landing, or retirement cannot proceed."""


class RemovalError(IsolationError):
    """Raised when the removal of a sidecar worktree fails."""


def run_git(repo: Path, *arguments: str, **kwargs):
    if arguments[:2] == ("worktree", "remove"):
        kwargs["env"] = {**_common.git_environment(), "LC_ALL": "C"}
    return _common.run_git(repo, *arguments, **kwargs)


def git_output(repo: Path, *arguments: str) -> str:
    result = run_git(repo, *arguments)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip() or "git command failed"
        raise IsolationError(detail)
    return result.stdout.strip()


def require_directory(path: Path, label: str) -> Path:
    resolved = path.resolve()
    if not resolved.is_dir():
        raise IsolationError(f"{label} is not a directory: {resolved}")
    return resolved


def require_attached(repo: Path) -> str:
    branch = git_output(repo, "branch", "--show-current")
    if not branch:
        raise IsolationError(f"HEAD is detached in {repo}; expected a named branch")
    return branch


def require_bound(repo: Path) -> str:
    branch = require_attached(repo)
    if not is_bound_branch(branch):
        raise IsolationError(
            f"primary branch must be canonical gsd-path/M00N, found {branch}"
        )
    return branch


def require_commit(repo: Path, value: str) -> str:
    result = run_git(repo, "rev-parse", "--verify", "--quiet", f"{value}^{{commit}}")
    if result.returncode != 0:
        raise IsolationError(f"does not resolve to a commit: {value}")
    return result.stdout.strip()


def require_full_sha(value: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{40}", value):
        raise IsolationError(
            f"base must be a full 40-character SHA: {value}; "
            "resolve a ref or a short SHA with git rev-parse first"
        )
    return value


def current_sha(repo: Path) -> str:
    return git_output(repo, "rev-parse", "HEAD")


def worktree_root(repo: Path) -> Path:
    return Path(git_output(repo, "rev-parse", "--show-toplevel")).resolve()


def common_git_dir(repo: Path) -> Path:
    raw = Path(git_output(repo, "rev-parse", "--git-common-dir"))
    if raw.is_absolute():
        return raw.resolve()
    return (repo / raw).resolve()


def sidecar_root(primary: Path, kind: str, name: str, *, pin: bool = False) -> Path:
    # Recovery resolves the same placements per task; each resolution lists
    # every worktree. Within one read-only run the answer cannot change, so
    # the entrypoint-cleared memo answers repeats (#469).
    key = ("sidecar-root", str(primary), kind, name)
    run_active = ("head-sha", str(primary)) in _RECOVERY_MEMO
    try:
        if run_active and not pin and key in _RECOVERY_MEMO:
            return _RECOVERY_MEMO[key]  # type: ignore[return-value]
        resolved = worktree_paths.worktree_path(primary, kind, name, pin=pin)
        if run_active and not pin:
            # Only a read-only recovery run memoizes; pinning writes a
            # placement receipt and must always run for real (#469).
            _RECOVERY_MEMO[key] = resolved
        return resolved
    except (ValueError, OSError) as error:
        raise IsolationError(str(error)) from error


def release_workspace_quietly(primary: Path) -> None:
    """Best-effort placement hygiene after a sidecar retires; never blocks landing."""
    with contextlib.suppress(ValueError, OSError):
        worktree_paths.release_workspace(primary)


def validate_task_id(task_id: str) -> str:
    if not TASK_ID_RE.fullmatch(task_id):
        raise IsolationError(f"invalid task id: {task_id}")
    return task_id


def validate_name(name: str, label: str) -> str:
    if not NAME_RE.fullmatch(name):
        raise IsolationError(f"invalid {label}: {name}")
    return name


def task_branch_name(task_id: str) -> str:
    return f"{TASK_BRANCH_PREFIX}{validate_task_id(task_id)}"


def task_authorization_ref(task_id: str) -> str:
    return f"{TASK_AUTHORIZATION_PREFIX}{validate_task_id(task_id)}"


def _delete_task_authorization(primary: Path, branch: str) -> None:
    if branch.startswith(TASK_BRANCH_PREFIX):
        task_id = validate_task_id(branch.removeprefix(TASK_BRANCH_PREFIX))
        deleted = run_git(
            primary, "update-ref", "-d", task_authorization_ref(task_id)
        )
        if deleted.returncode != 0:
            detail = deleted.stderr.strip() or deleted.stdout.strip()
            raise IsolationError(
                detail or f"could not clear task authorization for {task_id}"
            )


def authorized_task_worktree(worktree: Path, bound_branch: str) -> bool:
    try:
        worktree = require_directory(worktree, "task worktree")
        branch = require_attached(worktree)
        if not branch.startswith(TASK_BRANCH_PREFIX):
            return False
        task_id = validate_task_id(branch.removeprefix(TASK_BRANCH_PREFIX))
        records = _registered_worktrees(worktree)
        primary_matches = [
            path
            for path, record_branch in records.items()
            if record_branch == f"refs/heads/{bound_branch}"
        ]
        if len(primary_matches) != 1:
            return False
        primary = primary_matches[0]
        if (
            worktree != sidecar_root(primary, "task", task_id).resolve()
            or common_git_dir(worktree) != common_git_dir(primary)
        ):
            return False
        head = current_sha(worktree)
        authorization = run_git(
            worktree, "rev-parse", "--verify", task_authorization_ref(task_id)
        )
        if authorization.returncode != 0 or authorization.stdout.strip() != head:
            return False
        matches = []
        tasks_dir = worktree / ".project" / "tasks"
        if tasks_dir.is_symlink() or tasks_dir.resolve() != tasks_dir:
            return False
        for task_path in tasks_dir.glob("*.md") if tasks_dir.is_dir() else ():
            if task_path.is_symlink() or not task_path.is_file():
                return False
            fields, error = task_frontmatter(task_path.read_text(encoding="utf-8"))
            if error is None and fields is not None and fields.get("id") == task_id:
                matches.append(fields)
        if len(matches) != 1:
            return False
        fields = matches[0]
        agent = fields.get("agent")
        return (
            fields.get("status") == "in-progress"
            and fields.get("base") == head
            and fields.get("task_branch") == branch
            and Path(str(fields.get("worktree", ""))).resolve() == worktree
            and isinstance(agent, str)
            and agent not in {"", "null"}
        )
    except (IsolationError, OSError, UnicodeError):
        return False


def verify_branch_name(name: str) -> str:
    return f"{VERIFY_BRANCH_PREFIX}{validate_name(name, 'verify name')}"


def relative_posix(path: str) -> str:
    if os.name == "nt":
        # A native Windows relative path; backslash cannot occur in a name there.
        path = path.replace("\\", "/")
    parsed = PurePosixPath(path)
    if parsed.is_absolute() or ".." in parsed.parts:
        raise IsolationError(f"path must be relative without '..': {path}")
    return parsed.as_posix()


def _real_file(root: Path, relative: str, label: str) -> Path:
    normalized = relative_posix(relative)
    if normalized in {"", "."}:
        raise IsolationError(f"{label} must name a file")
    path = root / normalized
    if not path.is_file() or path.is_symlink():
        raise IsolationError(f"{label} is not a real file: {normalized}")
    try:
        path.resolve().relative_to(root)
    except ValueError as error:
        raise IsolationError(f"{label} escapes its worktree: {normalized}") from error
    return path


def _safe_destination(root: Path, relative: str) -> Path:
    normalized = relative_posix(relative)
    if normalized in {"", "."} or not normalized.startswith(".project/"):
        raise IsolationError("artifact destination must be a file under .project/")
    current = root
    parts = PurePosixPath(normalized).parts
    for part in parts[:-1]:
        current = current / part
        if current.is_symlink():
            raise IsolationError(f"artifact destination has a symlink parent: {normalized}")
    destination = root / normalized
    if destination.is_symlink() or (destination.exists() and not destination.is_file()):
        raise IsolationError(f"artifact destination is not a real file: {normalized}")
    return destination


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _collect_journal_path(primary: Path, request: Dict[str, object]) -> Path:
    key = hashlib.sha256(
        json.dumps(request, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return common_git_dir(primary) / "gsd-path" / "collect-artifact" / f"{key}.json"


def _write_collect_journal(path: Path, payload: Dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_name: Optional[str] = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=".collect-artifact-",
            delete=False,
        ) as handle:
            json.dump(payload, handle, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
            temporary_name = handle.name
        os.replace(temporary_name, path)
        temporary_name = None
    finally:
        if temporary_name:
            Path(temporary_name).unlink(missing_ok=True)


def _read_collect_journal(path: Path) -> Dict[str, object]:
    if path.is_symlink() or not path.is_file():
        raise IsolationError(f"artifact collection journal is not a real file: {path}")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise IsolationError(f"artifact collection journal is unreadable: {path}") from error
    if not isinstance(payload, dict):
        raise IsolationError("artifact collection journal must contain an object")
    return payload


def _validated_collect_journal(
    primary: Path,
    path: Path,
    *,
    allow_complete_from_other_worktree: bool = False,
) -> Dict[str, object]:
    journal = _read_collect_journal(path)
    request_fields = {
        "schema",
        "primary_worktree",
        "source_worktree",
        "base",
        "branch",
        "source",
        "destination",
        "expected_destination",
    }
    expected_fields = request_fields | {
        "bytes", "previous_sha256", "replaced", "sha256", "stage",
    }
    if set(journal) != expected_fields:
        raise IsolationError("artifact collection journal has invalid fields")
    if journal.get("schema") != COLLECT_JOURNAL_SCHEMA:
        raise IsolationError("artifact collection journal has invalid schema")
    string_fields = request_fields - {"schema", "expected_destination"}
    if any(not isinstance(journal.get(field), str) for field in string_fields):
        raise IsolationError("artifact collection journal has invalid request fields")
    try:
        require_full_sha(str(journal["base"]))
        relative_posix(str(journal["source"]))
        relative_posix(str(journal["destination"]))
    except IsolationError as error:
        raise IsolationError(
            f"artifact collection journal has an invalid request: {error}"
        ) from error
    if not Path(str(journal["primary_worktree"])).is_absolute():
        raise IsolationError("artifact collection primary worktree must be absolute")
    source_worktree = Path(str(journal["source_worktree"]))
    if not source_worktree.is_absolute():
        raise IsolationError("artifact collection source worktree must be absolute")
    if not str(journal["branch"]).startswith(VERIFY_BRANCH_PREFIX):
        raise IsolationError("artifact collection journal has an invalid verify branch")
    if journal.get("stage") not in {"prepared", "collected", "complete"}:
        raise IsolationError("artifact collection journal has an invalid stage")
    count = journal.get("bytes")
    if not isinstance(count, int) or isinstance(count, bool):
        raise IsolationError("artifact collection journal has invalid byte count")
    if not isinstance(journal.get("replaced"), bool):
        raise IsolationError("artifact collection journal has invalid replacement state")
    if not re.fullmatch(r"[0-9a-f]{64}", str(journal.get("sha256", ""))):
        raise IsolationError("artifact collection journal has invalid content hash")
    previous = journal.get("previous_sha256")
    if previous is not None and not re.fullmatch(r"[0-9a-f]{64}", str(previous)):
        raise IsolationError("artifact collection journal has invalid previous hash")
    expected = journal.get("expected_destination")
    if expected is not None and expected != "base" and not re.fullmatch(
        r"[0-9a-f]{64}", str(expected)
    ):
        raise IsolationError("artifact collection journal has invalid expected destination")
    if journal.get("primary_worktree") != str(primary) and not (
        allow_complete_from_other_worktree and journal["stage"] == "complete"
    ):
        raise IsolationError("artifact collection journal belongs to another worktree")
    return journal


def collect_artifact_recoveries(primary: Path) -> list[Dict[str, object]]:
    """Return validated incomplete artifact collection transactions."""
    primary = require_directory(primary, "primary worktree")
    root = common_git_dir(primary) / "gsd-path" / "collect-artifact"
    if not root.exists() and not root.is_symlink():
        return []
    if root.is_symlink() or not root.is_dir():
        raise IsolationError(f"artifact collection journal root is unsafe: {root}")
    recoveries = []
    for path in sorted(root.iterdir()):
        if path.suffix != ".json" or path.is_symlink() or not path.is_file():
            raise IsolationError(f"artifact collection journal entry is unsafe: {path}")
        journal = _validated_collect_journal(
            primary, path, allow_complete_from_other_worktree=True
        )
        if journal["stage"] != "complete":
            recoveries.append({**journal, "journal": str(path)})
    return recoveries


def _git_file(repo: Path, revision: str, path: str) -> bytes:
    git_path = PurePosixPath(path.replace("\\", "/")).as_posix()
    result = subprocess.run(
        ("git", "-C", str(repo), "show", f"{revision}:{git_path}"),
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        raise IsolationError(f"file is missing at {revision}: {path}")
    return result.stdout


def _registered_worktrees(primary: Path) -> Dict[Path, Optional[str]]:
    result = run_git(primary, "worktree", "list", "--porcelain")
    if result.returncode != 0:
        raise IsolationError(
            (result.stderr or result.stdout).strip() or "could not list worktrees"
        )
    records: Dict[Path, Optional[str]] = {}
    for block in result.stdout.strip().split("\n\n"):
        fields = block.splitlines()
        if not fields or not fields[0].startswith("worktree "):
            continue
        path = Path(fields[0].removeprefix("worktree ")).resolve()
        records[path] = next((line.removeprefix("branch ") for line in fields[1:]
                              if line.startswith("branch ")), None)
    return records


def dispatch_primary(worktree: Path) -> Path:
    """The bound-branch primary that owns dispatch records for a task checkout."""
    worktree = worktree.resolve()
    if is_bound_branch(require_attached(worktree)):
        return worktree
    matches = [
        path.resolve()
        for path, branch in _registered_worktrees(worktree).items()
        if branch and is_bound_branch(branch.removeprefix("refs/heads/"))
    ]
    if len(matches) != 1:
        raise IsolationError(
            "dispatch records require exactly one primary worktree for the bound branch")
    return matches[0]


def _same_directory(path: Path, expected: os.stat_result) -> bool:
    try:
        current = path.lstat()
    except OSError:
        return False
    return stat.S_ISDIR(current.st_mode) and os.path.samestat(current, expected)


def _long_path(absolute: str) -> str:
    if absolute.startswith("\\\\?\\"):
        return absolute
    if absolute.startswith("\\\\"):
        return "\\\\?\\UNC\\" + absolute[2:]
    return "\\\\?\\" + absolute


def _is_link_like(status: os.stat_result) -> bool:
    """A symlink, or on Windows any name-surrogate reparse point such as a junction.

    Path.is_symlink() is false for a junction, which still redirects the
    path; the reparse name-surrogate bit covers junctions and symlinks on
    every supported Python (3.9+) without os.path.isjunction (3.12+). The
    same classification is used by guard_hook and detect_project.
    """
    return stat.S_ISLNK(status.st_mode) or bool(
        getattr(status, "st_reparse_tag", 0) & 0x20000000  # IO_REPARSE_TAG name surrogate
    )


def _tracked_symlinks(tree: Path, when: str) -> Set[str]:
    """Paths, relative to `tree`, that its index (and submodules') tracks as symlinks."""
    tracked_links: Set[str] = set()
    if os.path.lexists(os.path.join(tree, ".git")):
        listed = run_git(tree, "ls-files", "-s", "-z", "--recurse-submodules")
        if listed.returncode != 0:
            raise IsolationError(
                f"could not list tracked files in {tree} {when}: "
                + (listed.stderr or listed.stdout).strip())
        for record in listed.stdout.split("\0"):
            info, _, path = record.partition("\t")
            if info.startswith("120000 "):
                tracked_links.add(path)
    return tracked_links


def _unlink_link_like(tree: Path) -> None:
    """Unlink every link-like entry under a disposable tree before git removes it.

    `git worktree remove` on Git for Windows older than 2.54 recurses through
    NTFS junctions and deletes the target's contents (#462); untracked or
    gitignored junctions pass the cleanliness checks that guard removal.
    Unlinking each link — never traversing it — leaves git nothing to follow
    and keeps POSIX symlinks on the same single code path. A link that cannot
    be removed is a hard error: removal never proceeds with links present.
    A symlink git tracks as a symlink is left for git, which removes it as an
    index entry without traversing it; unlinking it would make a clean tree
    dirty. A junction, or a symlink replacing a tracked non-link, is unlinked.
    """
    remaining: List[str] = []
    tracked_links = _tracked_symlinks(tree, "before removal")

    def _unlink_one(entry: str) -> bool:
        try:
            os.unlink(entry)
            return True
        except OSError:
            try:
                os.rmdir(entry)  # an empty link-like dir on some platforms
                return True
            except OSError:
                remaining.append(entry)
                return False

    def _scan_failed(error: OSError) -> None:
        # A directory that cannot be scanned leaves an unaudited subtree, and
        # an incomplete sweep must never hand git a tree that may still hold
        # a junction (#462).
        raise IsolationError(f"could not scan {tree} before removal: {error}")

    root = Path(_long_path(os.path.abspath(tree))) if os.name == "nt" else tree

    def _spared(entry: str, status: os.stat_result) -> bool:
        return stat.S_ISLNK(status.st_mode) and (
            os.path.relpath(entry, root).replace(os.sep, "/") in tracked_links)
    for directory, dirnames, _files in os.walk(root, topdown=True, onerror=_scan_failed):
        for base in dirnames[:]:
            entry = os.path.join(directory, base)
            try:
                status = os.lstat(entry)
            except OSError as error:
                _scan_failed(error)
                return  # unreachable; _scan_failed raises
            if not _is_link_like(status):
                continue
            # Prune BEFORE unlinking: os.walk(followlinks=False) still
            # descends Windows junctions — they are directories, not
            # symlinks, at the stat level (CPython issue 88174) — so a
            # link whose unlink fails must already be out of the walk.
            dirnames.remove(base)
            if not _spared(entry, status):
                _unlink_one(entry)
        for name in _files:
            entry = os.path.join(directory, name)
            try:
                status = os.lstat(entry)
            except OSError as error:
                _scan_failed(error)
                return  # unreachable; _scan_failed raises
            if _is_link_like(status) and not _spared(entry, status):
                _unlink_one(entry)
    if remaining:
        raise IsolationError(
            "could not unlink link-like entries before removal: " + ", ".join(remaining))


def _force_rmtree(path: Path) -> None:
    """Delete a sidecar tree directly, tolerating read-only files and long paths."""
    def _writable(function, target, _error):
        os.chmod(target, stat.S_IWRITE)
        function(target)

    # The \\?\ prefix sidesteps Windows MAX_PATH on deep sidecar trees.
    target = Path(_long_path(os.path.abspath(path))) if os.name == "nt" else path
    try:
        shutil.rmtree(target, onerror=_writable)
    except OSError as error:
        raise IsolationError(f"could not delete {path}: {error}") from error


def _remove_worktree(primary: Path, destination: Path, force: bool) -> None:
    """Recover failed folder deletion without pruning other worktrees."""
    original = destination.lstat() if destination.is_dir() else None
    if original:
        _unlink_link_like(destination)  # never let Git traverse a junction (#462)

    def remove(*flags: str) -> str:
        result = run_git(primary, "worktree", "remove", *flags, str(destination))
        return (result.stderr or result.stdout).strip() if result.returncode else ""

    def require_clean() -> None:
        status = run_git(destination, "status", "--porcelain", "--untracked-files=all")
        if status.returncode or status.stdout.strip():
            raise IsolationError(detail)

    detail = remove("--force") if force else remove()
    if not force and detail == "fatal: working trees containing submodules cannot be moved or removed":
        require_clean()
        run_git(destination, "submodule", "deinit", "--all", "--force")
        detail = remove("--force")
    # Git can unregister the checkout even when it fails to delete the directory.
    # Match the operation, never a translated OS error or words in a filename.
    if original and _same_directory(destination, original) and re.search("^error: failed to delete '", detail, re.M):
        if not force:
            require_clean()
        _force_rmtree(destination)
        detail = remove("--force")
    if os.path.lexists(destination) or destination.resolve() in _registered_worktrees(primary):
        if _permission_refused(detail):
            raise IsolationError(_worktree_refusal(primary, "removal", detail,
                                                    _worktree_leftovers(primary, destination)))
        raise IsolationError(detail or "git worktree remove failed")


def _cleanup_reserved_worktree(
    primary: Path,
    branch: str,
    destination: Path,
    base: str,
    reserved_directory: os.stat_result,
) -> None:
    ref = f"refs/heads/{branch}"
    records = _registered_worktrees(primary)
    registered = records.get(destination.resolve())
    if registered == ref and _same_directory(destination, reserved_directory):
        if destination.is_dir():
            _unlink_link_like(destination)
        run_git(primary, "worktree", "remove", "--force", str(destination))
        records = _registered_worktrees(primary)
    elif registered is None and _same_directory(destination, reserved_directory):
        try:
            destination.rmdir()
        except OSError:
            pass
    if ref not in records.values():
        run_git(primary, "update-ref", "-d", ref, base)


def create_named_worktree(
    primary: Path, branch: str, destination: Path, base: str, bound: Optional[str] = None,
    *, checkout: bool = True, created: Optional[List[Path]] = None,
) -> None:
    # A member names its bound branch; the member team's checkout is never on it.
    bound = bound or require_bound(primary)
    if branch == bound:
        raise IsolationError(
            f"refusing to check out the bound branch {bound} in a second worktree"
        )
    if os.path.lexists(destination):
        raise IsolationError(f"worktree path already exists: {destination}." + RETIRE_HINT)
    _common.make_in_folder(destination.parent)
    ref = f"refs/heads/{branch}"
    # A signal can arrive between branch reservation and worktree registration.
    log = () if checkout else ("--create-reflog", "-m", f"gsd-path probe {destination}")
    reserved = run_git(primary, "update-ref", *log, ref, base, NULL_SHA)
    if reserved.returncode != 0:
        detail = (reserved.stderr or reserved.stdout).strip()
        if not checkout or _permission_refused(detail):
            raise IsolationError(detail)
        raise IsolationError(f"branch already exists: {branch}")
    try:
        _common.make_in_folder(destination.parent, destination.mkdir, created if created is not None else [])
    except FileExistsError as error:
        run_git(primary, "update-ref", "-d", ref, base)
        raise IsolationError(f"worktree path already exists: {destination}." + RETIRE_HINT) from error
    except OSError as error:
        run_git(primary, "update-ref", "-d", ref, base)
        raise IsolationError(f"cannot reserve worktree path {destination}: {error}") from error
    reserved_directory = destination.lstat()
    result = run_git(
        primary,
        "worktree",
        "add",
        *(() if checkout else ("--no-checkout",)),
        str(destination),
        branch,
    )
    if result.returncode != 0:
        _cleanup_reserved_worktree(
            primary, branch, destination, base, reserved_directory
        )
        detail = (result.stderr or result.stdout).strip() or "git worktree add failed"
        raise IsolationError(detail)
    current = git_output(destination, "branch", "--show-current")
    if current != branch:
        _cleanup_reserved_worktree(
            primary, branch, destination, base, reserved_directory
        )
        raise IsolationError(
            f"worktree HEAD is not {branch} (got {current or 'detached'})"
        )
    if git_output(destination, "rev-parse", "HEAD") != base:
        _cleanup_reserved_worktree(
            primary, branch, destination, base, reserved_directory
        )
        raise IsolationError("new worktree is not at the recorded base")


WORKTREE_PROBE_PREFIX = "probe-"
_PERMISSION_MARKERS = ("operation not permitted", "permission denied", "read-only file system")


def claude_code_version() -> Optional[str]:
    """The installed Claude Code version, or None when it cannot be read."""
    executable = shutil.which("claude")
    if executable is None:
        return None
    try:
        completed = subprocess.run(
            (executable, "--version"), capture_output=True, encoding="utf-8",
            errors="replace", timeout=10, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    match = re.search(r"\d+\.\d+\.\d+", completed.stdout or "")
    return match.group(0) if completed.returncode == 0 and match else None


def _permission_refused(detail: str) -> bool:
    return any(marker in detail.lower() for marker in (*_PERMISSION_MARKERS, "access is denied"))


def _remove_empty_probe(primary: Path, path: Path) -> None:
    if path.exists() and (_is_link_like(path.lstat()) or any(f.name != ".git" for f in path.iterdir())):
        raise IsolationError(f"unexpected files in {path}")
    git_output(primary, "worktree", "remove", "--force", str(path))


def _clean_empty_probes(primary: Path, parent: Path) -> None:
    """A dead check never gates a new one. Reclaim only our empty reservation."""
    refs = git_output(primary, "for-each-ref", "--format=%(refname) %(objectname)",
                      f"refs/heads/{VERIFY_BRANCH_PREFIX}{WORKTREE_PROBE_PREFIX}*")
    if not refs:
        return
    registry = common_git_dir(primary) / "worktrees"
    records = _registered_worktrees(primary)
    for line in refs.splitlines():
        ref, tip = line.split()
        path = parent / ref.rsplit("/", 1)[-1]
        match = re.fullmatch(r"probe-([0-9]{1,9})-[0-9a-f]{8}", path.name)
        if not match or (int(match[1]) != os.getpid() and _common.process_alive(int(match[1]))):
            continue
        with contextlib.suppress(OSError, IsolationError):
            log = git_output(primary, "reflog", "show", "-1", "--format=%gs", ref)
            owned = log == f"gsd-path probe {path}"
            if path in records:
                entry = registry / path.name
                if hasattr(os, "getuid") and entry.stat().st_uid != os.getuid():
                    continue
                # Older probes had no reflog message. Require the matching
                # registration and absence of a checkout index in that case.
                if not owned and (log or records[path] != ref):
                    continue
                if records[path] not in (None, ref) or (entry / "index").exists():
                    continue
                _remove_empty_probe(primary, path)
            elif owned and ref not in records.values():
                if path.exists():
                    path.rmdir()  # interrupted before add, only if still empty
            else:
                continue
            if owned:
                git_output(primary, "update-ref", "-d", ref, tip)
            else:
                run_git(primary, "branch", "-d", ref.removeprefix("refs/heads/"))


def _worktree_leftovers(primary: Path, destination: Optional[Path] = None) -> List[str]:
    """Describe remaining checkouts only when the current operation failed."""
    registry = common_git_dir(primary) / "worktrees"
    leftovers = []
    records = _registered_worktrees(primary)
    for path, ref in records.items():
        if path != destination and not path.name.startswith(WORKTREE_PROBE_PREFIX):
            if path.exists() or not (ref or "").startswith(("refs/heads/gsd-path-task/", "refs/heads/gsd-path-verify/")):
                continue
        folder = "present" if os.path.lexists(path) else "missing"
        leftovers.append(f"folder {path} ({folder}), registry {registry / path.name}, "
                         f"worktree {path}, branch {ref or 'detached'}")
    if destination and destination not in records and os.path.lexists(destination):
        leftovers.append(f"folder {destination} (present, unregistered)")
    refs = git_output(primary, "for-each-ref", "--format=%(refname)",
                      "refs/heads/gsd-path-verify/", "refs/heads/gsd-path-task/")
    registered = set(records.values())
    leftovers.extend(f"branch {ref} (unregistered)" for ref in refs.splitlines() if ref not in registered)
    return leftovers


def _worktree_refusal(primary: Path, stage: str, detail: str, leftovers: Sequence[str],
                      registry: Optional[Path] = None) -> str:
    registry = registry or common_git_dir(primary) / "worktrees"
    lines = [f"worktree {stage} was refused: {detail}", f"Repository: {primary}. Git records checkouts in {registry}."]
    normalized = detail.replace("\\", "/").lower()
    full = "no space left" in normalized or "disk full" in normalized or "[errno 28]" in normalized
    if full:
        lines.append("The disk is full. Free space and retry the same command.")
    elif _permission_refused(detail) and (registry.as_posix().lower() in normalized or ".git/worktrees" in normalized):
        lines.append(
            f"Likely cause: a sandbox that refuses writes under {registry}. The Claude Code sandbox from 2.1.325"
            " can protect this directory even with allowWrite. Host-created worktrees do not grant Path access."
        )
        version = claude_code_version()
        lines.append(f"Installed Claude Code: {version or 'unknown (could not run claude --version)'}.")
        lines.append("Workaround: pin Claude Code below 2.1.325 (2.1.322 was reported to work) and turn off"
                     " its auto-update for this milestone, if your policy permits.")
    else:
        lines.append("Check write access to the checkout folder. For a new workspace, set "
                     "GSD_PATH_WORKTREE_ROOT to a writable directory outside the repository.")
    if leftovers:
        lines.append("Left in place: " + "; ".join(leftovers))
    if not full:
        lines.append("Retry the same command after restoring access or in an approved terminal with access.")
    return "\n".join(lines)


def probe_worktree(primary: Path, kind: str = "verify", coordinator: Optional[Path] = None, *,
                   unchanged: str = "The build is unchanged. No task was dispatched.") -> Dict[str, object]:
    """Exercise Git's real registry and managed root without checking out product files or pinning placement."""
    primary = require_directory(primary, "primary worktree")
    if worktree_root(primary) != primary:
        raise IsolationError(f"primary is not its Git root: {primary}")

    base = current_sha(primary)
    name = f"{WORKTREE_PROBE_PREFIX}{os.getpid()}-{os.urandom(4).hex()}"
    branch = verify_branch_name(name)
    ref = f"refs/heads/{branch}"
    destination = (sidecar_root(coordinator, "verify", "project-verify").parent / name
                   if coordinator else sidecar_root(primary, kind, name))
    created_parents = []
    parent = destination.parent
    while not parent.exists():
        created_parents.append(parent)
        parent = parent.parent
    stage = "creation"
    try:
        with contextlib.suppress(OSError, IsolationError):
            _clean_empty_probes(primary, destination.parent)
        bound = git_output(primary, "branch", "--show-current") or "HEAD"
        create_named_worktree(primary, branch, destination, base, bound, checkout=False, created=created_parents)
        stage = "removal"
        # One attempt only. The general sidecar remover has fallbacks for populated trees.
        _remove_empty_probe(primary, destination)
        if os.path.lexists(destination) or destination.resolve() in _registered_worktrees(primary):
            raise IsolationError("git worktree remove left the probe behind")
        git_output(primary, "update-ref", "-d", ref, base)
    except (IsolationError, OSError) as error:
        leftovers = _worktree_leftovers(primary, destination)
        message = _worktree_refusal(primary, stage, str(error), leftovers)
        return {"status": "refused", "stage": stage, "detail": str(error), "leftovers": leftovers,
                "message": f"{unchanged}\n{message}"}
    finally:
        for directory in created_parents:
            with contextlib.suppress(OSError):
                directory.rmdir()
    return {"status": "ok", "worktree": str(destination), "branch": branch}


def member_bound_exists(primary: Path, member: str, checkout: Path) -> bool:
    if __package__:
        from . import members
    else:
        import members
    if not (primary / members.LOCK_PATH).is_file():
        return False
    _, _, entry = _member_context(primary, member)
    return f"refs/heads/{entry['branch']}" in _registered_worktrees(checkout).values()


def task_placements(primary: Path, member: Optional[str], round_size: int):
    if member:
        checkout, _ = member_checkout(primary, member)
        placements = [(checkout, "task")]
        if not member_bound_exists(primary, member, checkout):
            placements.append((checkout, "bound"))
        return placements
    return [(primary, "verify"), (primary, "task")] if round_size > 1 else [(primary, "verify")]


def final_worktree_repos(primary: Path) -> Iterator[Path]:
    yield primary
    try:
        import members
    except ImportError:  # package import used by tests
        from scripts import members
    lock = primary / members.LOCK_PATH
    try:
        entries = json.loads(lock.read_text(encoding="utf-8"))["members"] if lock.is_file() else []
        for item in entries:
            yield member_checkout(primary, item["name"])[0]
    except (members.MembersError, OSError, ValueError, KeyError, TypeError) as error:
        raise IsolationError(f"cannot resolve members for worktree probe: {error}") from error


def isolate_task(
    primary: Path,
    base: str,
    task_id: str,
    round_size: int,
) -> Dict[str, object]:
    primary = require_directory(primary, "primary worktree")
    if worktree_root(primary) != primary:
        raise IsolationError(f"primary is not its Git root: {primary}")
    bound = require_bound(primary)
    resolved_base = require_commit(primary, require_full_sha(base))
    validate_task_id(task_id)
    if round_size < 1:
        raise IsolationError("round-size must be >= 1")
    if current_sha(primary) != resolved_base:
        raise IsolationError("task isolation requires primary HEAD to equal the recorded base")
    dirty = uncommitted_paths(primary)
    if dirty:
        raise IsolationError(
            "task isolation requires a clean primary worktree: "
            + ", ".join(sorted(dirty))
        )
    if round_size == 1:
        return {
            "base": resolved_base,
            "bound_branch": bound,
            "detached": False,
            "kind": "task",
            "mode": "serial",
            "task_branch": None,
            "worktree": str(primary),
        }
    branch = task_branch_name(task_id)
    destination = sidecar_root(primary, "task", task_id, pin=True)
    create_named_worktree(primary, branch, destination, resolved_base)
    return {
        "base": resolved_base,
        "bound_branch": bound,
        "detached": False,
        "kind": "task",
        "mode": "parallel",
        "task_branch": branch,
        "worktree": str(destination),
    }


def _member_context(
    coordinator: Path, member: str, lock_at: Optional[str] = None
) -> Tuple[Path, str, Dict[str, str]]:
    """The checkout, coordinator project, and lock entry of a locked, verified member."""
    try:
        import members
    except ImportError:  # pragma: no cover - package import used by tests
        from scripts import members
    coordinator = require_directory(coordinator, "coordinator")
    if lock_at is None:
        lock = coordinator / members.LOCK_PATH
        entries = json.loads(lock.read_text(encoding="utf-8"))["members"] if lock.is_file() else []
    else:
        shown = run_git(coordinator, "show", f"{lock_at}:{members.LOCK_PATH}")
        if shown.returncode != 0:
            raise IsolationError(f"member lock is missing at {lock_at}: {members.LOCK_PATH}")
        entries = json.loads(shown.stdout)["members"]
    entry = next((item for item in entries if item["name"] == member), None)
    if entry is None:
        raise IsolationError(f"member {member} is not locked for this build because no task named it at build start")
    checkout, project = member_checkout(coordinator, member)
    return checkout, project, entry


def member_checkout(coordinator: Path, member: str) -> Tuple[Path, str]:
    """A MEMBERS.md member's checkout and coordinator project, after checking its marker."""
    try:
        import members
    except ImportError:  # pragma: no cover - package import used by tests
        from scripts import members
    coordinator = require_directory(coordinator, "coordinator")
    repair = f"run members.py repair --repo {coordinator}"
    try:
        listed = {item["name"]: item for item in members.read_members(coordinator)}
        if member not in listed:
            raise IsolationError(f"member {member} is not in MEMBERS.md; {repair}")
        checkout = Path(listed[member]["checkout"]).resolve()
        role = members.member_role(checkout)
    except members.MembersError as error:
        raise IsolationError(f"{error}; {repair}") from error
    if role is None or role["coordinator"] != coordinator or role["name"] != member:
        raise IsolationError(f"member marker for {member} is missing or stale; {repair}")
    return checkout, str(role["project"])


def member_default_branch(coordinator: Path, member: str) -> str:
    """The default branch that MEMBERS.md records for a member; a row without it means main."""
    try:
        import members
    except ImportError:  # pragma: no cover - package import used by tests
        from scripts import members
    try:
        return members.member_default_branch(require_directory(coordinator, "coordinator"), member)
    except members.MembersError as error:
        raise IsolationError(str(error)) from error


def member_bound_checkout(coordinator: Path, member: str) -> Dict[str, object]:
    """Path's own checkout of a locked member's bound branch, outside the team's checkout."""
    checkout, _, entry = _member_context(coordinator, member)
    branch = entry["branch"]
    destination = sidecar_root(checkout, "bound", branch.removeprefix("gsd-path/"), pin=True)
    holders = [path for path, ref in _registered_worktrees(checkout).items() if ref == f"refs/heads/{branch}"]
    if holders and holders != [destination.resolve()]:
        raise IsolationError(f"{branch} is checked out outside Path's workspace: {holders[0]}")
    if holders:
        root = run_git(destination, "rev-parse", "--show-toplevel")
        common = run_git(destination, "rev-parse", "--path-format=absolute", "--git-common-dir")
        head = run_git(destination, "symbolic-ref", "-q", "HEAD")
        if (root.returncode != 0 or Path(root.stdout.strip()).resolve() != destination.resolve()
                or common.returncode != 0 or Path(common.stdout.strip()).resolve() != common_git_dir(checkout)
                or head.returncode != 0 or head.stdout.strip() != f"refs/heads/{branch}"):
            raise IsolationError(f"bound checkout is missing or invalid: {destination}")
    if not holders:
        if os.path.lexists(destination):
            raise IsolationError(f"worktree path already exists: {destination}." + RETIRE_HINT)
        destination.parent.mkdir(parents=True, exist_ok=True)
        added = run_git(checkout, "worktree", "add", str(destination), branch)
        if added.returncode != 0:
            raise IsolationError((added.stderr or added.stdout).strip() or "git worktree add failed")
    return {"branch": branch, "checkout": str(destination.resolve()), "member": member}


def _member_prepare_command(coordinator: Path, member: str) -> Optional[str]:
    """The member's declared Prepare command from MEMBERS.md, if any (#463)."""
    try:
        import members
    except ImportError:  # pragma: no cover - package import used by tests
        from scripts import members
    try:
        rows = members.read_members(coordinator)
    except members.MembersError as error:
        raise IsolationError(str(error)) from error
    for row in rows:
        if row["name"] == member:
            return row.get("prepare") or None
    return None


def _refuse_link_like(tree: Path) -> None:
    """Refuse an isolate that provisioning left link-like entries in (#463).

    Prepare must copy, never link: a link into the primary checkout would let
    the isolate read and mutate shared inputs, and retirement would silently
    defuse it (#462). Checked at handout, after the command exits zero. A
    symlink the member repo tracks as a symlink is checked-out content, not
    provisioning, and is spared; a junction, or a symlink replacing a tracked
    non-link, is refused.
    """
    found: List[str] = []
    tracked_links = _tracked_symlinks(tree, "after Prepare")
    root = Path(_long_path(os.path.abspath(tree))) if os.name == "nt" else tree

    def _scan_failed(error: OSError) -> None:
        raise IsolationError(f"could not scan {tree} after Prepare: {error}")

    def _refused(entry: str, status: os.stat_result) -> bool:
        return _is_link_like(status) and not (stat.S_ISLNK(status.st_mode) and (
            os.path.relpath(entry, root).replace(os.sep, "/") in tracked_links))

    for directory, dirnames, files in os.walk(root, topdown=True, onerror=_scan_failed):
        for base in dirnames[:]:
            entry = os.path.join(directory, base)
            try:
                status = os.lstat(entry)
            except OSError as error:
                _scan_failed(error)
                return
            if _is_link_like(status):
                dirnames.remove(base)  # never descend a link
                if _refused(entry, status):
                    found.append(entry)
        for name in files:
            entry = os.path.join(directory, name)
            try:
                status = os.lstat(entry)
            except OSError as error:
                _scan_failed(error)
                return
            if _refused(entry, status):
                found.append(entry)
    if found:
        raise IsolationError(
            "member Prepare left link-like entries; provisioning must copy, "
            "never link: " + ", ".join(found))


def run_member_prepare(coordinator: Path, member: str, sidecar: Path) -> Optional[Dict[str, object]]:
    """Run the member's declared Prepare command inside a fresh isolate (#463).

    A bare member worktree lacks uninitialized submodules and gitignored build
    inputs; the committed MEMBERS.md `Prepare:` command provisions them before
    any Verify runs. The command runs with the isolate as cwd, through the
    same bash argv Verify uses (host-neutral, and a script file on Windows);
    a non-zero exit is a loud IsolationError carrying the output so the
    attempt fails before a Verify burns time against a half-provisioned
    tree. Provisioning must copy, never link, outside the isolate (#462) —
    retirement defuses links, and a link would let the isolate mutate shared
    inputs. Retained isolates keep their provisioning (#461): this runs only
    where a fresh isolate is created.
    """
    command = _member_prepare_command(coordinator, member)
    if command is None:
        return None
    completed = subprocess.run(
        _common.bash_argv(command), cwd=sidecar,
        capture_output=True, encoding="utf-8", errors="replace",
    )
    receipt = {
        "command": command,
        "exit_code": completed.returncode,
        "stdout": completed.stdout,
        "stderr": completed.stderr,
    }
    if completed.returncode != 0:
        raise IsolationError(
            f"member {member} Prepare failed in {sidecar}: "
            f"{completed.stderr.strip() or completed.stdout.strip() or completed.returncode}"
        )
    _refuse_link_like(sidecar)
    return receipt


def isolate_member_task(coordinator: Path, member: str, task_id: str) -> Dict[str, object]:
    """Member tasks always run in a sidecar at the member bound branch tip."""
    validate_task_id(task_id)
    # Publish the task branch at the selected base before a merge can pass its overlap check.
    with _member_landing_lock(coordinator):
        bound = member_bound_checkout(coordinator, member)
        bound_checkout = Path(bound["checkout"])
        dirty = uncommitted_paths(bound_checkout)
        if dirty:
            raise IsolationError(
                "member task isolation requires a clean member bound checkout: " + ", ".join(sorted(dirty))
            )
        checkout, project, _ = _member_context(coordinator, member)
        member_base = current_sha(bound_checkout)
        name = f"{project}-{task_id}"
        branch = f"{TASK_BRANCH_PREFIX}{name}"
        destination = sidecar_root(checkout, "task", name, pin=True)
        create_named_worktree(checkout, branch, destination, member_base, bound=str(bound["branch"]))
    try:
        prepared = run_member_prepare(coordinator, member, destination)
    except BaseException as error:
        # A fresh tree with a failed Prepare has nothing to land; retire it so
        # the retry starts clean instead of refusing on the existing path.
        try:
            _remove_worktree(checkout, destination, force=True)
            run_git(checkout, "update-ref", "-d", f"refs/heads/{branch}", member_base)
        except IsolationError as cleanup_error:
            raise IsolationError(
                f"{error}; retiring the fresh isolate also failed: {cleanup_error}") from error
        finally:
            release_workspace_quietly(checkout)
        raise
    return {
        "prepare": prepared,
        "bound_branch": bound["branch"],
        "bound_checkout": bound["checkout"],
        "kind": "task",
        "member": member,
        "member_base": member_base,
        "mode": "member",
        "task_branch": branch,
        "worktree": str(destination),
    }


def _rejected_member_attempt_error(
    coordinator: Path, member: str, task_id: str, task_file: Optional[str], sidecar: Path
) -> tuple[Optional[str], Optional[str]]:
    """A forced retire discards a rejected attempt only after the parent kept its evidence.

    Returns (refusal, copy_rejected); an invalid live copy holds no trusted Log delta,
    so the parent's own rejection record stands in for it.
    """
    if not task_file:
        return "forced member task retirement requires --task-file", None
    task_file = relative_posix(task_file)
    shown = run_git(coordinator, "show", f"HEAD:{task_file}")
    fields, error = task_frontmatter(shown.stdout) if shown.returncode == 0 else (None, "task file is not committed")
    if error or fields is None:
        return error or "unreadable task file", None
    if str(fields.get("id")) != task_id or fields.get("repo") != member:
        return f"{task_file} does not own member task {task_id} in {member}", None
    # A member task never leaves pending in the coordinator until its landing record.
    if fields.get("status") != "pending":
        return "forced member task retirement requires the coordinator task at pending", None
    if os.path.lexists(_member_journal_path(coordinator, task_id)):
        return "member task has a landing journal; recover it instead", None
    if sidecar.is_dir():
        copy = _safe_member_task_copy(sidecar, task_file)
        if copy.is_file():
            try:
                text = copy.read_text(encoding="utf-8")
                base = str((task_frontmatter(text)[0] or {}).get("base", ""))
                contract = git_text(coordinator, "show", f"{require_full_sha(base)}:{task_file}")
                delta = member_log_delta(contract, text).strip()
            except (IsolationError, UnicodeDecodeError) as copy_error:
                return None, str(copy_error)
            if delta and delta not in _normalize_newlines(shown.stdout):
                return ("copy the rejected attempt's Log delta into the coordinator task file "
                        "and checkpoint it before forced retirement"), None
    return None, None


def retire_member_task(
    coordinator: Path, member: str, task_id: str, force: bool = False, task_file: Optional[str] = None
) -> Optional[str]:
    """Remove an unused member task sidecar; landed work needs the landing proof.

    `force` discards a rejected (dirty) attempt so a retry starts from a fresh sidecar,
    and returns why its live task copy was rejected, if it was.
    """
    checkout, project, entry = _member_context(coordinator, member)
    name = f"{project}-{validate_task_id(task_id)}"
    ref = f"refs/heads/{TASK_BRANCH_PREFIX}{name}"
    tip = run_git(checkout, "rev-parse", "--verify", "--quiet", ref)
    # Landed commits arrive on the bound branch by cherry-pick, so compare patches.
    cherry = run_git(checkout, "cherry", f"refs/heads/{entry['branch']}", ref) if tip.returncode == 0 else None
    if cherry is not None and (cherry.returncode != 0 or any(
            not line.startswith("- ") for line in cherry.stdout.splitlines())):
        raise IsolationError(f"member task branch {ref} has unlanded commits")
    destination = sidecar_root(checkout, "task", name)
    copy_rejected = None
    if force and task_file:
        rejected, copy_rejected = _rejected_member_attempt_error(coordinator, member, task_id, task_file, destination)
        if rejected:
            raise IsolationError(rejected)
    registered = _registered_worktrees(checkout)
    if destination.resolve() in registered:
        if registered[destination.resolve()] != ref:
            raise IsolationError(f"member task sidecar is on another branch: {destination}")
        try:
            _remove_worktree(checkout, destination, force)
        except IsolationError as error:
            raise RemovalError(str(error)) from error
    authorization = run_git(checkout, "update-ref", "-d", member_task_authorization_ref(project, task_id))
    if authorization.returncode != 0:
        raise IsolationError((authorization.stderr or authorization.stdout).strip() or "git update-ref failed")
    if tip.returncode == 0:
        deleted = run_git(checkout, "update-ref", "-d", ref, tip.stdout.strip())
        if deleted.returncode != 0:
            raise IsolationError((deleted.stderr or deleted.stdout).strip() or "git update-ref failed")
    release_workspace_quietly(checkout)
    return copy_rejected


MEMBER_LANDING_DIR = ("gsd-path", "member-landings")
# A running member task's live task file sits in its member sidecar, untracked
# and excluded, so the coordinator stays clean while member work runs.
MEMBER_TASK_COPY_DIR = ".gsd-path-coordinator"
MEMBER_IMMUTABLE_FIELDS = ("id", "title", "repo", "files", "deps", "wave")
MEMBER_ACTIVATION_FIELDS = {"status", "agent", "base", "member_base", "worktree", "task_branch"}


def _member_hook_configs(coordinator: Path) -> Dict[str, str]:
    """Host configs for a member sidecar that call the coordinator guard by absolute path.

    Only hosts whose managed config is installed in the coordinator get one; inside
    a member sidecar the Git top level and project dir name the member, not the
    coordinator, so the installed relative commands would miss the guard.
    """
    guard = coordinator / ".gsd-path" / "guard_hook.py"
    command = f"{shlex.quote(sys.executable)} {shlex.quote(str(guard))}"
    windows_interpreter = sys.executable.replace("'", "''")
    windows_guard = str(guard).replace("'", "''")
    command_windows = ("powershell.exe -NoProfile -NonInteractive -Command "
                       f'"& \'{windows_interpreter}\' \'{windows_guard}\'"')
    formats = {
        ".claude/settings.json": {"hooks": {"PreToolUse": [
            {"matcher": ".*", "hooks": [{"type": "command", "command": command}]}]}},
        ".codex/hooks.json": {"hooks": {"PreToolUse": [
            {"matcher": ".*", "hooks": [{"type": "command", "command": command,
                                            "commandWindows": command_windows}]}]}},
        ".cursor/hooks.json": {"version": 1, "hooks": {"preToolUse": [
            {"command": command, "matcher": ".*", "failClosed": True}]}},
    }
    configs = {}
    for relative, content in formats.items():
        installed = coordinator / relative
        if installed.is_file() and not installed.is_symlink() and "guard_hook.py" in installed.read_text(encoding="utf-8"):
            configs[relative] = json.dumps(content, indent=2) + "\n"
    return configs


def _check_member_hook_collisions(configs: Dict[str, str], sidecar: Path) -> None:
    for relative, content in configs.items():
        # A member's own config (tracked or local) would run instead of the guard; never replace it.
        target = sidecar / relative
        if target.parent.is_symlink() or target.is_symlink() or (
                target.exists() and target.read_bytes() != content.encode("utf-8")):
            raise IsolationError(f"member sidecar already has its own {relative}; its host would run "
                                 "without the coordinator guard")


def _write_member_hook_configs(coordinator: Path, checkout: Path, sidecar: Path) -> None:
    configs = _member_hook_configs(coordinator)
    _check_member_hook_collisions(configs, sidecar)
    exclude = common_git_dir(checkout) / "info" / "exclude"
    existing = exclude.read_text(encoding="utf-8") if exclude.is_file() else ""
    missing = [f"/{relative}" for relative in configs if f"/{relative}" not in existing.splitlines()]
    if missing:
        exclude.parent.mkdir(parents=True, exist_ok=True)
        prefix = existing + ("" if not existing or existing.endswith("\n") else "\n")
        _common.atomic_write(exclude, prefix + "\n".join(missing) + "\n")
    for relative, content in configs.items():
        target = sidecar / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        _common.atomic_write(target, content)


def ensure_member_hooks(coordinator: Path, member: str, task_id: str) -> None:
    checkout, project, _ = _member_context(coordinator, member)
    sidecar = sidecar_root(checkout, "task", f"{project}-{validate_task_id(task_id)}")
    branch = f"{TASK_BRANCH_PREFIX}{project}-{task_id}"
    if require_attached(sidecar) != branch:
        raise IsolationError(f"member task sidecar is not on its task branch: {sidecar}")
    _write_member_hook_configs(coordinator, checkout, sidecar)


def member_task_copy(sidecar: Path, task_file: str) -> Path:
    return sidecar / MEMBER_TASK_COPY_DIR / relative_posix(task_file)


def _safe_member_task_copy(sidecar: Path, task_file: str) -> Path:
    copy = member_task_copy(sidecar, task_file)
    if git_output(sidecar, "ls-files", "--", MEMBER_TASK_COPY_DIR):
        raise IsolationError("member task copy directory is tracked")
    parent = sidecar
    for part in (MEMBER_TASK_COPY_DIR, *PurePosixPath(task_file).parts[:-1]):
        parent = parent / part
        if os.path.lexists(parent) and (parent.is_symlink() or not parent.is_dir()):
            raise IsolationError(f"member task copy parent is not a real directory: {parent}")
        try:
            parent.resolve().relative_to(sidecar.resolve())
        except ValueError as error:
            raise IsolationError(f"member task copy parent escapes the sidecar: {parent}") from error
    if os.path.lexists(copy) and (copy.is_symlink() or not copy.is_file()):
        raise IsolationError(f"member task copy is not a regular file: {copy}")
    return copy


def member_task_authorization_ref(project: str, task_id: str) -> str:
    return f"{TASK_AUTHORIZATION_PREFIX}{project}-{validate_task_id(task_id)}"


def _activated_member_text(
    contract: str, task_id: str, agent: str, base: str, sidecar: Path, branch: str, member_base: str
) -> str:
    activated = _activated_task_text(contract, task_id, agent, base, sidecar, branch)
    head, body = split_frontmatter(activated)
    head = [line for line in head if not line.startswith("member_base:")]
    head.insert(next(i for i, line in enumerate(head) if line.startswith("base:")) + 1,
                f"member_base: {member_base}")
    return "---\n" + "\n".join(head) + "\n---\n" + body


def activate_member_task(
    coordinator: Path, member: str, task_id: str, agent: str, task_file: str, base: str
) -> Dict[str, object]:
    """Write the live task copy into the member sidecar and authorize its member base."""
    coordinator = require_directory(coordinator, "coordinator")
    if not agent or agent == "null" or "\n" in agent:
        raise IsolationError("task activation requires an assigned agent")
    task_file = relative_posix(task_file)
    if not task_file.startswith(".project/tasks/"):
        raise IsolationError("task activation file must stay under .project/tasks/")
    checkout, project, entry = _member_context(coordinator, member)
    sidecar = sidecar_root(checkout, "task", f"{project}-{validate_task_id(task_id)}")
    branch = f"{TASK_BRANCH_PREFIX}{project}-{task_id}"
    if require_attached(sidecar) != branch:
        raise IsolationError(f"member task sidecar is not on its task branch: {sidecar}")
    member_base = current_sha(sidecar)
    if run_git(checkout, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}").stdout.strip() != member_base \
            or run_git(checkout, "merge-base", "--is-ancestor", member_base,
                       f"refs/heads/{entry['branch']}").returncode != 0:
        raise IsolationError("member task activation requires the sidecar at its member base")
    _check_member_hook_collisions(_member_hook_configs(coordinator), sidecar)
    if uncommitted_paths(sidecar):
        raise IsolationError("member task activation requires a clean member sidecar")
    resolved_base = require_commit(coordinator, require_full_sha(base))
    _member_contract(coordinator, resolved_base, task_file, member)
    contract = git_text(coordinator, "show", f"{resolved_base}:{task_file}")
    activated = _activated_member_text(contract, task_id, agent, resolved_base, sidecar, branch, member_base)
    copy = _safe_member_task_copy(sidecar, task_file)
    _write_member_hook_configs(coordinator, checkout, sidecar)
    exclude = common_git_dir(checkout) / "info" / "exclude"
    rule = f"/{MEMBER_TASK_COPY_DIR}/"
    existing = exclude.read_text(encoding="utf-8") if exclude.is_file() else ""
    if rule not in existing.splitlines():
        exclude.parent.mkdir(parents=True, exist_ok=True)
        _common.atomic_write(exclude, existing + ("" if not existing or existing.endswith("\n") else "\n") + rule + "\n")
    if copy.is_file() and copy.read_text(encoding="utf-8") != activated:
        current, _ = task_frontmatter(copy.read_text(encoding="utf-8"))
        if (not current or current.get("agent") != agent or current.get("base") != resolved_base
                or current.get("member_base") != member_base):
            raise IsolationError(f"member task is already active with another agent or base: {copy}")
    elif not copy.is_file():
        copy.parent.mkdir(parents=True, exist_ok=True)
        _common.atomic_write(copy, activated)
    # Pin the sibling preflight inputs (#484): the coder's role requires the
    # Interface-contract-sharing sibling task files; a member sidecar receives
    # them from the immutable coordinator base beside the live task copy.
    for sibling_file in _member_sibling_contract_files(coordinator, resolved_base, task_file):
        sibling_copy = _safe_member_task_copy(sidecar, sibling_file)
        sibling_copy.parent.mkdir(parents=True, exist_ok=True)
        _common.atomic_write(
            sibling_copy, git_text(coordinator, "show", f"{resolved_base}:{sibling_file}")
        )
    ref = member_task_authorization_ref(project, task_id)
    created = run_git(checkout, "update-ref", ref, member_base, "0" * 40)
    if created.returncode != 0 and run_git(checkout, "rev-parse", "--verify", "--quiet", ref).stdout.strip() != member_base:
        raise IsolationError("could not record member task authorization")
    result = {"agent": agent, "base": resolved_base, "copy": str(copy), "member": member,
            "member_base": member_base, "status": "in-progress", "task_branch": branch,
            "task_file": task_file, "worktree": str(sidecar)}
    _write_native_member_dispatch_record(coordinator, result)
    return result


def reauthorize_member_task(coordinator: Path, member: str, task_id: str) -> Dict[str, object]:
    """Re-arm the member task authorization a failed finish cleared (#461).

    A failed finish clears the authorization ref so that attempt cannot land.
    When the failure was environmental, the sidecar still stands at the same
    member base with the same live copy, and this explicit command re-records
    the authorization at that base so a rerunning finish can land without a
    full re-isolate. The copy is coder-writable, so every binding comes from
    orchestrator-owned records instead: the dispatch ledger's native member
    activation names the agent, base, member base, task file, and branch the
    live copy must still match, the coordinator task must still be pending,
    the contract at the recorded base must be unchanged with an append-only
    Log, the member base must stand unchanged and unlanded, and no member
    landing journal may be pending. Nothing inside the failed attempt's own
    machinery invokes this; it is an owner decision, under the driver lock.
    """
    coordinator = require_directory(coordinator, "coordinator")
    try:
        if __package__:
            from . import dispatch_driver
        else:
            import dispatch_driver
    except ImportError:  # pragma: no cover - package import used by tests
        from scripts import dispatch_driver
    try:
        lock = dispatch_driver.acquire_lock(coordinator)
    except dispatch_driver.DriverStop as error:
        raise IsolationError(str(error)) from error
    with lock:
        return _reauthorize_member_task_locked(dispatch_driver, coordinator, member, task_id)


def _reauthorize_member_task_locked(
        dispatch_driver, coordinator: Path, member: str, task_id: str) -> Dict[str, object]:
    checkout, project, entry = _member_context(coordinator, member)
    task_id = validate_task_id(task_id)
    # The orchestrator-recorded activation is the source of truth for every
    # binding; the live copy only proves continuity against it.
    record = None
    for state in dispatch_driver.latest_states(dispatch_driver.records_root(coordinator)):
        if (state.get("task_id") == task_id and state.get("mode") == "member"
                and state.get("member") == member):
            record = state
            break
    if record is None:
        raise IsolationError(f"member task {task_id} has no recorded member activation")
    branch = f"{TASK_BRANCH_PREFIX}{project}-{task_id}"
    if record.get("task_branch") not in (None, branch):
        raise IsolationError(f"member task {task_id} activation names another task branch")
    recorded_member_base = require_full_sha(str(record["member_base"]))
    recorded_base = require_full_sha(str(record["base"]))
    # The native record's task_file names the sidecar copy path (including
    # the copy-directory prefix); the contract file is the coordinator path.
    task_file = str(record.get("contract_file") or record["task_file"])
    if task_file.startswith(MEMBER_TASK_COPY_DIR + "/"):
        task_file = task_file[len(MEMBER_TASK_COPY_DIR) + 1:]
    sidecar = sidecar_root(checkout, "task", f"{project}-{task_id}")
    if require_attached(sidecar) != branch:
        raise IsolationError(f"member task sidecar is not on its task branch: {sidecar}")
    copy = _safe_member_task_copy(sidecar, task_file)
    if not copy.is_file():
        raise IsolationError(f"member task {task_id} live copy is missing: {copy}")
    copy_text = copy.read_text(encoding="utf-8")
    fields, error = task_frontmatter(copy_text)
    if error or fields is None or fields.get("id") != task_id:
        raise IsolationError(error or "unreadable member task live copy")
    if fields.get("status") != "in-progress":
        raise IsolationError(f"member task {task_id} live copy is not in-progress")
    agent = fields.get("agent")
    if not agent:
        raise IsolationError(f"member task {task_id} live copy lacks its agent")
    recorded_agent = record.get("agent")
    if recorded_agent and agent != recorded_agent:
        raise IsolationError(
            f"member task {task_id} live copy activation fields differ from its "
            "recorded activation; re-isolate instead")
    if not recorded_agent:
        # Activations recorded before the agent field existed name no agent;
        # the field is informational today (no authorization decision
        # consumes it), so a legacy record accepts the copy's non-empty one.
        pass
    if (fields.get("base") != recorded_base
            or fields.get("member_base") != recorded_member_base):
        raise IsolationError(
            f"member task {task_id} live copy activation fields differ from its "
            "recorded activation; re-isolate instead")
    # A settled coordinator task has nothing left to authorize.
    coordinator_task = coordinator / task_file
    coordinator_fields, coordinator_error = task_frontmatter(
        coordinator_task.read_text(encoding="utf-8"))
    if coordinator_error or coordinator_fields is None:
        raise IsolationError(coordinator_error or f"unreadable coordinator task: {task_file}")
    if coordinator_fields.get("status") != "pending":
        raise IsolationError(
            f"member task {task_id} is {coordinator_fields.get('status')} in the "
            "coordinator; there is nothing to reauthorize")
    member_base = recorded_member_base
    # The coder's uncommitted work may sit in the sidecar; the task branch and
    # the member bound branch must still stand at the recorded member base,
    # and nothing may have landed yet.
    tip = run_git(checkout, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}").stdout.strip()
    if tip != member_base:
        raise IsolationError(f"member task branch {branch} moved off its member base")
    if run_git(checkout, "merge-base", "--is-ancestor", member_base,
               f"refs/heads/{entry['branch']}").returncode != 0:
        raise IsolationError("member task member base is not on the member bound branch")
    resolved_base = require_commit(coordinator, recorded_base)
    _member_contract(coordinator, resolved_base, task_file, member)
    contract = git_text(coordinator, "show", f"{resolved_base}:{task_file}")
    member_log_delta(contract, copy_text)
    path = _member_journal_path(coordinator, task_id)
    if os.path.lexists(path):
        raise IsolationError(
            f"a member landing is pending for {task_id}; run recover_member_landing first")
    for pending in sorted(path.parent.glob("*.json")):
        if json.loads(pending.read_text(encoding="utf-8"))["member"] == member:
            raise IsolationError(
                f"member {member} has pending landing {pending.stem}; run recover_member_landing first")
    ref = member_task_authorization_ref(project, task_id)
    recorded = run_git(checkout, "rev-parse", "--verify", "--quiet", ref).stdout.strip()
    if recorded and recorded != member_base:
        raise IsolationError("member task authorization names another member base")
    if not recorded:
        created = run_git(checkout, "update-ref", ref, member_base, "0" * 40)
        if created.returncode != 0:
            raise IsolationError("could not record member task authorization")
    return {"agent": agent, "base": resolved_base, "copy": str(copy), "member": member,
            "member_base": member_base, "status": "in-progress", "task_branch": branch,
            "task_file": task_file, "worktree": str(sidecar), "reauthorized": not recorded}


def retained_member_task(
    coordinator: Path, member: str, task_id: str, task_file: str, base: str
) -> Optional[Dict[str, object]]:
    """Inspect an interrupted member isolate before another dispatch uses its name."""
    checkout, project, _ = _member_context(coordinator, member)
    branch = f"{TASK_BRANCH_PREFIX}{project}-{validate_task_id(task_id)}"
    sidecar = sidecar_root(checkout, "task", f"{project}-{task_id}")
    tip = run_git(checkout, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}").stdout.strip()
    authorization = run_git(checkout, "rev-parse", "--verify", "--quiet",
                            member_task_authorization_ref(project, task_id)).stdout.strip()
    if not tip:
        if os.path.lexists(sidecar) or authorization:
            raise IsolationError(f"member task {task_id} has a sidecar or authorization without its branch")
        return None
    if _registered_worktrees(checkout).get(sidecar.resolve()) != f"refs/heads/{branch}":
        raise IsolationError(f"member task branch has no matching sidecar: {branch}")
    if require_attached(sidecar) != branch or current_sha(sidecar) != tip:
        raise IsolationError(f"member task sidecar does not match its branch: {branch}")
    bound = member_bound_checkout(coordinator, member)
    bound_tip = current_sha(Path(str(bound["checkout"])))
    if (run_git(checkout, "merge-base", "--is-ancestor", tip, bound_tip).returncode != 0
            or uncommitted_paths(sidecar)):
        raise IsolationError(f"member task branch is used or its member base moved: {branch}")
    copy = _safe_member_task_copy(sidecar, task_file)
    isolate = {"task_branch": branch, "member_base": tip, "worktree": str(sidecar)}
    if not authorization:
        if copy.is_file():
            text = copy.read_text(encoding="utf-8")
            fields, error = task_frontmatter(text)
            if error or fields is None:
                raise IsolationError(error or f"member task {task_id} has an unreadable activation")
            copy_base = require_commit(coordinator, require_full_sha(str(fields.get("base", ""))))
            _member_contract(coordinator, copy_base, task_file, member)
            contract = git_text(coordinator, "show", f"{copy_base}:{task_file}")
            expected = _activated_member_text(contract, task_id, f"build_{task_id.lower()}",
                                              copy_base, sidecar, branch, tip)
            if text != expected:
                raise IsolationError(f"member task {task_id} has a changed activation")
        return {"state": "unused", "isolate": isolate}
    if not copy.is_file() or authorization != tip:
        raise IsolationError(f"member task {task_id} has an incomplete activation")
    if tip != bound_tip:
        raise IsolationError(f"member task {task_id} has a used activation at an older member base")
    journal = {"member": member, "task_id": task_id, "task_file": task_file,
               "base": base, "member_base": tip, "copy": str(copy)}
    text = _member_copy_text(journal, coordinator)
    contract = git_text(coordinator, "show", f"{base}:{task_file}")
    fields, _ = task_frontmatter(text)
    if fields is None or fields.get("agent") != f"build_{task_id.lower()}" or member_log_delta(contract, text):
        raise IsolationError(f"member task {task_id} has a used or changed activation")
    return {"state": "active", "isolate": isolate,
            "active": {"copy": str(copy), "worktree": str(sidecar)}}


def _member_copy_text(journal: Dict[str, object], coordinator: Path) -> str:
    """The live copy, checked against the contract: same contract fields, Log only grows."""
    checkout, project, _ = _member_context(coordinator, str(journal["member"]))
    sidecar = sidecar_root(checkout, "task", f"{project}-{journal['task_id']}")
    copy = _safe_member_task_copy(sidecar, str(journal["task_file"]))
    if copy != Path(str(journal["copy"])) or not copy.is_file():
        raise IsolationError(f"member task is not activated: {copy}")
    text = copy.read_text(encoding="utf-8")
    contract = git_text(coordinator, "show", f"{journal['base']}:{journal['task_file']}")
    fields, error = task_frontmatter(text)
    expected, _ = task_frontmatter(contract)
    if error or fields is None or expected is None:
        raise IsolationError(error or "unreadable member task copy")
    member_log_delta(contract, text)
    if not isinstance(fields.get("agent"), str) or fields["agent"] in {"", "null"}:
        raise IsolationError("member task copy has no assigned agent")
    if (fields.get("status"), fields.get("base"), fields.get("member_base")) != (
            "in-progress", journal["base"], journal["member_base"]):
        raise IsolationError("member task copy is not the activated task for this landing")
    if (fields.get("worktree"), fields.get("task_branch")) != (
            str(sidecar), f"{TASK_BRANCH_PREFIX}{project}-{journal['task_id']}"):
        raise IsolationError("member task copy is not the activated task for this landing")
    return text


def _coordinator_clean_for_record(coordinator: Path, recovery: Optional[Dict[str, object]] = None) -> None:
    staged = set(git_output(coordinator, "diff", "--cached", "--name-only").splitlines())
    dirty = (uncommitted_paths(coordinator) - BOOKKEEPING_PATHS) | staged
    if recovery is not None:
        task_file = str(recovery["task_file"])
        if task_file in dirty:
            stamped = _landed_task_text(_member_copy_text(recovery, coordinator), str(recovery["base"]))
            current, _ = _read_task_text(coordinator / task_file)
            if (current == stamped and (task_file not in staged
                                        or git_text(coordinator, "show", f":{task_file}") == stamped)):
                dirty.remove(task_file)
    dirty = sorted(dirty)
    if dirty:
        raise IsolationError("coordinator worktree is dirty: " + ", ".join(dirty))


def member_commit_body(task_file: str, paths: Sequence[str], member_base: str, contract: str) -> str:
    """The member landing body: coordinator task, member base, contract revision, files."""
    lines = [f"Task: {task_file}", f"Base: {member_base}", f"Contract: {contract}", "Files:"]
    lines.extend(f"- {path}" for path in sorted(paths))
    return "\n".join(lines) + "\n"


def _member_journal_path(coordinator: Path, task_id: str) -> Path:
    return common_git_dir(coordinator).joinpath(*MEMBER_LANDING_DIR, f"{validate_task_id(task_id)}.json")


@contextlib.contextmanager
def _member_landing_lock(coordinator: Path) -> Iterator[None]:
    path = common_git_dir(coordinator).joinpath(*MEMBER_LANDING_DIR, ".lock")
    with _common.exclusive_lock(path):
        yield


def _require_member_coordinator_branch(coordinator: Path) -> None:
    branch = require_bound(coordinator)
    if __package__:
        from .pipeline_state import load_state
    else:
        try:
            from pipeline_state import load_state
        except ImportError:
            from scripts.pipeline_state import load_state
    state, _, _ = load_state(coordinator)
    if branch != state.branch:
        raise IsolationError(f"coordinator branch {branch} differs from STATE bound branch {state.branch}")


def _record_member_journal(path: Path, journal: Dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    _common.atomic_write(path, json.dumps(journal, indent=2, sort_keys=True) + "\n")


def _member_sibling_contract_files(
    coordinator: Path, base: str, task_file: str
) -> List[str]:
    """Sibling task files sharing this task's Interface contract, at the base.

    The coder's sibling-interface preflight needs each sibling's task file;
    a member activation projects only the live task, so the preflight had no
    sanctioned read (#484). Siblings are recognized by their Interface
    contract text: every other task at `base` that shares at least one
    Interface-contract bullet with this task. The copies land beside the live task under the
    member copy directory, read from the immutable `base` tree.
    """
    def contract_bullets(text: str) -> Set[str]:
        body = _common.section_body(text, "Interface contract")
        return set() if body is None else _common.contract_shapes(body)

    live = contract_bullets(git_text(coordinator, "show", f"{base}:{task_file}"))
    if not live:
        return []
    listing = git_output(
        coordinator, "ls-tree", "-r", "--name-only", base, "--", ".project/tasks")
    siblings: List[str] = []
    for sibling_file in listing.splitlines():
        if not sibling_file.endswith(".md") or sibling_file == task_file:
            continue
        if contract_bullets(git_text(coordinator, "show", f"{base}:{sibling_file}")) & live:
            siblings.append(sibling_file)
    return siblings


def _member_contract(
    coordinator: Path, base: str, task_file: str, member: str,
    current_text: Optional[str] = None,
) -> tuple[str, Set[str]]:
    shown = run_git(coordinator, "show", f"{base}:{task_file}")
    if shown.returncode != 0:
        raise IsolationError(f"task contract is missing at {base}: {task_file}")
    fields, error = task_frontmatter(shown.stdout)
    if error or fields is None:
        raise IsolationError(error or f"unreadable task contract: {task_file}")
    current = current_text
    if current is None:
        current, _ = _read_task_text(coordinator / task_file)
    current_fields, current_error = task_frontmatter(current)
    if current_error or current_fields is None:
        raise IsolationError(current_error or f"unreadable current task: {task_file}")
    if any(current_fields.get(key) != fields.get(key) for key in MEMBER_IMMUTABLE_FIELDS):
        raise IsolationError(f"current task contract differs from {base}: {task_file}")
    if fields.get("repo") != member:
        raise IsolationError(f"{task_file} is not a task for member {member}")
    files = fields.get("files")
    if not isinstance(files, list) or not files:
        raise IsolationError(f"{task_file} declares no files")
    return str(fields.get("title", "")), {relative_posix(str(path)) for path in files}


def _prove_member_commit(
    repo: Path, commit: str, parent: str, subject: str, body: str, allowed: Set[str]
) -> Optional[str]:
    found_parent, error = _single_parent(repo, commit)
    if error or found_parent != parent:
        return error or f"commit parent is not {parent}"
    changed = set(git_output(repo, "diff-tree", "--no-commit-id", "--name-only", "-r", "--no-renames",
                             parent, commit).splitlines())
    if not changed:
        return "commit changes nothing"
    undeclared = undeclared_paths(repo, parent, changed, allowed)
    if undeclared:
        return "undeclared paths: " + ", ".join(undeclared)
    if git_output(repo, "log", "-1", "--format=%s", commit) != subject:
        return f"subject is not {subject!r}"
    if git_output(repo, "log", "-1", "--format=%b", commit) != body.strip():
        return "body is not the member landing block"
    return None


def _commit_member_source(sidecar: Path, journal: Dict[str, object], allowed: Set[str]) -> str:
    member_base = str(journal["member_base"])
    pending = uncommitted_paths(sidecar)
    if pending:
        if current_sha(sidecar) != member_base:
            raise IsolationError("dirty member source HEAD must equal the member base")
        undeclared = undeclared_paths(sidecar, member_base, pending, allowed)
        if undeclared:
            raise IsolationError("undeclared paths: " + ", ".join(undeclared))
        body = member_commit_body(str(journal["task_file"]), sorted(pending), member_base, str(journal["base"]))
        # The paths and the body grow with the change set, so both go through
        # stdin: a Windows command line holds about 32 KiB.
        for arguments, text in (
            (("add", "-A", "--pathspec-from-file=-", "--pathspec-file-nul"),
             "".join(f"{path}\0" for path in sorted(pending))),
            (("commit", "-q", "-F", "-"), _commit_message(str(journal["subject"]), body)),
        ):
            result = run_git(sidecar, *arguments, input=text)
            if result.returncode != 0:
                raise IsolationError((result.stderr or result.stdout).strip() or "git command failed")
    source = current_sha(sidecar)
    if source == member_base:
        raise IsolationError("no changes to land")
    paths = git_output(sidecar, "diff-tree", "--no-commit-id", "--name-only", "-r", "--no-renames",
                       member_base, source).splitlines()
    body = member_commit_body(str(journal["task_file"]), paths, member_base, str(journal["base"]))
    error = _prove_member_commit(sidecar, source, member_base, str(journal["subject"]), body, allowed)
    if error:
        raise IsolationError(f"member source commit proof failed: {error}")
    return source


def _pick_member_landing(bound: Path, journal: Dict[str, object]) -> str:
    if current_sha(bound) != journal["expected_parent"] or uncommitted_paths(bound):
        raise IsolationError("member bound checkout moved or is dirty before landing")
    picked = run_git(bound, "-c", "merge.directoryRenames=false", "cherry-pick", str(journal["source"]))
    if picked.returncode != 0:
        run_git(bound, "cherry-pick", "--abort")
        detail = (picked.stderr or picked.stdout).strip() or "cherry-pick conflict"
        raise IsolationError(f"conflict: {detail}")
    return current_sha(bound)


def _prove_member_landing(bound: Path, journal: Dict[str, object], landing: str, allowed: Set[str]) -> Optional[str]:
    source = str(journal["source"])
    body = git_output(bound, "log", "-1", "--format=%b", source) + "\n"
    error = _prove_member_commit(bound, landing, str(journal["expected_parent"]),
                                 str(journal["subject"]), body, allowed)
    if error:
        return error
    if _tree_delta(bound, str(journal["expected_parent"]), landing) != _tree_delta(
            bound, str(journal["member_base"]), source):
        return "landing changes differ from the source commit"
    return None


def _write_member_record(coordinator: Path, journal: Dict[str, object]) -> str:
    task_file = str(journal["task_file"])
    task_path = coordinator / task_file
    _, mode = _read_task_text(task_path)
    stamped = _landed_task_text(_member_copy_text(journal, coordinator), str(journal["base"]))
    _replace_regular_file(task_path, stamped.encode("utf-8"), mode)
    record = (f"Task: {task_file}\nBase: {journal['base']}\n"
              f"Member: {journal['member']} {journal['landing']} {journal['member_base']}")
    git_output(coordinator, "add", "--", task_file)
    git_output(coordinator, "commit", "-q", "-m", str(journal["subject"]), "-m", record)
    return current_sha(coordinator)


def _existing_member_record(coordinator: Path, journal: Dict[str, object]) -> Optional[str]:
    task_file = str(journal["task_file"])
    body = (f"Task: {task_file}\nBase: {journal['base']}\n"
            f"Member: {journal['member']} {journal['landing']} {journal['member_base']}")
    for sha, subject, found_body in _first_parent_records(coordinator, "HEAD"):
        if subject != journal["subject"] or found_body != body:
            continue
        parent, error = _single_parent(coordinator, sha)
        if error or parent is None:
            continue
        changed = set(git_output(coordinator, "diff-tree", "--no-commit-id", "--name-only", "-r",
                                 "--no-renames", parent, sha).splitlines())
        if changed == {task_file}:
            return sha
    return None


def _finish_member_landing(
    coordinator: Path, path: Path, journal: Dict[str, object], *, recovery: bool = False
) -> Dict[str, object]:
    _coordinator_clean_for_record(coordinator, journal if recovery else None)
    record = _write_member_record(coordinator, journal)
    path.unlink()
    return {"commit": record, "landing": journal["landing"], "member": journal["member"],
            "mode": "member", "source_commit": journal["source"], "state": "landed"}


def merge_member_upstream(coordinator: Path, member: str) -> Dict[str, object]:
    """Bring a member's recorded default into its bound checkout without moving any landing."""
    if __package__:
        from . import members
        from .pipeline_state import load_state, PipelineStateError
    else:
        import members
        from pipeline_state import load_state, PipelineStateError
    coordinator = require_directory(coordinator, "coordinator")
    with _member_landing_lock(coordinator):
        try:
            state, _, _ = load_state(coordinator)
            checkout, project, entry = _member_context(coordinator, member)
            recorded = {row["name"]: row for row in members.read_members(coordinator)}[member]
        except (PipelineStateError, IsolationError, members.MembersError, KeyError) as error:
            raise IsolationError(f"{coordinator}: {error}. Check the build and member name, then retry.") from error
        if (state.phase != "build" or state.status not in {"active", "blocked"} or state.archive
                or not is_bound_branch(state.branch) or git_output(coordinator, "branch", "--show-current") != state.branch):
            raise IsolationError(f"{coordinator}: run this during build on {state.branch}")
        for pending in sorted(common_git_dir(coordinator).joinpath(*MEMBER_LANDING_DIR).glob("*.json")):
            if json.loads(pending.read_text(encoding="utf-8"))["member"] == member:
                raise IsolationError(f"{coordinator}: member {member} has pending landing {pending.stem}. "
                                     "Please resume build to recover it, then retry.")
        branch = entry["branch"]
        if branch != f"gsd-path/{project}-{state.branch.split('/')[-1]}":
            raise IsolationError(f"{coordinator}: wrong branch {branch}. Check the member lock before retrying.")
        default = members.default_branch(recorded)
        origin = run_git(checkout, "config", "--get-all", "remote.origin.url")
        if origin.returncode or origin.stdout.partition("\n")[0] != recorded["remote"]:
            raise IsolationError(f"{checkout}: member {member} origin is missing or changed. "
                                 "Please restore the URL listed in MEMBERS.md and retry.")
        try:
            upstream = members.require_origin_branch(checkout, default)
        except members.MembersError as error:
            raise IsolationError(f"{checkout}: missing origin/{default}. Please fetch it and retry.") from error
        bound = Path(member_bound_checkout(coordinator, member)["checkout"])
        before = current_sha(bound)
        # The second parent records the last upstream even if a hook edited the message.
        last = git_output(checkout, "rev-list", "--first-parent", "--merges", "-1", "--parents",
                          f"{entry['base']}..{before}").split()
        previous = last[2] if last else entry["base"]
        if run_git(checkout, "merge-base", "--is-ancestor", previous, upstream).returncode != 0:
            paths = git_output(checkout, "diff", "--name-only", previous, upstream).splitlines()
            raise IsolationError(f"{checkout}: {default} was rewritten since {previous} ({', '.join(paths)}). "
                                 "Ask the owner to restore the original history, then retry.")
        upstream_paths = _tree_delta(checkout, previous, upstream)
        changed = list(upstream_paths)
        rename_diff = ("diff", "--find-renames", "-l0", "--diff-filter=R", "--name-status", "-z", previous)
        renames = git_text(checkout, *rename_diff, before, "--").split("\0")
        changed.extend(new for old, new in zip(renames[1::3], renames[2::3]) if old in upstream_paths)
        sources = git_text(checkout, *rename_diff, upstream, "--").split("\0")[1::3]
        parents = {str(parent) for source in sources for parent in PurePosixPath(source).parents if parent.parts}
        if parents:
            directories = git_text(checkout, "ls-tree", "-r", "-d", "--name-only", "-z", upstream).split("\0")
            changed.extend(parents.difference(directories))
        # Isolation reserves this branch before Prepare. Retirement deletes it.
        branches = set(git_output(checkout, "for-each-ref", "--format=%(refname)",
                                  f"refs/heads/{TASK_BRANCH_PREFIX}").splitlines())
        for task in sorted((coordinator / ".project/tasks").glob("*.md")):
            fields, error = task_frontmatter(_read_task_text(task)[0])
            if error or fields is None:
                raise IsolationError(f"{task}: fix the task details and retry ({error})")
            if fields.get("repo") != member or fields.get("status") not in {"pending", "in-progress"}:
                continue
            task_id = validate_task_id(str(fields.get("id", "")))
            if f"refs/heads/{TASK_BRANCH_PREFIX}{project}-{task_id}" not in branches:
                continue
            declared, error = _declared_task_paths(fields)
            if error or not declared:
                raise IsolationError(f"{task}: {error or 'no declared files'}. Fix the file list and retry.")
            overlap = _common.overlapping_paths(changed, sorted(declared))
            if overlap:
                raise IsolationError(f"{bound}: task {task_id} overlaps upstream: {', '.join(overlap)}. Please "
                                     f"land or end {task_id} (retire-member-task), then run the same command again.")
        message = f"merge: member default branch {default} into {branch}\n\nUpstream: {upstream}"
        git_dir = Path(git_output(bound, "rev-parse", "--absolute-git-dir"))
        dirty = ", ".join(sorted(uncommitted_paths(bound)))
        if (git_dir / "MERGE_HEAD").exists():
            # Only retry our own untouched automatic merge. A hook can stop on either side of the ref update.
            original = run_git(bound, "rev-parse", "--verify", "ORIG_HEAD").stdout.strip()
            if ((git_dir / "MERGE_HEAD").read_text().strip() != upstream
                    or not (git_dir / "MERGE_MSG").is_file()
                    or (git_dir / "MERGE_MSG").read_text(encoding="utf-8").strip() != message
                    or (before != original and last[:3] != [before, original, upstream])
                    or run_git(bound, "diff", "--cached", "--quiet", "AUTO_MERGE", "--").returncode
                    or run_git(bound, "diff", "--quiet").returncode
                    or git_output(bound, "ls-files", "--others", "--exclude-standard")):
                raise IsolationError(f"{bound}: unfinished merge{': ' + dirty if dirty else ''}. "
                                     "Ask the owner to finish or abort it, then retry.")
            git_output(bound, "merge", "--abort" if before == original else "--quit")
        elif dirty:
            raise IsolationError(f"{bound} is dirty: {dirty}. Please save the changes elsewhere and retry.")

        result = {"member": member, "was": before, "upstream": upstream}
        if run_git(bound, "merge-base", "--is-ancestor", upstream, before).returncode == 0:
            return dict(result, state="current", bound=before)
        # Git can overwrite ignored files despite --no-overwrite-ignore.
        local = set(git_text(bound, "ls-files", "--others", "-z").split("\0")[:-1])
        collisions = _common.overlapping_paths(changed, sorted(local))
        if collisions:
            raise IsolationError(f"{bound}: ignored files overlap upstream: {', '.join(collisions)}. "
                                 "Please move them elsewhere and retry.")
        merged = run_git(bound, "-c", "merge.directoryRenames=conflict", "-c", "rerere.enabled=false", "merge",
                         "--no-ff", "--no-verify", "--no-edit", "--no-overwrite-ignore",
                         "--no-autostash", "--commit", "-m", message, upstream,
                         env={**_common.git_environment(), "LC_ALL": "C"})
        if merged.returncode != 0:
            files = git_output(bound, "diff", "--name-only", "--diff-filter=U").splitlines()
            reason = (merged.stderr or merged.stdout).strip().removesuffix(
                "Not committing merge; use 'git commit' to complete the merge.").strip()
            if (git_dir / "MERGE_HEAD").exists():
                git_output(bound, "merge", "--abort")
                if files:
                    raise IsolationError(f"{bound}: merge aborted due to conflict: {', '.join(files)}. "
                                         "Please ask the member owner to reconcile the changes, then retry.")
                raise IsolationError(f"{bound}: merge aborted. {reason} Fix the reported problem and retry.")
            # An unlink failure can leave a partial checkout before Git writes its index or MERGE_HEAD.
            if current_sha(bound) == before:
                created = set(git_text(bound, "ls-files", "--others", "-z").split("\0")) - local
                for path in created.intersection(upstream_paths):
                    (bound / path).unlink()
                tracked = git_text(bound, "diff", "--name-only", "--no-renames", "-z", "HEAD", "--")
                if tracked:
                    restored = run_git(bound, "--literal-pathspecs", "restore", "--source=HEAD", "--staged",
                                       "--worktree", "--pathspec-from-file=-", "--pathspec-file-nul", input=tracked)
                    if restored.returncode:
                        raise IsolationError(f"{bound}: {restored.stderr.strip()} Close open files and check the changes.")
            raise IsolationError(f"{bound}: {reason} Please close any open files, fix the error and retry.")
        return dict(result, state="merged", bound=current_sha(bound),
                    note="Earlier tasks were checked before this merge. Project Verify at ship checks the whole project.")


def land_member(
    coordinator: Path, member: str, task_id: str, title: str, task_file: str, base: str, member_base: str
) -> Dict[str, object]:
    """Land a member task: member product commit first, then the coordinator record.

    A journal in the coordinator Git directory is written before the member
    branch moves, so recover_member_landing never lands the same work twice.
    A conflict keeps the source commit on its task sidecar for retry; the bound
    member branch and coordinator stay unchanged.
    """
    coordinator = require_directory(coordinator, "coordinator")
    _require_member_coordinator_branch(coordinator)
    task_file = relative_posix(task_file)
    with _member_landing_lock(coordinator):
        path = _member_journal_path(coordinator, task_id)
        if os.path.lexists(path):
            raise IsolationError(f"a member landing is pending for {task_id}; run recover_member_landing first")
        for pending in sorted(path.parent.glob("*.json")):
            if json.loads(pending.read_text(encoding="utf-8"))["member"] == member:
                raise IsolationError(
                    f"member {member} has pending landing {pending.stem}; run recover_member_landing first"
                )
        checkout, project, _ = _member_context(coordinator, member)
        bound = Path(member_bound_checkout(coordinator, member)["checkout"])
        sidecar = sidecar_root(checkout, "task", f"{project}-{task_id}")
        if require_attached(sidecar) != f"{TASK_BRANCH_PREFIX}{project}-{task_id}":
            raise IsolationError(f"member task sidecar is not on its task branch: {sidecar}")
        resolved_base = require_commit(coordinator, require_full_sha(base))
        contract_title, allowed = _member_contract(coordinator, resolved_base, task_file, member)
        if title != contract_title:
            raise IsolationError(f"title does not match the task contract: {contract_title!r}")
        _coordinator_clean_for_record(coordinator)
        member_base = require_full_sha(member_base)
        authorization = run_git(checkout, "rev-parse", "--verify", "--quiet",
                                member_task_authorization_ref(project, task_id)).stdout.strip()
        if authorization != member_base:
            raise IsolationError(f"member task {task_id} is not authorized at its member base")
        journal: Dict[str, object] = {
            "base": resolved_base, "copy": str(member_task_copy(sidecar, task_file)), "member": member,
            "member_base": member_base, "subject": task_commit_subject(task_id, title),
            "task_file": task_file, "task_id": task_id,
        }
        _member_copy_text(journal, coordinator)
        journal["source"] = _commit_member_source(sidecar, journal, allowed)
        journal["expected_parent"] = current_sha(bound)
        journal["landing"] = None
        _record_member_journal(path, journal)
        try:
            landing = _pick_member_landing(bound, journal)
        except IsolationError:
            path.unlink()
            raise
        error = _prove_member_landing(bound, journal, landing, allowed)
        if error:
            raise IsolationError(f"member landing proof failed: {error}; the journal keeps it for recovery")
        journal["landing"] = landing
        _record_member_journal(path, journal)
        return _finish_member_landing(coordinator, path, journal)


def recover_member_landing(coordinator: Path, task_id: str) -> Dict[str, object]:
    """Finish an interrupted member landing from its journal, never picking twice."""
    coordinator = require_directory(coordinator, "coordinator")
    path = _member_journal_path(coordinator, task_id)
    if not os.path.lexists(path):
        return {"state": "none"}
    _require_member_coordinator_branch(coordinator)
    with _member_landing_lock(coordinator):
        if not os.path.lexists(path):
            return {"state": "none"}
        journal = json.loads(path.read_text(encoding="utf-8"))
        member = str(journal["member"])
        bound = Path(member_bound_checkout(coordinator, member)["checkout"])
        _, allowed = _member_contract(coordinator, str(journal["base"]), str(journal["task_file"]), member)
        if journal.get("landing"):
            record = _existing_member_record(coordinator, journal)
            if record:
                path.unlink()
                return {"commit": record, "landing": journal["landing"], "member": member,
                        "mode": "member", "source_commit": journal["source"], "state": "landed"}
            if current_sha(bound) != journal["landing"]:
                raise IsolationError("the member bound branch moved after the landing journal was written")
            _require_first_parent_commit(bound, current_sha(bound), str(journal["landing"]))
            error = _prove_member_landing(bound, journal, str(journal["landing"]), allowed)
            if error:
                raise IsolationError(f"member landing proof failed: {error}")
        if not journal.get("landing"):
            tip = current_sha(bound)
            if tip == journal["expected_parent"]:
                landing = _pick_member_landing(bound, journal)
            elif _prove_member_landing(bound, journal, tip, allowed) is None:
                landing = tip
            else:
                raise IsolationError("the member bound branch moved after the landing journal was written")
            error = _prove_member_landing(bound, journal, landing, allowed)
            if error:
                raise IsolationError(f"member landing proof failed: {error}")
            journal["landing"] = landing
            _record_member_journal(path, journal)
        return _finish_member_landing(coordinator, path, journal, recovery=True)


def isolate_verify(primary: Path, base: str, name: str, historical_task: Optional[str] = None) -> Dict[str, object]:
    primary = require_directory(primary, "primary worktree")
    if worktree_root(primary) != primary:
        raise IsolationError(f"primary is not its Git root: {primary}")
    bound = require_bound(primary)
    resolved_base = require_commit(primary, require_full_sha(base))
    if historical_task is not None:
        reports = recover(primary, Path(".project/tasks"))["tasks"]
        matches = [report for report in reports if report.get("task_id") == historical_task]
        if (len(matches) != 1 or matches[0].get("verdict") != "recovered"
                or matches[0].get("commit") != resolved_base):
            raise IsolationError("historical verification requires this task's recovery-proven landing")
    elif current_sha(primary) != resolved_base:
        raise IsolationError("verify isolation requires primary HEAD to equal the recorded base")
    product_dirt = sorted(
        path for path in uncommitted_paths(primary) if not path.startswith(".project/")
    )
    if product_dirt:
        raise IsolationError(
            "verify isolation refuses non-.project primary changes: "
            + ", ".join(product_dirt)
        )
    branch = verify_branch_name(name)
    destination = sidecar_root(primary, "verify", name, pin=True)
    create_named_worktree(primary, branch, destination, resolved_base)
    return {
        "base": resolved_base,
        "bound_branch": bound,
        "branch": branch,
        "detached": False,
        "kind": "verify",
        "mode": "sidecar",
        "worktree": str(destination),
    }


def check_member_verify_collision(entries: Sequence[Dict[str, str]], sidecar_name: str) -> None:
    if any(item["name"] == sidecar_name for item in entries):
        raise IsolationError(
            f"locked member {sidecar_name} collides with coordinator Verify sidecar folder {sidecar_name}"
        )


def isolate_member_verify(coordinator: Path, sidecar: Path) -> Dict[str, Dict[str, str]]:
    """Check out each locked member's bound tip beside the coordinator verify sidecar."""
    try:
        import members
    except ImportError:  # pragma: no cover - package import used by tests
        from scripts import members
    lock = coordinator / members.LOCK_PATH
    entries = json.loads(lock.read_text(encoding="utf-8"))["members"] if lock.is_file() else []
    check_member_verify_collision(entries, sidecar.name)
    created: Dict[str, Dict[str, str]] = {}
    try:
        for item in entries:
            checkout, project, entry = _member_context(coordinator, item["name"])
            tip = git_output(checkout, "rev-parse", "--verify", f"refs/heads/{entry['branch']}^{{commit}}")
            branch = f"{VERIFY_BRANCH_PREFIX}{project}-{entry['name']}"
            destination = sidecar.parent / entry["name"]
            create_named_worktree(checkout, branch, destination, tip, bound=entry["branch"])
            # Registered before Prepare so a failed provisioning retires with
            # the loop's existing cleanup (#463).
            created[entry["name"]] = {"checkout": str(checkout), "worktree": str(destination),
                                     "branch": branch, "tip": tip}
            run_member_prepare(coordinator, entry["name"], destination)
    except BaseException:
        retire_member_verify(created)
        raise
    return created


def _member_verify_sidecar(record: Dict[str, str]) -> Tuple[Path, Path, str]:
    checkout = Path(record["checkout"])
    destination = Path(record["worktree"])
    branch = record["branch"]
    registered = _registered_worktrees(checkout)
    if (destination.is_symlink() or not destination.is_dir()
            or destination.resolve() not in registered
            or worktree_root(destination) != destination.resolve()
            or common_git_dir(destination) != common_git_dir(checkout)):
        raise IsolationError(f"member Verify sidecar ownership changed: {destination}")
    return checkout, destination, branch


def retire_member_verify(created: Dict[str, Dict[str, str]]) -> None:
    """Remove the member siblings of a coordinator verify sidecar; they hold no output."""
    for record in reversed(list(created.values())):
        checkout, destination, branch = _member_verify_sidecar(record)
        _remove_worktree(checkout, destination, True)
        git_output(checkout, "branch", "-D", branch)
        release_workspace_quietly(checkout)


def check_member_verify(created: Dict[str, Dict[str, str]]) -> None:
    for record in created.values():
        _, destination, _ = _member_verify_sidecar(record)
        if require_attached(destination) != record["branch"]:
            raise IsolationError(f"member Verify sidecar branch changed: {destination}")
        if current_sha(destination) != record["tip"]:
            raise IsolationError(f"member Verify sidecar HEAD changed: {destination}")


def clean_verify(primary: Path, worktree: Path, base: str, branch: str) -> Dict[str, object]:
    """Discard command-created files only in the named verification sidecar."""
    primary = require_directory(primary, "primary worktree")
    worktree = require_directory(worktree, "verification worktree")
    if worktree == primary or not branch.startswith(VERIFY_BRANCH_PREFIX):
        raise IsolationError("verification cleanup requires a sidecar branch")
    if worktree != _sidecar_path_for_branch(primary, branch):
        raise IsolationError("verification cleanup path differs from its branch")
    if worktree_root(worktree) != worktree or common_git_dir(worktree) != common_git_dir(primary):
        raise IsolationError("verification cleanup requires the primary repository's sidecar")
    if require_attached(worktree) != branch:
        raise IsolationError("verification cleanup branch changed")
    expected = require_commit(primary, require_full_sha(base))
    if current_sha(primary) != expected or current_sha(worktree) != expected:
        raise IsolationError("verification cleanup HEAD changed")
    git_output(worktree, "restore", "--source=HEAD", "--staged", "--worktree", "--", ".")
    removed = git_output(worktree, "clean", "-fdx", "--", ".")
    return {"worktree": str(worktree), "branch": branch, "base": expected, "removed": removed}


def ensure_verify_sidecar(primary: Path, base: str, branch: str) -> Dict[str, object]:
    """Return the named verify sidecar, recreating it when it is missing.

    Finish needs the sidecar prepare-task created. A deleted sidecar must be
    rebuildable from the recorded base without a clean primary: the serial
    task's own product changes are exactly the tree finish reproduces next,
    so this must not reuse isolate_verify's clean-tree gate.
    """
    primary = require_directory(primary, "primary worktree")
    if worktree_root(primary) != primary:
        raise IsolationError(f"primary is not its Git root: {primary}")
    resolved_base = require_commit(primary, require_full_sha(base))
    if not branch.startswith(VERIFY_BRANCH_PREFIX):
        raise IsolationError("verify sidecar reproduction requires a verify branch")
    destination = _sidecar_path_for_branch(primary, branch)
    ref = f"refs/heads/{branch}"
    registered = _registered_worktrees(primary)
    if destination.is_symlink() or (destination.exists() and not destination.is_dir()):
        raise IsolationError(f"worktree path already exists: {destination}." + RETIRE_HINT)
    if destination.is_dir():
        try:
            # A leftover empty directory (a half-deleted sidecar) clears;
            # anything non-empty must be the sidecar itself.
            destination.rmdir()
        except OSError:
            try:
                same = (
                    worktree_root(destination) == destination
                    and destination.resolve() in registered
                    and registered[destination.resolve()] == ref
                    and common_git_dir(destination) == common_git_dir(primary)
                )
            except IsolationError:
                same = False
            if not same:
                raise IsolationError(
                    f"verify sidecar ownership changed: {destination}"
                ) from None
            if (
                require_attached(destination) != branch
                or current_sha(destination) != resolved_base
            ):
                raise IsolationError(f"verify sidecar HEAD changed: {destination}")
            return {
                "base": resolved_base,
                "branch": branch,
                "kind": "verify",
                "mode": "sidecar",
                "worktree": str(destination),
            }
    if destination.resolve() in registered:
        if destination.is_dir():
            _unlink_link_like(destination)
        cleared = run_git(primary, "worktree", "remove", str(destination))
        if cleared.returncode != 0:
            detail = (cleared.stderr or cleared.stdout).strip()
            if _permission_refused(detail):
                raise IsolationError(_worktree_refusal(primary, "removal", detail,
                                                        _worktree_leftovers(primary, destination)))
            raise IsolationError(detail or "could not clear stale worktree registration")
    existing = run_git(primary, "show-ref", "--verify", "--quiet", ref)
    if existing.returncode == 0:
        deleted = run_git(primary, "update-ref", "-d", ref)
        if deleted.returncode != 0:
            raise IsolationError(
                (deleted.stderr or deleted.stdout).strip() or "git update-ref failed"
            )
    create_named_worktree(primary, branch, destination, resolved_base)
    return {
        "base": resolved_base,
        "branch": branch,
        "kind": "verify",
        "mode": "sidecar",
        "worktree": str(destination),
    }


def reproduce_verify_sidecar(sidecar_path: Path, tree: str) -> None:
    """Copy the primary's current task tree into the verify sidecar (clean_verify's inverse)."""
    git_output(sidecar_path, "read-tree", "-u", "--reset", tree)
    if git_output(sidecar_path, "write-tree") != tree:
        raise IsolationError("sidecar reproduction differs from the primary task diff")


def _split_paths(block: str) -> Set[str]:
    return {line.strip() for line in block.splitlines() if line.strip()}


# Top-level .project entries the pipeline owns; ship checks filter other entries by Git visibility.
PROJECT_ENTRIES = frozenset({
    "STATE.md", "LESSONS.md", "REPOSITORY.md", "MEMBERS.md", "CHARTER.md", "ROADMAP.md",
    "SYNTHESIS.md", "config.json", "model-policy.json",
    "intent", "research", "plan", "tasks", "review", "build", "discuss", "archive", "next",
})


def prune_host_scratch(project: Path, archive: Optional[Path] = None) -> list:
    """Remove file-free `.claude` dirs a host left under .project.

    Claude Code's Bash sandbox creates `<cwd>/.claude/.cc-writes` as an atomic-write staging dir each
    time it initializes, and adds `**/.claude/.cc-writes/` to the global gitignore. Git cannot ship
    empty dirs, so removal loses nothing. A `.claude` that holds any file or symlink is kept, and the
    caller checks retained entries against Git visibility at the .project top level. Archives stay
    untouched except `archive`, the current uncommitted one.
    """
    roots = [path for path in project.iterdir() if path.name != "archive"]
    if archive is not None:
        roots.append(archive)
    hosts = []
    for root in roots:
        if root.is_symlink() or not root.is_dir():
            continue
        if root.name == ".claude":
            hosts.append(root)
        for directory, names, _ in os.walk(root):
            hosts.extend(Path(directory, name) for name in names if name == ".claude")
    removed = []
    for host in hosts:
        if host.is_symlink() or not host.is_dir():
            continue  # a symlink, or already removed with an outer `.claude`
        tree = list(os.walk(host, topdown=False))
        if any(files or any(Path(directory, name).is_symlink() for name in names)
               for directory, names, files in tree):
            continue
        for directory, _, _ in tree:
            os.rmdir(directory)
        removed.append(host.relative_to(project).as_posix())
    return removed


def uncommitted_paths(repo: Path) -> Set[str]:
    tracked = git_output(
        repo, "diff", "--no-renames", "--name-only", "--relative", "HEAD"
    )
    cached = git_output(
        repo, "diff", "--no-renames", "--name-only", "--cached", "--relative"
    )
    untracked = git_output(repo, "ls-files", "--others", "--exclude-standard")
    return _split_paths(tracked) | _split_paths(cached) | _split_paths(untracked)


def committed_paths_since(repo: Path, base: str) -> Set[str]:
    if current_sha(repo) == base:
        return set()
    return _split_paths(
        git_output(
            repo, "diff", "--no-renames", "--name-only", "--relative", base, "HEAD"
        )
    )


def _stage_paths(repo: Path, mode: str, paths: Set[str]) -> None:
    """Stage `paths` with one `git add`.

    One call for each path fails when a file replaces a tracked directory: the
    first call drops the files below the directory from the index, and then
    their pathspecs match no file. The `./` prefix stops pathspec magic, so a
    name such as `:!b` cannot exclude another path of the set. Git names the
    path in its error text.
    """
    if not paths:
        return
    added = run_git(
        repo, "add", mode, "--pathspec-from-file=-", "--pathspec-file-nul",
        input="".join(f"./{path}\0" for path in sorted(paths)),
    )
    if added.returncode != 0:
        raise IsolationError(f"could not stage the change set: {added.stderr.strip()}")


def ignored_legacy_ledger(repo: Path) -> bool:
    """True when a verify ledger absent from HEAD is hidden by an ignore rule.

    Only milestones started before verify-record refused ignored ledgers reach
    this state. A build checkpoint commits the file so a task that anchors the
    rule does not expose it as a task change.
    """
    path = repo.joinpath(*PurePosixPath(VERIFY_LEDGER_PATH).parts)
    if path.is_symlink() or not path.is_file():
        return False
    if run_git(repo, "cat-file", "-e", f"HEAD:{VERIFY_LEDGER_PATH}").returncode == 0:
        return False
    return run_git(repo, "check-ignore", "-q", "--no-index", "--", VERIFY_LEDGER_PATH).returncode == 0


def _commit_message(subject: str, body: str) -> str:
    """The message for `git commit -F -`.

    A landing body lists every changed path. As a `-m` argument it can exceed
    the Windows command-line limit, so the message goes through stdin. Like
    `-m`, the message ends its last line.
    """
    message = f"{subject}\n\n{body}"
    return message if message.endswith("\n") else message + "\n"


def _commit_pending(
    repo: Path, pending: Set[str], subject: str, body: str, forced: Set[str] = frozenset()
) -> str:
    reset = run_git(repo, "reset", "-q", "HEAD")
    if reset.returncode != 0:
        raise IsolationError("could not clear the index before commit")
    _stage_paths(repo, "-A", pending - forced)
    _stage_paths(repo, "-f", pending & forced)
    staged = _split_paths(
        git_output(
            repo,
            "diff",
            "--no-renames",
            "--cached",
            "--name-only",
            "--relative",
        )
    )
    if staged != pending:
        raise IsolationError("staged paths do not match the uncommitted change set")
    committed = run_git(repo, "commit", "-q", "-F", "-", input=_commit_message(subject, body))
    if committed.returncode != 0:
        raise IsolationError((committed.stderr or committed.stdout).strip() or "commit failed")
    return current_sha(repo)


# Run-scoped memo for read-only recovery queries (#469): recovery re-proves
# every task against the same immutable commits, so shared-base lookups (tree
# kinds, blob listings, serial bookkeeping, the primary worktree report) answer
# once per run. Each public recovery entrypoint clears it, so a process that
# mutates between runs never reads a stale entry, and only immutable inputs —
# full commit shas or per-run constants — are ever keyed.
_RECOVERY_MEMO: Dict[tuple, object] = {}
_FULL_SHA = re.compile(r"[0-9a-f]{40}")


def undeclared_paths(
    repo: Path, base: str, paths: Set[str], declared: Set[str]
) -> list[str]:
    """Return the sorted paths that the declared entries do not cover.

    An entry covers itself and, as a declared directory, the files below it.
    An entry that is a file at `base` covers only itself: the task-brief lint
    rejects a path below a base file.
    """
    cacheable = _FULL_SHA.fullmatch(base) is not None

    def directory(entry: str) -> bool:
        key = ("tree-kind", str(repo), base, entry)
        if cacheable and key in _RECOVERY_MEMO:
            return _RECOVERY_MEMO[key]  # type: ignore[index]
        kind = run_git(repo, "cat-file", "-t", f"{base}:{entry}")
        covering = kind.returncode != 0 or kind.stdout.strip() == "tree"
        if cacheable:
            _RECOVERY_MEMO[key] = covering
        return covering

    return sorted(
        path
        for path in paths
        if path not in declared
        and not any(
            str(parent) in declared and directory(str(parent))
            for parent in list(PurePosixPath(path).parents)[:-1]
        )
    )


RUNTIME_HOTFIX_MARKER = " — runtime-hotfix: "
RUNTIME_PIN = ".gsd-path/runtime.json"


def _runtime_hotfix_receipts(task_text: str, task_file: str) -> List[Dict[str, str]]:
    """The runtime-hotfix receipts recorded in a task Log (#480).

    Each receipt line is
    `- <date> — runtime-hotfix: task <id> base <sha> runtime <old> -> <new> authorized by <ruling>`.
    The orchestrator's own command writes it; a hand-written line without
    matching digests authorizes nothing.
    """
    receipts: List[Dict[str, str]] = []
    for line in task_text.splitlines():
        stripped = line.strip()
        if not stripped.startswith("- ") or RUNTIME_HOTFIX_MARKER not in stripped:
            continue
        match = re.fullmatch(
            r"- (?P<date>\d{4}-\d{2}-\d{2}) — runtime-hotfix: task (?P<task>T\d{3}) "
            r"base (?P<base>[0-9a-f]{40}) runtime (?P<old>[0-9a-f]{16,64}) "
            r"-> (?P<new>[0-9a-f]{16,64}) authorized by (?P<authority>.+)",
            stripped,
        )
        if match is not None:
            receipts.append(match.groupdict())
    return receipts


def runtime_hotfix_ref(task_id: str, base: str) -> str:
    """The orchestrator-owned ref recording a runtime-hotfix receipt (#480).

    The task Log is coder-writable, so a Log line alone proves nothing: the
    runtime-hotfix command also stores the receipt as a blob behind this ref,
    and refs/gsd-path/ is guard-owned — an agent cannot write it. A landing
    admits the pin path only when the Log line and the ref record match
    verbatim.
    """
    return f"refs/gsd-path/runtime-hotfix/{task_id}-{base}"


RUNTIME_SCHEMA_VALUE = "gsd-path/runtime/v1"


def runtime_hotfix_allowed_paths(
    repo: Path, task_text: str, task_file: str, base: str,
    pin_text: Optional[str] = None,
) -> Set[str]:
    """The runtime pin path a task's receipts authorize at this base (#480).

    Authorization needs BOTH records: the receipt line in the task Log —
    matched against the task's own frontmatter id and this landing's base —
    and the same line stored verbatim behind the orchestrator-owned
    runtime-hotfix ref. A Log line without the ref is a bare mention and
    authorizes nothing; a receipt for any other task or base authorizes
    nothing.
    """
    fields, error = task_frontmatter(task_text)
    if error or fields is None:
        return set()
    task_id = str(fields.get("id", ""))
    if not task_id:
        return set()
    ref = runtime_hotfix_ref(task_id, base)
    recorded = run_git(repo, "cat-file", "blob", ref)
    if recorded.returncode != 0:
        return set()
    recorded_lines = recorded.stdout.splitlines()
    # The exact pin bytes under admission — from the working tree, the index,
    # or a commit — supplied by the caller that knows which state it gates.
    if pin_text is None:
        try:
            pin_text = (repo / RUNTIME_PIN).read_text(encoding="utf-8")
        except OSError:
            return set()
    try:
        landed_pin = json.loads(pin_text)
    except json.JSONDecodeError:
        return set()
    if not isinstance(landed_pin, dict):
        return set()
    allowed: Set[str] = set()
    for receipt in _runtime_hotfix_receipts(task_text, task_file):
        if (receipt["task"] == task_id and receipt["base"] == base
                and receipt_line(receipt) in recorded_lines
                and _pin_is_receipt_runtime(landed_pin, receipt["new"])):
            allowed.add(RUNTIME_PIN)
    return allowed


def _pin_is_receipt_runtime(pin: Dict[str, object], digest: str) -> bool:
    """Whether a pin declaration names exactly the receipt's replacement runtime.

    Digest alone is not enough: the guard's loader needs schema and version
    too, so a receipt must not admit a declaration those checks would refuse.
    """
    if pin.get("digest") != digest or str(pin.get("schema", "")) != RUNTIME_SCHEMA_VALUE:
        return False
    try:
        import status_runtime
    except ImportError:  # pragma: no cover - package import used by tests
        from scripts import status_runtime
    manifest_path = status_runtime.runtime_home() / digest / "manifest.json"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    return pin.get("version") == manifest.get("version")


def receipt_line(receipt: Dict[str, str]) -> str:
    """The canonical Log text of a parsed receipt, without its list marker."""
    return (
        f"{receipt['date']} — runtime-hotfix: task {receipt['task']} base "
        f"{receipt['base']} runtime {receipt['old']} -> {receipt['new']} "
        f"authorized by {receipt['authority']}"
    )


def validate_allowed_changes(
    repo: Path,
    base: str,
    pending: Set[str],
    allowed: Set[str],
    tolerated: Set[str] = frozenset(),
) -> None:
    # Tolerated paths (primary bookkeeping) may stay uncommitted; the next
    # `.project` checkpoint commits them.
    landing = pending - tolerated
    if not landing:
        raise IsolationError("no changes to land")
    since_base = committed_paths_since(repo, base) | landing
    unexpected = undeclared_paths(repo, base, since_base, allowed)
    if unexpected:
        raise IsolationError(
            "unexpected paths: " + ", ".join(unexpected)
            + "; landing allows only the task file and its declared files"
        )
def _clean_blob_oid(repo: Path, path: str, text: str, *, write: bool) -> str:
    arguments = ["hash-object"]
    if write:
        arguments.append("-w")
    arguments.extend((f"--path={path}", "--stdin"))
    result = run_git(repo, *arguments, input=text)
    oid = result.stdout.strip()
    if result.returncode != 0 or not re.fullmatch(r"[0-9a-f]{40,64}", oid):
        detail = (result.stderr or result.stdout).strip() or "clean filter failed"
        raise IsolationError(detail)
    return oid


def commit_allowed_changes(
    repo: Path,
    base: str,
    subject: str,
    allowed: Set[str],
    body: str,
    tolerated: Set[str] = frozenset(),
) -> tuple[str, str, Dict[str, Optional[tuple[str, str]]]]:
    require_attached(repo)
    pending = uncommitted_paths(repo)
    validate_allowed_changes(repo, base, pending, allowed, tolerated)
    staging = pending - tolerated
    reset = run_git(repo, "reset", "-q", "HEAD")
    if reset.returncode != 0:
        raise IsolationError("could not clear the index before landing")
    _stage_paths(repo, "-A", staging)
    staged = _split_paths(
        git_output(repo, "diff", "--no-renames", "--cached", "--name-only", "--relative")
    )
    if staged != staging:
        raise IsolationError("staged paths do not match the uncommitted change set")
    verified_tree = git_output(repo, "write-tree")
    verified_delta = _tree_delta(repo, base, verified_tree)
    committed = run_git(repo, "commit", "-q", "-F", "-", input=_commit_message(subject, body))
    if committed.returncode != 0:
        raise IsolationError(
            (committed.stderr or committed.stdout).strip() or "commit failed"
        )
    return current_sha(repo), verified_tree, verified_delta


def split_frontmatter(text: str) -> tuple[list[str], str]:
    """Return (frontmatter lines without the --- fences, body text)."""
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].rstrip("\r\n") != "---":
        raise IsolationError("task file has no frontmatter")
    for index in range(1, len(lines)):
        if lines[index].rstrip("\r\n") == "---":
            return [line.rstrip("\r\n") for line in lines[1:index]], "".join(lines[index + 1 :])
    raise IsolationError("task file frontmatter is not closed")


_strip_yaml_comment = _common.strip_yaml_comment
_unquote = _common.unquote


def task_frontmatter(text: str) -> tuple[Optional[Dict[str, object]], Optional[str]]:
    try:
        lines, _ = split_frontmatter(text)
    except IsolationError as error:
        return None, str(error)
    fields: Dict[str, object] = {}
    index = 0
    while index < len(lines):
        match = FIELD_PATTERN.match(lines[index])
        if match is None:
            index += 1
            continue
        key = match.group("key")
        value = _strip_yaml_comment(match.group("value"))
        inline = INLINE_LIST_PATTERN.fullmatch(value)
        if inline is not None:
            fields[key] = [
                _unquote(item)
                for item in inline.group("body").split(",")
                if item.strip()
            ]
            index += 1
            continue
        if value:
            fields[key] = _unquote(value)
            index += 1
            continue
        items = []
        cursor = index + 1
        while cursor < len(lines):
            item = LIST_ITEM_PATTERN.match(lines[cursor])
            if item is None:
                break
            items.append(_unquote(item.group("value")))
            cursor += 1
        fields[key] = items
        index = cursor
    return fields, None


LANDED_FIELDS = {"status": "done", "worktree": "null", "task_branch": "null"}
LANDING_MUTABLE_FIELDS = ("status", "agent", "base", "worktree", "task_branch")


def _activated_task_text(
    text: str,
    task_id: str,
    agent: str,
    base: str,
    worktree: Path,
    task_branch: Optional[str],
) -> str:
    head, body = split_frontmatter(text)
    fields, error = task_frontmatter(text)
    if error is not None or fields is None:
        raise IsolationError(error or "task frontmatter is unreadable")
    pending = {
        "id": task_id,
        "status": "pending",
        "agent": "null",
        "base": "null",
        "worktree": "null",
        "task_branch": "null",
    }
    values = {
        "status": "in-progress",
        "agent": agent,
        "base": base,
        "worktree": str(worktree),
        "task_branch": task_branch or "null",
    }
    active = {"id": task_id, **values}
    if all(fields.get(key) == value for key, value in active.items()):
        return text
    for key, value in pending.items():
        if fields.get(key) != value:
            raise IsolationError(f"task activation requires {key}: {value}")
    found = set()
    lines = []
    for line in head:
        key = _frontmatter_key(line)
        if key in values:
            if key in found:
                raise IsolationError(f"task frontmatter repeats {key}")
            found.add(key)
            lines.append(f"{key}: {values[key]}")
        else:
            lines.append(line)
    missing = sorted(values.keys() - found)
    if missing:
        raise IsolationError(
            "task frontmatter missing activation fields: " + ", ".join(missing)
        )
    return "---\n" + "\n".join(lines) + "\n---\n" + body


def activate_task(
    worktree: Path,
    base: str,
    task_id: str,
    agent: str,
    task_file: str,
    task_branch: Optional[str],
) -> Dict[str, object]:
    worktree = require_directory(worktree, "task worktree")
    if worktree_root(worktree) != worktree:
        raise IsolationError(f"task worktree is not its Git root: {worktree}")
    resolved_base = require_commit(worktree, require_full_sha(base))
    if current_sha(worktree) != resolved_base:
        raise IsolationError(
            "task activation requires worktree HEAD at the recorded base"
        )
    task_id = validate_task_id(task_id)
    if not agent or agent == "null" or "\n" in agent:
        raise IsolationError("task activation requires an assigned agent")
    branch = require_attached(worktree)
    if task_branch is None:
        if branch.startswith(TASK_BRANCH_PREFIX):
            raise IsolationError("parallel task activation requires --task-branch")
        live = [
            path
            for path, ref in _registered_worktrees(worktree).items()
            if ref == f"refs/heads/{task_branch_name(task_id)}"
            and path != worktree
        ]
        if live:
            raise IsolationError(
                "task has an active parallel worktree; serial activation in "
                f"another worktree is refused (activate {live[0]} with --task-branch)"
            )
    elif task_branch != task_branch_name(task_id) or branch != task_branch:
        raise IsolationError("task activation branch does not match the task worktree")
    normalized_task = relative_posix(task_file)
    if not normalized_task.startswith(".project/tasks/"):
        raise IsolationError("task activation file must stay under .project/tasks/")
    task_path = _real_file(worktree, normalized_task, "task activation file")
    text, mode = _read_task_text(task_path)
    activated = _activated_task_text(
        text, task_id, agent, resolved_base, worktree, task_branch
    )
    if task_branch is not None:
        _require_activation_allowed(worktree, task_id, resolved_base)
    _replace_regular_file(task_path, activated.encode("utf-8"), mode)
    if task_branch is not None:
        authorization_ref = task_authorization_ref(task_id)
        authorized = run_git(
            worktree,
            "update-ref",
            authorization_ref,
            resolved_base,
            "0" * len(resolved_base),
        )
        if authorized.returncode != 0:
            existing = run_git(
                worktree,
                "rev-parse",
                "--verify",
                authorization_ref,
            )
            if existing.returncode != 0 or existing.stdout.strip() != resolved_base:
                _replace_regular_file(task_path, text.encode("utf-8"), mode)
                raise IsolationError("could not record task worktree authorization")
        else:
            # finish and deactivate-task save their record before they delete the ref, so
            # a ref created after that delete always sees the record here.
            try:
                _require_activation_allowed(worktree, task_id, resolved_base)
            except IsolationError:
                _delete_task_authorization(worktree, task_branch)
                _replace_regular_file(task_path, text.encode("utf-8"), mode)
                raise
    result = {
        "agent": agent,
        "base": resolved_base,
        "status": "in-progress",
        "task_branch": task_branch,
        "task_file": normalized_task,
        "worktree": str(worktree),
    }
    _write_native_dispatch_record(worktree, result)
    return result


def _write_native_dispatch_record(worktree: Path, activation: Dict[str, object]) -> None:
    try:
        if __package__:
            from . import dispatch_driver
        else:
            import dispatch_driver
    except ImportError:
        return
    dispatch_driver.record_native_activation(worktree, activation)


def _reauthorization_reason(reason: str) -> str:
    """The stripped operator reason; blank and placeholder text is refused, its truth is not judged."""
    cleaned = reason.strip()
    word = cleaned.strip("`'\"[]().!?-_ ").casefold()
    if (word in {"", "none", "n/a", "na", "null", "tbd", "todo", "placeholder", "reason"}
            or re.search(r"<[A-Za-z][^<>]*>", cleaned)):
        raise IsolationError(
            "the reauthorization reason must state the environmental cause, not a blank or placeholder")
    return cleaned


def failed_finish_marker(attempt_dir: Path, base: str) -> Optional[Dict[str, object]]:
    """The marker that matches this attempt's saved failed Verify, or None without one (#572)."""
    evidence = attempt_dir / "verify.json"
    if not evidence.is_file():
        return None
    data = evidence.read_bytes()
    try:
        verify = json.loads(data)
        failed = verify["exit_code"] != 0 or any(item["exit_code"] != 0 for item in verify.get("regressions", []))
    except (KeyError, TypeError, ValueError) as error:
        raise IsolationError(f"unreadable Verify evidence: {evidence}") from error
    if not failed:
        return None
    return {"attempt": attempt_dir.name, "base": base, "verify_sha256": _sha256(data)}


def _isolate_attempts(worktree: Path, task_id: str) -> List[Tuple[Path, Dict[str, object]]]:
    """The newest attempt record of this isolate in each dispatch ledger.

    This reads the ledgers without dispatch_driver, which a pinned runtime does not ship.
    """
    newest: Dict[Path, Path] = {}
    for state in (common_git_dir(worktree) / "gsd-path" / "dispatch").glob(
            f"**/{task_id}/attempt-*/state.json"):
        task_dir = state.parents[1]
        if (task_dir not in newest
                or int(state.parent.name.split("-")[1]) > int(newest[task_dir].parent.name.split("-")[1])):
            newest[task_dir] = state
    attempts = []
    for state in newest.values():
        try:
            record = json.loads(state.read_text(encoding="utf-8"))
            mine = Path(str(record["worktree"])).resolve() == worktree
        except (KeyError, TypeError, ValueError) as error:
            raise IsolationError(f"unreadable dispatch record: {state}") from error
        if mine:
            attempts.append((state, record))
    return attempts


def _require_activation_allowed(worktree: Path, task_id: str, base: str) -> None:
    """Refuse a plain activation that would undo a failed finish or a rejection at this base (#572)."""
    for state, record in _isolate_attempts(worktree, task_id):
        # finish saves a failed Verify before it clears the ref, so its evidence counts
        # even when a crash kept the outcome from being saved.
        if record.get("base") == base and (
                record.get("outcome") == "blocked" or record.get("deactivated_at")
                or failed_finish_marker(state.parent, base)):
            raise IsolationError(
                f"task {task_id} has a blocked or rejected attempt at this base; "
                "use --reauthorize or the full retry")


def reauthorize_task(repo: Path, task_id: str, reason: str) -> Dict[str, object]:
    """Re-arm a coordinator parallel task authorization a failed finish cleared (#572).

    A failed finish clears the authorization ref so that attempt cannot land.
    When the failure was environmental, the isolate still stands at the same
    base with the same live copy, and this explicit command re-records the
    authorization at that base so a rerunning finish can land without a full
    re-isolate. The copy is coder-writable, so every binding comes from the
    orchestrator-owned dispatch ledger instead: the native activation names
    the agent, base, task file, branch, and worktree the live copy must still
    match, the primary task must still be pending, the contract at the
    recorded base must be unchanged with an append-only Log, and the task
    branch must stand unchanged at that base. Nothing inside the failed
    attempt's own machinery invokes this; it is an operator decision, under the
    driver lock. Nothing detects the cause: the operator states it, and the
    reason is saved in the attempt record before the ref is created, so a
    crash can leave a reason without an authorization but never the reverse.
    """
    reason = _reauthorization_reason(reason)
    repo = require_directory(repo, "repo")
    try:
        if __package__:
            from . import dispatch_driver
        else:
            import dispatch_driver
    except ImportError as error:
        raise IsolationError(
            "--reauthorize needs dispatch_driver.py; run isolation.py from the installed build skill") from error
    try:
        primary = dispatch_primary(repo)
        lock = dispatch_driver.acquire_lock(primary)
    except dispatch_driver.DriverStop as error:
        raise IsolationError(str(error)) from error
    with lock:
        return _reauthorize_task_locked(dispatch_driver, primary, task_id, reason)


def _reauthorize_task_locked(
        dispatch_driver, primary: Path, task_id: str, reason: str) -> Dict[str, object]:
    task_id = validate_task_id(task_id)
    record = next(
        (state for state in dispatch_driver.latest_states(dispatch_driver.records_root(primary))
         if state.get("task_id") == task_id),
        None,
    )
    if record is None:
        raise IsolationError(f"task {task_id} has no recorded activation")
    if record.get("mode") == "member":
        raise IsolationError(
            f"task {task_id} is a member task; reauthorize it with "
            "activate-member-task --reauthorize")
    if record.get("mode") != "parallel":
        raise IsolationError(
            f"task {task_id} is serial and has no authorization to re-arm; rerun finish")
    if record.get("outcome") == "landed":
        raise IsolationError(f"task {task_id} already landed; there is nothing to reauthorize")
    if record.get("command") or not record.get("native"):
        raise IsolationError(
            f"task {task_id} was dispatched by round, so finish cannot land it; use the full retry")
    if record.get("deactivated_at"):
        raise IsolationError(f"task {task_id} was deactivated, which rejects the attempt; use the full retry")
    branch = task_branch_name(task_id)
    if record.get("task_branch") != branch:
        raise IsolationError(f"task {task_id} activation names another task branch")
    recorded_base = require_full_sha(str(record["base"]))
    task_file = relative_posix(str(record["task_file"]))
    if not task_file.startswith(".project/tasks/"):
        raise IsolationError("task activation file must stay under .project/tasks/")
    sidecar = sidecar_root(primary, "task", task_id)
    recorded_worktree = Path(str(record.get("worktree", ""))).resolve()
    if recorded_worktree != sidecar.resolve():
        raise IsolationError(
            f"task {task_id} worktree differs from its recorded activation; re-isolate instead")
    if require_attached(sidecar) != branch:
        raise IsolationError(f"task worktree is not on its task branch: {sidecar}")
    task_path = _real_file(sidecar, task_file, "task live copy")
    copy_text, _ = _read_task_text(task_path)
    fields, error = task_frontmatter(copy_text)
    if error or fields is None or fields.get("id") != task_id:
        raise IsolationError(error or "unreadable task live copy")
    if fields.get("status") != "in-progress":
        raise IsolationError(f"task {task_id} live copy is not in-progress")
    agent = fields.get("agent")
    if not isinstance(agent, str) or not agent or agent == "null" or "\n" in agent:
        raise IsolationError(f"task {task_id} live copy lacks its agent")
    recorded_agent = record.get("agent")
    if recorded_agent and agent != recorded_agent:
        raise IsolationError(
            f"task {task_id} live copy activation fields differ from its "
            "recorded activation; re-isolate instead")
    live_worktree = fields.get("worktree")
    if (fields.get("base") != recorded_base or fields.get("task_branch") != branch
            or not isinstance(live_worktree, str)
            or Path(live_worktree).resolve() != sidecar.resolve()):
        raise IsolationError(
            f"task {task_id} live copy activation fields differ from its "
            "recorded activation; re-isolate instead")
    primary_task = primary / task_file
    if primary_task.is_symlink() or not primary_task.is_file():
        raise IsolationError(f"primary task file is missing: {task_file}")
    primary_fields, primary_error = task_frontmatter(primary_task.read_text(encoding="utf-8"))
    if primary_error or primary_fields is None:
        raise IsolationError(primary_error or f"unreadable primary task: {task_file}")
    if primary_fields.get("status") != "pending":
        raise IsolationError(
            f"task {task_id} is {primary_fields.get('status')} in the primary; "
            "there is nothing to reauthorize")
    tip = run_git(primary, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}").stdout.strip()
    if tip != recorded_base:
        raise IsolationError(f"task branch {branch} moved off its base")
    bound = require_bound(primary)
    if run_git(primary, "merge-base", "--is-ancestor", recorded_base,
               f"refs/heads/{bound}").returncode != 0:
        raise IsolationError("task base is not on the bound branch")
    resolved_base = require_commit(primary, recorded_base)
    contract = git_text(primary, "show", f"{resolved_base}:{task_file}")
    task_log_delta(contract, copy_text)
    ref = task_authorization_ref(task_id)
    recorded = run_git(primary, "rev-parse", "--verify", "--quiet", ref).stdout.strip()
    if recorded:
        raise IsolationError(f"task {task_id} already has an authorization; run finish or deactivate it")
    marker = failed_finish_marker(Path(str(record["_path"])).parent, recorded_base)
    if record.get("outcome") != "blocked" or marker is None or record.get("failed_finish") != marker:
        raise IsolationError(
            f"task {task_id} has no saved failed Verify from finish in this attempt; use the full retry")
    dispatch_driver.update_state(record, reauthorizations=[
        *record.get("reauthorizations", []),
        {"at": dispatch_driver.now(), "reason": reason, "verify_sha256": marker["verify_sha256"]}])
    created = run_git(primary, "update-ref", ref, recorded_base, "0" * len(recorded_base))
    if created.returncode != 0:
        raise IsolationError("could not record task authorization")
    return {"agent": agent, "base": resolved_base, "status": "in-progress",
            "task_branch": branch, "task_file": task_file, "worktree": str(sidecar),
            "reauthorized": True, "reason": reason}


def _write_native_member_dispatch_record(coordinator: Path, activation: Dict[str, object]) -> None:
    try:
        if __package__:
            from . import dispatch_driver
        else:
            import dispatch_driver
    except ImportError:
        return
    dispatch_driver.record_native_member_activation(coordinator, activation)


def _hotfix_snapshot_tree(primary: Path) -> str:
    """Tree of the primary's complete working tree via a temporary index."""
    with tempfile.TemporaryDirectory() as temporary:
        env = dict(os.environ, GIT_INDEX_FILE=str(Path(temporary) / "index"))
        for arguments in (("read-tree", "HEAD"), ("add", "-A"), ("write-tree",)):
            completed = subprocess.run(("git", "-C", str(primary), *arguments), env=env,
                                       encoding="utf-8", errors="replace", capture_output=True)
            if completed.returncode:
                raise IsolationError(
                    f"git {' '.join(arguments)} failed: {completed.stderr.strip()}")
        return completed.stdout.strip()


def _hotfix_task_file(primary: Path, task_id: str) -> str:
    tasks_dir = primary / ".project" / "tasks"
    matches = sorted(tasks_dir.glob(f"{task_id}-*.md")) if tasks_dir.is_dir() else []
    exact = tasks_dir / f"{task_id}.md"
    if exact.is_file() and not exact.is_symlink():
        matches = [exact]
    if len(matches) != 1 or not matches[0].is_file() or matches[0].is_symlink():
        raise IsolationError(f"task file for {task_id} is missing or ambiguous")
    return matches[0].relative_to(primary).as_posix()


def _append_task_log(primary: Path, task_file: str, line: str) -> None:
    path = primary / task_file
    text = path.read_text(encoding="utf-8")
    if not text.endswith("\n"):
        text += "\n"
    _common.atomic_write(path, text + line + "\n")


def runtime_hotfix(
    primary: Path,
    task_id: str,
    runtime_digest: str,
    authority: str,
) -> Dict[str, object]:
    """Authorize a runtime hotfix for one active serial task and re-verify it (#480).

    The replacement runtime must be published in the shared store; the
    authorization, the exact task/base/digest identities, and the re-run
    Verify all stay explicit, and no unrelated change may slip into the
    landing. This command validates the replacement runtime, re-runs the
    task's Verify in a fresh verify sidecar at the recorded base, and on
    success records the receipt twice: as a blob behind the guard-owned
    runtime-hotfix ref (the authority an agent cannot forge) and as a Log
    line in the task file (the provenance a reader sees). Only a Log line
    whose identical twin the ref holds later admits `.gsd-path/runtime.json`
    into that task's landing; a failing re-run refuses the hotfix before
    either record is written.
    """
    primary = require_directory(primary, "primary worktree")
    task_id = validate_task_id(task_id)
    authority = authority.strip()
    if not authority or authority.splitlines() != [authority]:
        raise IsolationError("runtime-hotfix requires the authorizing ruling as one line of text")
    try:
        import runtime_store
        import status_runtime
    except ImportError:  # pragma: no cover - package import used by tests
        from scripts import runtime_store, status_runtime
    from datetime import date as _date
    task_file = _hotfix_task_file(primary, task_id)
    task_text, _ = _read_task_text(primary / task_file)
    fields, error = task_frontmatter(task_text)
    if error or fields is None:
        raise IsolationError(error or f"unreadable task frontmatter: {task_file}")
    if fields.get("status") != "in-progress":
        raise IsolationError(
            f"runtime-hotfix applies to an active task; {task_id} is {fields.get('status')}")
    if str(fields.get("worktree", "")) not in ("", "null") and Path(
            str(fields.get("worktree"))).resolve() != primary.resolve():
        raise IsolationError(
            "runtime-hotfix applies to a serial task working in the primary; "
            f"{task_id} records another worktree")
    recorded_base = fields.get("base")
    if not isinstance(recorded_base, str) or not re.fullmatch(r"[0-9a-f]{40}", recorded_base):
        raise IsolationError(f"{task_id} records no full base; the hotfix cannot be bound")
    command = _common.task_verify_command(task_text)
    if not command:
        raise IsolationError(f"{task_id} has no Verify command to re-run")
    new_digest = runtime_digest.strip().lower()
    if re.fullmatch(r"[0-9a-f]{64}", new_digest) is None:
        raise IsolationError("--runtime must be the 64-hex digest of a published runtime")
    manifest_path = status_runtime.runtime_home() / new_digest / "manifest.json"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise IsolationError(
            f"runtime {new_digest} is not published in the store: {error}"
        ) from error
    try:
        status_runtime.validate_runtime({
            "schema": status_runtime.RUNTIME_SCHEMA,
            "version": str(manifest.get("version", "")),
            "digest": new_digest,
        })
        declaration = status_runtime.declaration(primary)
    except (OSError, ValueError) as error:
        raise IsolationError(f"runtime-hotfix refused: {error}") from error
    old_digest = str(declaration.get("digest", ""))
    if old_digest == new_digest:
        raise IsolationError("runtime-hotfix requires a different runtime than the pinned one")
    sidecar = ensure_verify_sidecar(
        primary, recorded_base, verify_branch_name(f"runtime-hotfix-{task_id}")
    )
    sidecar_path = Path(str(sidecar["worktree"]))
    reproduce_verify_sidecar(sidecar_path, _hotfix_snapshot_tree(primary))
    # The re-run must prove the task under the REPLACEMENT runtime: write the
    # new declaration into the sidecar's pin before Verify runs (#480). The
    # primary's pin stays untouched; sidecar effects are the point of the
    # sidecar.
    sidecar_pin = sidecar_path / RUNTIME_PIN
    sidecar_pin.parent.mkdir(parents=True, exist_ok=True)
    _common.atomic_write(sidecar_pin, json.dumps({
        "schema": status_runtime.RUNTIME_SCHEMA,
        "version": str(manifest.get("version", "")),
        "digest": new_digest,
    }, indent=2, sort_keys=True) + "\n")
    completed = subprocess.run(
        ("sh", "-c", command), cwd=str(sidecar_path),
        encoding="utf-8", errors="replace", capture_output=True,
    )
    clean_verify(primary, sidecar_path, recorded_base, str(sidecar["branch"]))
    retire(primary, sidecar_path, str(sidecar["branch"]), False)
    if completed.returncode != 0:
        raise IsolationError(
            f"{task_id} Verify failed in the hotfix sidecar; the hotfix is refused")
    receipt = (
        f"- {_date.today().isoformat()} — runtime-hotfix: task {task_id} "
        f"base {recorded_base} runtime {old_digest} -> {new_digest} "
        f"authorized by {authority}"
    )
    blob = run_git(primary, "hash-object", "-w", "--stdin", input=receipt[2:])
    if blob.returncode != 0:
        raise IsolationError("runtime-hotfix could not record its receipt blob")
    created = run_git(
        primary, "update-ref", runtime_hotfix_ref(task_id, recorded_base),
        blob.stdout.strip(),
    )
    if created.returncode != 0:
        raise IsolationError("runtime-hotfix could not record its authorization ref")
    _append_task_log(primary, task_file, receipt)
    return {
        "task": task_id,
        "base": recorded_base,
        "old_runtime": old_digest,
        "new_runtime": new_digest,
        "receipt": receipt,
        "authorization_ref": runtime_hotfix_ref(task_id, recorded_base),
    }


def _deactivation_target(worktree: Path, task_id: str, task_branch: str) -> Tuple[Path, str]:
    worktree = require_directory(worktree, "task worktree")
    if worktree_root(worktree) != worktree:
        raise IsolationError(f"task worktree is not its Git root: {worktree}")
    task_id = validate_task_id(task_id)
    expected_branch = task_branch_name(task_id)
    if (
        task_branch != expected_branch
        or require_attached(worktree) != expected_branch
    ):
        raise IsolationError("task deactivation branch does not match the task worktree")
    return worktree, task_id


def deactivate_task(
    worktree: Path, task_id: str, task_branch: str
) -> Dict[str, object]:
    worktree, task_id = _deactivation_target(worktree, task_id, task_branch)
    _delete_task_authorization(worktree, task_branch)
    return {
        "status": "deactivated",
        "task_branch": task_branch,
        "task_id": task_id,
        "worktree": str(worktree),
    }


def reject_task(worktree: Path, task_id: str, task_branch: str) -> Dict[str, object]:
    """Deactivate on the operator's decision: the attempt can never be reauthorized (#572).

    `finish` calls deactivate_task instead. The rejection is saved before the ref is
    deleted, also when the ref is already gone; when it cannot be saved, the ref stays.
    """
    worktree, task_id = _deactivation_target(worktree, task_id, task_branch)
    try:
        with contextlib.ExitStack() as locks:
            for ledger in sorted({state.parents[2] for state, _ in _isolate_attempts(worktree, task_id)}):
                locks.enter_context(_common.exclusive_lock(ledger / "driver.lock", blocking=False))
            for state, record in _isolate_attempts(worktree, task_id):  # read again under the lock
                if not record.get("deactivated_at"):
                    record["deactivated_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
                    _common.atomic_write(state, json.dumps(record, indent=2, sort_keys=True) + "\n")
            return deactivate_task(worktree, task_id, task_branch)
    except BlockingIOError as error:
        raise IsolationError("another dispatch_driver invocation holds the lock") from error
    except OSError as error:
        raise IsolationError(f"could not save the rejection of {task_id}: {error}") from error


def _landed_task_text(text: str, base: str) -> str:
    head, body = split_frontmatter(text)
    values = {**LANDED_FIELDS, "base": base}
    found = set()
    lines = []
    for line in head:
        key = line.split(":", 1)[0]
        if key in values:
            if key in found:
                raise IsolationError(f"task frontmatter repeats {key}")
            if key == "base":
                recorded_base = _unquote(line.split(":", 1)[1])
                if recorded_base not in {"null", base}:
                    raise IsolationError(
                        "task frontmatter base must be null or match landing base"
                    )
            found.add(key)
            lines.append(f"{key}: {values[key]}")
        else:
            lines.append(line)
    missing = sorted(values.keys() - found)
    if missing:
        raise IsolationError("task frontmatter missing landing fields: " + ", ".join(missing))
    return "---\n" + "\n".join(lines) + "\n---\n" + body


def _read_regular_file(path: Path) -> tuple[bytes, int]:
    descriptor = -1
    try:
        initial = path.lstat()
        if not stat.S_ISREG(initial.st_mode):
            raise IsolationError(f"task path is not a regular file: {path}")
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        metadata = os.fstat(descriptor)
        current = path.lstat()
        initial_identity = (initial.st_dev, initial.st_ino)
        opened_identity = (metadata.st_dev, metadata.st_ino)
        current_identity = (current.st_dev, current.st_ino)
        if (
            not stat.S_ISREG(metadata.st_mode)
            or not stat.S_ISREG(current.st_mode)
            or initial_identity != opened_identity
            or current_identity != opened_identity
        ):
            raise IsolationError(f"task path is not a regular file: {path}")
        with os.fdopen(descriptor, "rb") as stream:
            descriptor = -1
            return stream.read(), stat.S_IMODE(metadata.st_mode)
    except OSError as error:
        raise IsolationError(f"task path is not a regular file: {path}") from error
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def _read_task_text(path: Path) -> tuple[str, int]:
    data, mode = _read_regular_file(path)
    try:
        return data.decode("utf-8"), mode
    except UnicodeDecodeError as error:
        raise IsolationError(f"task file is not UTF-8: {path}") from error


def _replace_regular_file(path: Path, data: bytes, mode: int) -> None:
    descriptor = -1
    temporary_path: Optional[Path] = None
    try:
        descriptor, temporary_name = tempfile.mkstemp(
            dir=path.parent, prefix=f".{path.name}."
        )
        temporary_path = Path(temporary_name)
        os.chmod(temporary_path, mode)
        with os.fdopen(descriptor, "wb") as stream:
            descriptor = -1
            stream.write(data)
        os.replace(temporary_path, path)
        temporary_path = None
    except OSError as error:
        raise IsolationError(f"could not replace task file {path}: {error}") from error
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def stamp_task_landed(task_path: Path, base: str) -> None:
    """Write the orchestrator-owned landing state into the task frontmatter."""
    text, mode = _read_task_text(task_path)
    _replace_regular_file(
        task_path, _landed_task_text(text, base).encode("utf-8"), mode
    )


def block_serial_task(
    primary: Path, task_file: str, task_id: str, base: str
) -> Dict[str, str]:
    """Record an explicit blocked result on its still-active serial task."""
    primary = require_directory(primary, "primary worktree")
    if worktree_root(primary) != primary:
        raise IsolationError(f"primary is not its Git root: {primary}")
    normalized_task = relative_posix(task_file)
    if not normalized_task.startswith(".project/tasks/"):
        raise IsolationError("serial task file must stay under .project/tasks/")
    task_id = validate_task_id(task_id)
    expected_base = require_commit(primary, require_full_sha(base))
    task_path = _real_file(primary, normalized_task, "serial task file")
    text, mode = _read_task_text(task_path)
    fields, error = task_frontmatter(text)
    if error or fields is None:
        raise IsolationError(error or "serial task frontmatter is unreadable")
    if fields.get("id") != task_id:
        raise IsolationError("serial task id changed before blocked result")
    if fields.get("status") not in {"in-progress", "blocked"}:
        raise IsolationError("serial task is no longer active")
    if fields.get("base") != expected_base:
        raise IsolationError("serial task base changed before blocked result")
    if fields.get("task_branch") != "null":
        raise IsolationError("serial task records a task branch")
    recorded_worktree = fields.get("worktree")
    if not isinstance(recorded_worktree, str) or Path(recorded_worktree).resolve() != primary:
        raise IsolationError("serial task worktree changed before blocked result")

    if fields.get("status") == "blocked":
        return {"task_id": task_id, "task_file": normalized_task,
                "base": expected_base, "status": "blocked"}

    head, body = split_frontmatter(text)
    replaced = False
    lines = []
    for line in head:
        if _frontmatter_key(line) == "status":
            if replaced:
                raise IsolationError("serial task frontmatter repeats status")
            replaced = True
            lines.append("status: blocked")
        else:
            lines.append(line)
    if not replaced:
        raise IsolationError("serial task frontmatter is missing status")
    _replace_regular_file(
        task_path, ("---\n" + "\n".join(lines) + "\n---\n" + body).encode("utf-8"), mode
    )
    return {"task_id": task_id, "task_file": normalized_task,
            "base": expected_base, "status": "blocked"}


def _restore_landing_state(
    worktree: Path, task_path: Path, task_bytes: bytes, task_mode: int, index_tree: str
) -> None:
    errors = []
    try:
        _replace_regular_file(task_path, task_bytes, task_mode)
    except IsolationError as error:
        errors.append(str(error))
    restored = run_git(worktree, "read-tree", index_tree)
    if restored.returncode != 0:
        errors.append((restored.stderr or restored.stdout).strip() or "index restore failed")
    if errors:
        raise IsolationError("could not restore landing state: " + "; ".join(errors))


def _restore_rejected_commit(
    repo: Path, commit: str, parent: str, worktree_tree: str
) -> None:
    if current_sha(repo) != commit:
        raise IsolationError("HEAD moved after the rejected landing commit")
    moved = run_git(repo, "update-ref", "HEAD", parent, commit)
    if moved.returncode != 0:
        detail = (moved.stderr or moved.stdout).strip() or "could not restore HEAD"
        raise IsolationError(detail)
    restored = run_git(repo, "read-tree", "--reset", "-u", worktree_tree)
    if restored.returncode != 0:
        detail = (
            (restored.stderr or restored.stdout).strip()
            or "could not restore the verified tree"
        )
        raise IsolationError(detail)


def _stamp_and_commit(
    worktree: Path,
    base: str,
    subject: str,
    task_file: str,
    allowed: Set[str],
    tolerated: Set[str] = frozenset(),
) -> tuple[str, Dict[str, Optional[tuple[str, str]]]]:
    task_path = worktree / task_file
    task_text, task_mode = _read_task_text(task_path)
    task_bytes = task_text.encode("utf-8")
    stamped_text = _landed_task_text(task_text, base)
    stamped = stamped_text.encode("utf-8")
    _, landing_error = _landing_state(
        worktree,
        base,
        task_file,
        stamped_text,
        subject,
        allowed,
        clean_after=True,
    )
    if landing_error:
        raise IsolationError(landing_error)
    pending = uncommitted_paths(worktree)
    if stamped != task_bytes:
        pending.add(task_file)
    # A runtime hotfix receipt for exactly this task and base admits the
    # runtime pin path into this landing — nothing else does (#480).
    hotfix_allowed = runtime_hotfix_allowed_paths(worktree, task_text, task_file, base)
    validate_allowed_changes(worktree, base, pending, allowed | hotfix_allowed, tolerated)
    original_head = current_sha(worktree)
    index_tree = git_output(worktree, "write-tree")
    try:
        _replace_regular_file(task_path, stamped, task_mode)
        body = task_commit_body(task_file, uncommitted_paths(worktree) - tolerated, base)
        commit, verified_tree, verified_delta = commit_allowed_changes(
            worktree, base, subject, allowed, body, tolerated
        )
        proof_error = _landing_commit_proof_error(
            worktree,
            commit,
            original_head,
            task_file,
            base,
            allowed,
            verified_delta,
        )
        if proof_error:
            try:
                _restore_rejected_commit(
                    worktree, commit, original_head, verified_tree
                )
            except IsolationError as restore_error:
                raise IsolationError(
                    f"landing commit proof failed: {proof_error}; {restore_error}"
                ) from restore_error
            raise IsolationError(f"landing commit proof failed: {proof_error}")
        return commit, verified_delta
    except BaseException as error:
        if current_sha(worktree) != original_head:
            raise IsolationError(
                f"landing failed after HEAD changed; refusing rollback: {error}"
            ) from error
        try:
            _restore_landing_state(
                worktree, task_path, task_bytes, task_mode, index_tree
            )
        except IsolationError as restore_error:
            raise IsolationError(f"{error}; {restore_error}") from error
        raise
def land(
    primary: Path,
    source: Path,
    base: str,
    task_id: str,
    title: str,
    task_file: str,
    allow_paths: Sequence[str],
) -> Dict[str, object]:
    primary = require_directory(primary, "primary worktree")
    source = require_directory(source, "source worktree")
    if worktree_root(primary) != primary:
        raise IsolationError(f"primary is not its Git root: {primary}")
    if worktree_root(source) != source:
        raise IsolationError(f"source is not its Git root: {source}")
    if common_git_dir(primary) != common_git_dir(source):
        raise IsolationError("source worktree belongs to another repository")
    # The source holds the task's own .gitignore edits, so a task that anchors a rule can land.
    ignore_error = _common.project_ignore_error(source)
    if ignore_error:
        raise IsolationError(ignore_error)
    bound = require_bound(primary)
    source_branch = require_attached(source)
    resolved_base = require_commit(primary, require_full_sha(base))
    validate_task_id(task_id)
    try:
        subject = task_commit_subject(task_id, title)
    except ValueError as error:
        raise IsolationError(str(error)) from error
    allowed = {relative_posix(task_file)}
    for path in allow_paths:
        allowed.add(relative_posix(path))
    # A runtime-hotfix receipt for exactly this task and base admits the
    # runtime pin path into this landing — nothing else does (#480).
    task_text, _ = _read_task_text(primary / relative_posix(task_file))
    allowed |= runtime_hotfix_allowed_paths(
        primary, task_text, relative_posix(task_file), resolved_base)
    serial = source == primary
    if serial:
        if source_branch != bound:
            raise IsolationError("serial landing requires the bound branch")
        if current_sha(primary) != resolved_base:
            raise IsolationError("serial landing requires HEAD to equal the recorded base")
        commit, _ = _stamp_and_commit(
            primary,
            resolved_base,
            subject,
            relative_posix(task_file),
            allowed,
            BOOKKEEPING_PATHS,
        )
        return {
            "bound_branch": bound,
            "commit": commit,
            "mode": "serial",
            "source_commit": commit,
            "subject": subject,
        }
    expected_branch = task_branch_name(task_id)
    if source_branch != expected_branch:
        raise IsolationError(
            f"source branch is {source_branch}, expected {expected_branch}"
        )
    if require_attached(primary) != bound:
        raise IsolationError("primary left the bound branch")
    dirty = sorted(uncommitted_paths(primary) - BOOKKEEPING_PATHS)
    if dirty:
        raise IsolationError(
            "primary worktree is dirty; refusing to cherry-pick: "
            + ", ".join(dirty)
            + "; commit or remove those paths in the primary worktree first"
        )
    source_dirty = bool(uncommitted_paths(source))
    if source_dirty:
        if current_sha(source) != resolved_base:
            raise IsolationError("dirty parallel source HEAD must equal the recorded base")
        source_commit, source_delta = _stamp_and_commit(
            source, resolved_base, subject, relative_posix(task_file), allowed
        )
    else:
        source_commit = current_sha(source)
        if source_commit == resolved_base:
            raise IsolationError("no changes to land")
        source_delta = _tree_delta(source, resolved_base, source_commit)
    source_parent, parent_error = _single_parent(source, source_commit)
    if parent_error or source_parent != resolved_base:
        raise IsolationError(
            parent_error or "clean parallel source commit parent must equal the recorded base"
        )
    if uncommitted_paths(source):
        raise IsolationError("source worktree is dirty after creating the task commit")
    source_body = git_output(source, "log", "-1", "--format=%b", source_commit)
    _, proof_error = _prove_task_commit(
        source,
        source_commit,
        source_body,
        relative_posix(task_file),
        resolved_base,
        None,
        allowed,
    )
    if proof_error:
        raise IsolationError(f"source commit body/task proof failed: {proof_error}")
    landing_parent = current_sha(primary)
    picked = run_git(primary, "cherry-pick", source_commit)
    if picked.returncode != 0:
        run_git(primary, "cherry-pick", "--abort")
        if git_output(primary, "status", "--porcelain"):
            raise IsolationError("cherry-pick failed and primary is not clean after abort")
        if require_attached(primary) != bound:
            raise IsolationError("cherry-pick failed and primary is no longer on the bound branch")
        detail = (picked.stderr or picked.stdout).strip() or "cherry-pick conflict"
        raise IsolationError(f"conflict: {detail}")
    commit = current_sha(primary)
    proof_error = _landing_commit_proof_error(
        primary,
        commit,
        landing_parent,
        relative_posix(task_file),
        resolved_base,
        allowed,
        source_delta,
    )
    if proof_error:
        try:
            _restore_rejected_commit(
                primary, commit, landing_parent, landing_parent
            )
        except IsolationError as restore_error:
            raise IsolationError(
                f"landing commit proof failed: {proof_error}; {restore_error}"
            ) from restore_error
        raise IsolationError(f"landing commit proof failed: {proof_error}")
    return {
        "bound_branch": bound,
        "commit": commit,
        "mode": "parallel",
        "source_commit": source_commit,
        "subject": subject,
    }


def git_text(repo: Path, *arguments: str) -> str:
    result = run_git(repo, *arguments)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip() or "git command failed"
        raise IsolationError(detail)
    return result.stdout


def _tree_delta(
    repo: Path, before: str, after: str
) -> Dict[str, Optional[tuple[str, str]]]:
    raw = git_text(
        repo,
        "diff",
        "--raw",
        "--no-abbrev",
        "--no-renames",
        "-z",
        before,
        after,
        "--",
    )
    records = raw.split("\0")
    if records and records[-1] == "":
        records.pop()
    if len(records) % 2:
        raise IsolationError("could not parse tree delta")
    delta: Dict[str, Optional[tuple[str, str]]] = {}
    for metadata, path in zip(records[0::2], records[1::2]):
        fields = metadata.split()
        if (
            len(fields) != 5
            or not fields[0].startswith(":")
            or not path
            or path in delta
        ):
            raise IsolationError("could not parse tree delta")
        mode = fields[1]
        oid = fields[3]
        delta[path] = None if mode == "000000" else (mode, oid)
    return delta


def _frontmatter_key(line: str) -> Optional[str]:
    match = FIELD_PATTERN.match(line)
    return match.group("key") if match is not None else None


def _single_parent(repo: Path, sha: str) -> tuple[Optional[str], Optional[str]]:
    parents = git_output(repo, "show", "-s", "--format=%P", sha).split()
    if len(parents) != 1:
        return None, "task commit must have exactly one parent"
    return parents[0], None


def _immutable_frontmatter(lines: Sequence[str]) -> list[str]:
    return [line for line in lines if _frontmatter_key(line) not in LANDING_MUTABLE_FIELDS]


def _landing_transition_error(
    before_head: Sequence[str],
    after_head: Sequence[str],
    before_fields: Dict[str, object],
    after_fields: Dict[str, object],
    base: str,
) -> Optional[str]:
    for key in LANDING_MUTABLE_FIELDS:
        if sum(_frontmatter_key(line) == key for line in before_head) != 1:
            return f"base task frontmatter must contain one {key} field"
        if sum(_frontmatter_key(line) == key for line in after_head) != 1:
            return f"landed task frontmatter must contain one {key} field"
    if _immutable_frontmatter(after_head) != _immutable_frontmatter(before_head):
        return "task frontmatter changes fields outside landing metadata"
    if before_fields.get("status") == "done":
        return "base task is already done"
    expected = {**LANDED_FIELDS, "base": base}
    for key, value in expected.items():
        if after_fields.get(key) != value:
            return f"landed task frontmatter has invalid {key}"
    agent = after_fields.get("agent")
    if not isinstance(agent, str) or agent in {"", "null"}:
        return "landed task frontmatter has no assigned agent"
    return None


def _declared_task_paths(
    fields: Dict[str, object],
) -> tuple[Optional[Set[str]], Optional[str]]:
    raw_files = fields.get("files")
    if not isinstance(raw_files, list) or not all(
        isinstance(item, str) for item in raw_files
    ):
        return None, "base task frontmatter has invalid files"
    try:
        return {relative_posix(item) for item in raw_files}, None
    except IsolationError as error:
        return None, str(error)


def _tree_blob_map(repo: Path, revision: str) -> Dict[str, tuple[str, str, str]]:
    """{path: (mode, type, oid)} for one commit's full tree."""
    mapping: Dict[str, tuple[str, str, str]] = {}
    for entry in git_output(
        repo, "ls-tree", "-r", "-z", revision
    ).split("\0"):
        if not entry:
            continue
        meta, separator, name = entry.partition("\t")
        if not separator:
            continue
        parts = meta.split()
        if len(parts) == 3:
            mapping[name] = (parts[0], parts[1], parts[2])
    return mapping


def _regular_blob_oid(repo: Path, revision: str, path: str) -> str:
    # A full-sha revision addresses immutable content: the listing answers
    # once per run (#469). Moving names are never cached, but within one
    # read-only run HEAD is the entrypoint's recorded head, so resolve it.
    if revision == "HEAD":
        recorded = _RECOVERY_MEMO.get(("head-sha", str(repo)))
        if isinstance(recorded, str):
            # Every task compares against the same run head: one full listing
            # answers all of them (#469).
            map_key = ("head-tree", str(repo), recorded)
            if map_key not in _RECOVERY_MEMO:
                _RECOVERY_MEMO[map_key] = _tree_blob_map(repo, recorded)
            mapping = _RECOVERY_MEMO[map_key]
            assert isinstance(mapping, dict)
            entry = mapping.get(path)
            if entry is None or entry[1] != "blob" or entry[0] not in {"100644", "100755"}:
                raise IsolationError(f"task path is not a regular file in HEAD: {path}")
            return entry[2]
    key = ("blob-oid", str(repo), revision, path)
    if _FULL_SHA.fullmatch(revision) is not None and key in _RECOVERY_MEMO:
        return str(_RECOVERY_MEMO[key])
    entries = git_output(repo, "ls-tree", revision, "--", path).splitlines()
    if len(entries) != 1:
        raise IsolationError(f"task path is not a regular file in {revision}: {path}")
    parts = entries[0].split(maxsplit=3)
    if len(parts) != 4 or parts[0] not in {"100644", "100755"} or parts[1] != "blob":
        raise IsolationError(f"task path is not a regular file in {revision}: {path}")
    if _FULL_SHA.fullmatch(revision) is not None:
        _RECOVERY_MEMO[key] = parts[2]
    return parts[2]


def _base_task_contract(
    repo: Path, base: str, task_file: str
) -> tuple[list[str], str, Dict[str, object], Set[str]]:
    _regular_blob_oid(repo, base, task_file)
    text = git_text(repo, "show", f"{base}:{task_file}")
    head, body = split_frontmatter(text)
    fields, error = task_frontmatter(text)
    if error or fields is None:
        raise IsolationError(error or "base task frontmatter is unreadable")
    files, files_error = _declared_task_paths(fields)
    if files_error or files is None:
        raise IsolationError(files_error or "base task files are unreadable")
    return head, body, fields, {task_file, *files}


def _clean_task_text(repo: Path, path: str, text: str) -> str:
    oid = _clean_blob_oid(repo, path, text, write=True)
    return git_text(repo, "cat-file", "blob", oid)


def _normalize_newlines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _landing_state(
    repo: Path,
    base: str,
    task_file: str,
    after_text: str,
    subject: str,
    allowed: Optional[Set[str]],
    *,
    clean_after: bool = False,
) -> tuple[Optional[Set[str]], Optional[str]]:
    try:
        before_head, before_body, before_fields, contract_paths = _base_task_contract(
            repo, base, task_file
        )
        if clean_after:
            after_text = _clean_task_text(repo, task_file, after_text)
        after_head, after_body = split_frontmatter(after_text)
    except IsolationError as error:
        return None, str(error)
    after_fields, after_error = task_frontmatter(after_text)
    if after_error or after_fields is None:
        return contract_paths, after_error or "landed task frontmatter is unreadable"
    try:
        expected_subject = task_commit_subject(
            str(before_fields.get("id", "")), str(before_fields.get("title", ""))
        )
    except ValueError as error:
        return contract_paths, str(error)
    if subject != expected_subject:
        return (
            contract_paths,
            f"source commit subject is {subject!r}, expected {expected_subject!r}",
        )
    # The runtime pin path joins only with a matching hotfix receipt (#480).
    receipt_allowed = runtime_hotfix_allowed_paths(repo, after_text, task_file, base)
    comparable = allowed - receipt_allowed if allowed is not None else None
    if comparable is not None and comparable != contract_paths:
        missing = sorted(contract_paths - comparable)
        extra = sorted(comparable - contract_paths)
        details = []
        if missing:
            details.append("missing " + ", ".join(missing))
        if extra:
            details.append("extra " + ", ".join(extra))
        return (
            contract_paths,
            "landing allow-list differs from the base task: " + "; ".join(details),
        )
    transition_error = _landing_transition_error(
        before_head, after_head, before_fields, after_fields, base
    )
    if transition_error:
        return contract_paths, transition_error
    if not _normalize_newlines(after_body).startswith(
        _normalize_newlines(before_body)
    ):
        return contract_paths, "task file body is not append-only"
    return contract_paths, None


def _landing_retry_error(
    repo: Path, base: str, task_file: str, task_text: str, subject: str
) -> Optional[str]:
    contract_paths, error = _landing_state(
        repo, base, task_file, task_text, subject, None
    )
    if error or contract_paths is None:
        return error or "base task contract is unreadable"
    pending = uncommitted_paths(repo)
    if task_file not in pending:
        return "interrupted landing does not retain the task change"
    try:
        validate_allowed_changes(repo, base, pending, contract_paths, BOOKKEEPING_PATHS)
    except IsolationError as validation_error:
        return str(validation_error)
    return None


def _prove_task_commit(
    repo: Path,
    sha: str,
    body: str,
    task_file: str,
    expected_base: str,
    current_task_text: Optional[str],
    allowed: Optional[Set[str]] = None,
    compare_head: bool = True,
) -> tuple[Optional[str], Optional[str]]:
    """Return (base, None) when `sha` is this task's landing commit, else (None, reason)."""
    base = next((line[6:].strip() for line in body.splitlines() if line.startswith("Base: ")), None)
    if not base:
        return None, "body has no Base: field"
    if base != expected_base:
        return None, "body Base: differs from the task's recorded base"
    parent, parent_error = _single_parent(repo, sha)
    if parent_error or parent is None:
        return None, parent_error or "task commit parent is unreadable"
    if run_git(repo, "merge-base", "--is-ancestor", base, parent).returncode != 0:
        return None, "commit does not descend from its Base:"
    try:
        after_oid = _regular_blob_oid(repo, sha, task_file)
        after_text = git_text(repo, "show", f"{sha}:{task_file}")
    except IsolationError as error:
        return None, str(error)
    subject = git_output(repo, "log", "-1", "--format=%s", sha)
    contract_paths, landing_error = _landing_state(
        repo, base, task_file, after_text, subject, allowed
    )
    if contract_paths is None:
        return None, landing_error or "base task contract is unreadable"
    changed = set(
        git_output(
            repo, "diff-tree", "--no-commit-id", "--name-only", "-r", sha
        ).splitlines()
    )
    if task_file not in changed:
        return None, "commit does not touch the task file"
    committed_pin = None
    if RUNTIME_PIN in changed:
        shown = run_git(repo, "show", f"{sha}:{RUNTIME_PIN}")
        committed_pin = shown.stdout if shown.returncode == 0 else ""
    stray = undeclared_paths(
        repo, base, changed,
        contract_paths | runtime_hotfix_allowed_paths(
            repo, after_text, task_file, base, pin_text=committed_pin))
    if stray:
        return None, f"commit touches undeclared paths: {', '.join(stray)}"
    if landing_error:
        return None, landing_error
    if body != task_commit_body(task_file, changed, base).strip():
        return None, "body Task:/Files: fields do not match the changed paths"
    if current_task_text is not None:
        try:
            current_oid = _clean_blob_oid(
                repo, task_file, current_task_text, write=False
            )
            current_head_oid = (
                _regular_blob_oid(repo, "HEAD", task_file)
                if compare_head
                else after_oid
            )
        except IsolationError as error:
            return None, str(error)
        if after_oid != current_head_oid or after_oid != current_oid:
            return None, "current done task differs from its landing commit"
    return base, None


def _landing_commit_proof_error(
    repo: Path,
    commit: str,
    expected_parent: str,
    task_file: str,
    expected_base: str,
    allowed: Set[str],
    expected_delta: Dict[str, Optional[tuple[str, str]]],
) -> Optional[str]:
    parent, parent_error = _single_parent(repo, commit)
    if parent_error or parent != expected_parent:
        return parent_error or "landing commit parent differs from the pre-landing HEAD"
    try:
        current_task_text, _ = _read_task_text(repo / task_file)
        body = git_output(repo, "log", "-1", "--format=%b", commit)
    except IsolationError as error:
        return str(error)
    _, proof_error = _prove_task_commit(
        repo,
        commit,
        body,
        task_file,
        expected_base,
        current_task_text,
        allowed,
    )
    if proof_error:
        return proof_error
    try:
        actual_delta = _tree_delta(repo, expected_parent, commit)
    except IsolationError as error:
        return str(error)
    if actual_delta != expected_delta:
        return "landing commit tree differs from the verified changes"
    pending = uncommitted_paths(repo) - BOOKKEEPING_PATHS
    if pending:
        return "landing left uncommitted paths: " + ", ".join(sorted(pending))
    return None


def _task_branch_proof_error(
    repo: Path, branch: str, base: str, landed_commit: str
) -> Optional[str]:
    branch_commit = require_commit(repo, branch)
    branch_parent, branch_parent_error = _single_parent(repo, branch_commit)
    if branch_parent_error or branch_parent != base:
        return branch_parent_error or "retained task branch parent differs from Base:"
    landed_parent, landed_parent_error = _single_parent(repo, landed_commit)
    if landed_parent_error or landed_parent is None:
        return landed_parent_error or "landing commit parent is unreadable"
    if run_git(repo, "merge-base", "--is-ancestor", base, landed_parent).returncode != 0:
        return "landing commit does not descend from Base:"
    branch_subject = git_output(repo, "log", "-1", "--format=%s", branch_commit)
    landed_subject = git_output(repo, "log", "-1", "--format=%s", landed_commit)
    branch_body = git_output(repo, "log", "-1", "--format=%b", branch_commit)
    landed_body = git_output(repo, "log", "-1", "--format=%b", landed_commit)
    if branch_subject != landed_subject or branch_body != landed_body:
        return "retained task branch message differs from the landing commit"
    try:
        branch_delta = _tree_delta(repo, base, branch_commit)
        landed_delta = _tree_delta(repo, landed_parent, landed_commit)
    except IsolationError as error:
        return str(error)
    if branch_delta != landed_delta:
        return "retained task branch differs from the landing commit"
    return None


def only_missing_files(worktree: Path) -> bool:
    """True when the only difference of a worktree from its HEAD is tracked files that are missing.

    An untracked or a gitignored file is content that Git does not have, so it makes this False.
    """
    status = run_git(worktree, "status", "--porcelain", "--untracked-files=all", "--ignored=matching")
    lines = status.stdout.splitlines()
    return status.returncode == 0 and bool(lines) and all(line.startswith(" D") for line in lines)


def holds_only_landed_files(repo: Path, path: Path, commits: Sequence[str]) -> bool:
    """True when `path` is a directory, not a usable worktree, that holds only files of `commits`.

    Each file must be the same blob at the same path in one of the commits, so the removal of
    the directory loses nothing that Git does not have. A check that cannot be done is False.
    """

    def unreadable(error: OSError) -> None:
        raise error

    try:
        if path.is_symlink() or not path.is_dir() or path.resolve() != path:
            return False
        root = run_git(path, "rev-parse", "--show-toplevel")
        if root.returncode == 0 and Path(root.stdout.strip()).resolve() == path:
            return False
        files = []
        for folder, folders, names in os.walk(path, onerror=unreadable):
            if any(os.path.islink(os.path.join(folder, name)) for name in folders):
                return False
            files += [os.path.join(folder, name) for name in names]
        # What a removal left of the worktree link is not content.
        files = [name for name in files if name != str(path / ".git")]
        if not all(stat.S_ISREG(os.lstat(name).st_mode) for name in files):
            return False
        known = {
            entry.split(" ", 2)[2]
            for commit in commits
            for entry in git_text(repo, "ls-tree", "-r", "-z", commit).split("\0")
            if entry
        }
        hashed = run_git(repo, "hash-object", "--stdin-paths", input="".join(f"{name}\n" for name in files))
    except (OSError, IsolationError):
        return False
    hashes = hashed.stdout.split()
    return hashed.returncode == 0 and len(hashes) == len(files) and all(
        f"{sha}\t{Path(name).relative_to(path).as_posix()}" in known for sha, name in zip(hashes, files)
    )


def _worktree_report(
    primary: Path, path: Path, expected_branch: str
) -> tuple[Optional[Dict[str, object]], Optional[str]]:
    if not os.path.lexists(path):
        return None, None
    if path.is_symlink() or not path.is_dir() or path.resolve() != path:
        return None, f"sidecar path is not an owned worktree: {path}"
    try:
        if worktree_root(path) != path:
            return None, f"sidecar path is not its Git root: {path}"
        if common_git_dir(path) != common_git_dir(primary):
            return None, f"sidecar belongs to another repository: {path}"
        branch = require_attached(path)
        if branch != expected_branch:
            return None, f"sidecar is on {branch}, expected {expected_branch}"
        return {
            "path": str(path),
            "branch": branch,
            "clean": not git_output(
                path, "status", "--porcelain", "--untracked-files=all"
            ),
        }, None
    except IsolationError as error:
        return None, f"invalid sidecar worktree {path}: {error}"


def _primary_worktree_report(
    primary: Path, bound: str, head: str
) -> tuple[Optional[Dict[str, object]], Optional[str]]:
    """The primary's own worktree report, answered once per recovery run.

    Recovery is read-only and the run's head is fixed, so every serial task
    sees the same answer; the entrypoint-cleared memo scopes it to one run
    (#469).
    """
    key = ("primary-report", str(primary), bound, head)
    if key in _RECOVERY_MEMO:
        return _RECOVERY_MEMO[key]  # type: ignore[return-value]
    report = _worktree_report(primary, primary, bound)
    _RECOVERY_MEMO[key] = report
    return report


def _retained_task_contract_error(
    current_text: str, isolate_text: str
) -> Optional[str]:
    try:
        current_head, current_body = split_frontmatter(current_text)
        isolate_head, isolate_body = split_frontmatter(isolate_text)
    except IsolationError as error:
        return str(error)
    if _immutable_frontmatter(isolate_head) != _immutable_frontmatter(current_head):
        return "retained task contract differs from the current task"
    if not _normalize_newlines(isolate_body).startswith(
        _normalize_newlines(current_body)
    ):
        return "retained task body does not extend the current task"
    return None


def _resume_task_error(
    current_text: str,
    isolate_text: str,
    task_id: str,
    title: str,
    base: str,
    worktree: str,
    task_branch: str,
) -> Optional[str]:
    isolate_head, _ = split_frontmatter(isolate_text)
    isolate_fields, fields_error = task_frontmatter(isolate_text)
    if fields_error or isolate_fields is None:
        return fields_error or "retained task frontmatter is unreadable"
    expected = {
        "id": task_id,
        "title": title,
        "status": "in-progress",
        "base": base,
        "task_branch": task_branch,
    }
    for key, value in expected.items():
        if (
            sum(_frontmatter_key(line) == key for line in isolate_head) != 1
            or isolate_fields.get(key) != value
        ):
            return f"retained task has invalid {key}"
    recorded_worktree = isolate_fields.get("worktree")
    if (
        sum(_frontmatter_key(line) == "worktree" for line in isolate_head) != 1
        or not isinstance(recorded_worktree, str)
        or Path(recorded_worktree).resolve() != Path(worktree).resolve()
    ):
        return "retained task has invalid worktree"
    agent = isolate_fields.get("agent")
    if (
        sum(_frontmatter_key(line) == "agent" for line in isolate_head) != 1
        or not isinstance(agent, str)
        or agent in {"", "null"}
    ):
        return "retained task has no assigned agent"
    return _retained_task_contract_error(current_text, isolate_text)


def _serial_bookkeeping_error(primary: Path, base: str, head: str) -> Optional[str]:
    """Prove that serial task history advanced only through linear .project commits."""
    if base == head:
        return None
    key = ("serial-bookkeeping", str(primary), base, head)
    if key in _RECOVERY_MEMO:
        return _RECOVERY_MEMO[key]  # type: ignore[return-value]
    error = _serial_bookkeeping_proof(primary, base, head)
    _RECOVERY_MEMO[key] = error
    return error


def _serial_bookkeeping_proof(primary: Path, base: str, head: str) -> Optional[str]:
    if run_git(primary, "merge-base", "--is-ancestor", base, head).returncode != 0:
        return "recorded base is not an ancestor of the current branch"
    commits = git_output(
        primary, "rev-list", "--first-parent", "--reverse", f"{base}..{head}"
    ).splitlines()
    previous = base
    for commit in commits:
        parents = git_output(primary, "rev-list", "--parents", "-n", "1", commit).split()
        if len(parents) != 2 or parents[1] != previous:
            return "history contains an unproven merge or commit sequence"
        paths = git_output(
            primary,
            "diff-tree",
            "--no-commit-id",
            "--name-only",
            "-r",
            "--no-renames",
            previous,
            commit,
        ).splitlines()
        if not paths:
            return "history contains an empty commit"
        if any(path != ".project" and not path.startswith(".project/") for path in paths):
            return "history contains changes outside .project"
        previous = commit
    if previous != head:
        return "history does not prove a first-parent path from the recorded base"
    return None


MEMBER_RECORD_RE = re.compile(
    r"Task: (?P<task>\S+)\nBase: (?P<base>[0-9a-f]{40})\n"
    r"Member: (?P<member>\S+) (?P<landing>[0-9a-f]{40}) (?P<member_base>[0-9a-f]{40})"
)


def _recover_unfinished_member_task(coordinator: Path, task_id: str, member: str) -> Dict[str, object]:
    """Unfinished member task: a pending journal retries landing; a retained sidecar resumes."""
    if os.path.lexists(_member_journal_path(coordinator, task_id)):
        return {"verdict": "resume", "landing_retry": True, "member": member, "worktree": None}
    try:
        checkout, project, _ = _member_context(coordinator, member)
    except IsolationError as error:
        return {"verdict": "block", "reason": str(error)}
    branch = f"{TASK_BRANCH_PREFIX}{project}-{task_id}"
    retained = run_git(checkout, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}").returncode == 0
    if retained:
        return {"verdict": "resume", "member": member, "task_branch": None, "worktree": None,
                "member_task_branch": branch}
    return {"verdict": "none", "reason": "pending member task has no retained isolate"}


def deactivate_member_task(coordinator: Path, member: str, task_id: str) -> None:
    """Clear a member task's authorization so a failed attempt cannot land."""
    checkout, project, _ = _member_context(coordinator, member)
    deleted = run_git(checkout, "update-ref", "-d", member_task_authorization_ref(project, task_id))
    if deleted.returncode != 0:
        raise IsolationError((deleted.stderr or deleted.stdout).strip() or "could not clear member task authorization")


def member_log_delta(contract: str, copy: str) -> str:
    """The Log a coder appended to a member task's live copy since its contract."""
    expected, expected_error = task_frontmatter(contract)
    fields, error = task_frontmatter(copy)
    if expected_error or error or expected is None or fields is None:
        raise IsolationError(error or expected_error or "unreadable member task copy")
    if {key: value for key, value in fields.items() if key not in MEMBER_ACTIVATION_FIELDS} != {
            key: value for key, value in expected.items() if key not in MEMBER_ACTIVATION_FIELDS}:
        raise IsolationError("member task copy changes contract fields")
    base_body = _normalize_newlines(split_frontmatter(contract)[1])
    body = _normalize_newlines(split_frontmatter(copy)[1])
    if not body.startswith(base_body):
        raise IsolationError("member task copy Log is not append-only")
    return body[len(base_body):]


def _prove_member_task(
    coordinator: Path, task_file: str, fields: Dict[str, object], subject: str,
    history: Dict[str, list[tuple[str, str]]],
) -> Dict[str, object]:
    """A done member task: one coordinator record naming a proven member landing."""
    if fields.get("status") != "done":
        return {"verdict": "block", "reason": "member task must have status: done"}
    member = str(fields.get("repo"))
    records = []
    for sha, body in history.get(subject, []):
        match = MEMBER_RECORD_RE.fullmatch(body.strip())
        if match and match["task"] == task_file and match["member"] == member:
            records.append((sha, match))
    if len(records) != 1:
        return {"verdict": "block", "reason": f"expected one coordinator record for {task_file}, found {len(records)}"}
    record, match = records[0]
    if git_output(coordinator, "diff-tree", "--no-commit-id", "--name-only", "-r", record).splitlines() != [task_file]:
        return {"verdict": "block", "reason": "the coordinator record touches more than the task file"}
    for field in ("base", "member_base"):
        if fields.get(field) != match[field]:
            return {"verdict": "block", "reason": f"task {field} does not match the coordinator record"}
    try:
        recorded = run_git(coordinator, "show", f"{record}:{task_file}")
        if recorded.returncode != 0:
            raise IsolationError(f"task is missing from coordinator record: {task_file}")
        recorded_fields, error = task_frontmatter(recorded.stdout)
        if error or recorded_fields is None:
            raise IsolationError(error or f"unreadable recorded task: {task_file}")
        if recorded_fields.get("status") != "done":
            raise IsolationError("recorded task status is not done")
        for field in ("base", "member_base"):
            if recorded_fields.get(field) != match[field]:
                raise IsolationError(f"recorded task {field} does not match the coordinator record")
        checkout, _, entry = _member_context(coordinator, member, lock_at=record)
        _, allowed = _member_contract(
            coordinator, match["base"], task_file, member, current_text=recorded.stdout
        )
        if any(fields.get(key) != recorded_fields.get(key) for key in MEMBER_IMMUTABLE_FIELDS):
            raise IsolationError(f"task artifact contract differs from {match['base']}: {task_file}")
    except IsolationError as error:
        return {"verdict": "block", "reason": str(error)}
    landing = match["landing"]
    history_on_bound = git_output(checkout, "rev-list", "--first-parent", f"refs/heads/{entry['branch']}").split()
    if landing not in history_on_bound:
        return {"verdict": "block", "reason": f"landing {landing[:12]} is not on the member bound branch"}
    parent, error = _single_parent(checkout, landing)
    if error or parent is None or run_git(
            checkout, "merge-base", "--is-ancestor", match["member_base"], parent).returncode != 0:
        return {"verdict": "block", "reason": error or "member landing does not descend from member_base"}
    paths = git_output(checkout, "diff-tree", "--no-commit-id", "--name-only", "-r", "--no-renames",
                       parent, landing).splitlines()
    body = member_commit_body(task_file, paths, match["member_base"], match["base"])
    error = _prove_member_commit(checkout, landing, parent, subject, body, allowed)
    if error:
        return {"verdict": "block", "reason": f"member landing proof failed: {error}"}
    return {"verdict": "recovered", "commit": record, "base": match["base"],
            "landing": landing, "member": member}


def _recover_task(
    primary: Path,
    path: Path,
    history: Dict[str, list[tuple[str, str]]],
    branches: Set[str],
    head: str,
    bound: str,
    canonical_task_file: Optional[str] = None,
    inspect_isolate: bool = True,
) -> Dict[str, object]:
    task_file = canonical_task_file or relative_posix(str(path.relative_to(primary)))
    report: Dict[str, object] = {"task": task_file}

    def result(verdict: str, **extra: object) -> Dict[str, object]:
        return {**report, "verdict": verdict, **extra}

    def leftover(commit: object, base: object) -> Dict[str, object]:
        # The landing is proven, so this block names only what is left to remove.
        return result("block", reason=f"task landed at {commit}; remove its leftover isolate: {sidecar}",
                      commit=commit, base=base, leftover=str(sidecar))

    try:
        task_text, _ = _read_task_text(path)
    except IsolationError as error:
        return result("block", reason=str(error))
    fields, error = task_frontmatter(task_text)
    if error or fields is None:
        return result("block", reason=error or "unreadable frontmatter")
    task_id, status, title = (str(fields.get(key, "")) for key in ("id", "status", "title"))
    report.update({"task_id": task_id, "status": status})
    try:
        validate_task_id(task_id)
        subject = task_commit_subject(task_id, title)
    except ValueError as error:
        return result("block", reason=str(error))
    except IsolationError as exc:
        return result("block", reason=str(exc))
    if status == "withdrawn":
        # A cited tombstone is inventory, not recoverable work: no isolate,
        # no landing, nothing to resume — coordinator or member alike (#483).
        # Without the owner citation the tombstone is an obligation someone
        # dropped: block it.
        if not withdrawn_citations(task_text):
            return result(
                "block",
                reason="withdrawn task lacks a `- Withdrawn — <YYYY-MM-DD>: "
                       "<owner ruling verbatim>` Log citation",
            )
        return result("none", reason="withdrawn task is a tombstone")
    if fields.get("repo"):
        # Only the landing record proves member task completion.
        if status in ("pending", "in-progress"):
            if any(MEMBER_RECORD_RE.fullmatch(body.strip()) and f"Task: {task_file}\n" in body
                   for _, body in history.get(subject, [])):
                return result("block", reason="member task has a landing record but is not done")
            return result(**_recover_unfinished_member_task(primary, task_id, str(fields["repo"])))
        return result(**_prove_member_task(primary, task_file, fields, subject, history))
    task_branch = task_branch_name(task_id)
    branch_exists = task_branch in branches
    sidecar = sidecar_root(primary, "task", task_id)
    worktree, worktree_error = (
        _worktree_report(primary, sidecar, task_branch) if inspect_isolate else (None, None)
    )
    report["worktree"] = worktree
    report["task_branch"] = task_branch if branch_exists else None
    report["rejected"] = []

    if worktree_error:
        landed = _recover_task(
            primary, path, history, branches, head, bound, canonical_task_file, False
        ) if status == "done" else {}
        if landed.get("verdict") == "recovered" and holds_only_landed_files(
            primary, sidecar, [str(landed["commit"]), *([task_branch] if branch_exists else [])]
        ):
            return leftover(landed["commit"], landed["base"])
        return result("block", reason=worktree_error)

    valid_statuses = {"pending", "in-progress", "done", "failed", "blocked", "withdrawn"}
    if status not in valid_statuses:
        return result("block", reason=f"unknown task status: {status!r}")

    retained = branch_exists or report["worktree"] is not None

    if status in {"pending", "in-progress"}:
        if status == "pending" and not retained:
            return result("none", reason="pending task has no retained isolate")
        if retained:
            if not branch_exists:
                return result("block", reason="sidecar worktree has no retained branch")
            try:
                base = git_output(primary, "merge-base", head, task_branch)
                branch_head = require_commit(primary, task_branch)
            except IsolationError as error:
                return result("block", reason=f"{status} task has invalid base: {error}")
            if worktree is None:
                if branch_head != base:
                    return result("block", reason="retained task branch advanced past its base")
                return result("resume", base=base)
            sidecar = Path(str(worktree["path"]))
            isolate_path = sidecar / task_file
            try:
                isolate_text, _ = _read_task_text(isolate_path)
            except IsolationError as error:
                return result("block", reason=str(error))
            isolate_fields, isolate_error = task_frontmatter(isolate_text)
            if isolate_error or isolate_fields is None:
                return result(
                    "block",
                    reason=isolate_error or "retained task frontmatter is unreadable",
                )
            if status == "pending" and branch_head == base and bool(worktree["clean"]):
                try:
                    base_oid = _regular_blob_oid(primary, base, task_file)
                    current_oid = _clean_blob_oid(
                        primary, task_file, task_text, write=False
                    )
                    isolate_oid = _clean_blob_oid(
                        sidecar, task_file, isolate_text, write=False
                    )
                except IsolationError as error:
                    return result("block", reason=str(error))
                if current_oid == base_oid and isolate_oid == base_oid:
                    return result(
                        "resume",
                        reason="task isolation was created; retry dispatch",
                        dispatch_retry=True,
                        base=base,
                    )
            if isolate_fields.get("status") == "done":
                contract_error = _retained_task_contract_error(
                    task_text, isolate_text
                )
                if contract_error:
                    return result("block", reason=contract_error)
                if branch_head == base:
                    retry_error = _landing_retry_error(
                        sidecar,
                        base,
                        task_file,
                        isolate_text,
                        subject,
                    )
                    source_commit = None
                else:
                    source_commit = branch_head
                    try:
                        parent, parent_error = _single_parent(primary, branch_head)
                        if parent_error or parent != base:
                            retry_error = parent_error or (
                                "retained task commit parent differs from its base"
                            )
                        elif not bool(worktree["clean"]):
                            retry_error = (
                                "retained task commit has uncommitted changes"
                            )
                        else:
                            body = git_output(
                                primary, "log", "-1", "--format=%b", branch_head
                            )
                            _, retry_error = _prove_task_commit(
                                primary,
                                branch_head,
                                body,
                                task_file,
                                base,
                                None,
                            )
                            if retry_error is None:
                                committed_oid = _regular_blob_oid(
                                    primary, branch_head, task_file
                                )
                                checkout_oid = _clean_blob_oid(
                                    sidecar,
                                    task_file,
                                    isolate_text,
                                    write=False,
                                )
                                if committed_oid != checkout_oid:
                                    retry_error = (
                                        "retained task differs from its commit"
                                    )
                    except IsolationError as error:
                        retry_error = str(error)
                if retry_error:
                    return result("block", reason=retry_error)
                return result(
                    "resume",
                    reason="landing was interrupted; retry land without redispatch",
                    landing_retry=True,
                    source_commit=source_commit,
                    base=base,
                )
            if branch_head != base:
                return result("block", reason="retained task branch advanced past its base")
            resume_error = _resume_task_error(
                task_text,
                isolate_text,
                task_id,
                title,
                base,
                str(sidecar),
                task_branch,
            )
        else:
            try:
                base = require_commit(
                    primary, require_full_sha(str(fields.get("base", "")))
                )
            except IsolationError as error:
                return result("block", reason=f"{status} task has invalid base: {error}")
            advance_error = _serial_bookkeeping_error(primary, base, head)
            if advance_error:
                return result(
                    "block",
                    reason=f"{status} serial task advanced past its base: {advance_error}",
                )
            primary_worktree, primary_error = _primary_worktree_report(primary, bound, head)
            if primary_error:
                return result("block", reason=primary_error)
            report["worktree"] = primary_worktree
            resume_error = _resume_task_error(
                task_text,
                task_text,
                task_id,
                title,
                base,
                str(primary),
                "null",
            )
            if head != base and resume_error is None:
                return result(
                    "reconcile",
                    base=base,
                    reason=(
                        "serial task advanced through .project bookkeeping; reconcile the "
                        "attempt and any retained Verify sidecar before resetting it to pending"
                    ),
                )
        if resume_error:
            return result("block", reason=resume_error)
        return result("resume", base=base)

    if status in {"failed", "blocked"}:
        recorded_worktree = str(fields.get("worktree", ""))
        serial_retained = not retained and recorded_worktree == str(primary)
        if not retained and not serial_retained:
            return result("none", reason=f"{status} task has no retained isolate")
        try:
            base = require_commit(
                primary, require_full_sha(str(fields.get("base", "")))
            )
        except IsolationError as error:
            return result("block", reason=f"{status} task has invalid base: {error}")
        if retained:
            expected_worktree = str(sidecar_root(primary, "task", task_id))
            if str(fields.get("worktree", "")) != expected_worktree:
                return result("block", reason=f"{status} task records another worktree")
            if str(fields.get("task_branch", "")) != task_branch:
                return result("block", reason=f"{status} task records another branch")
        if branch_exists and git_output(primary, "merge-base", head, task_branch) != base:
            return result(
                "block", reason=f"{status} task branch differs from its recorded base"
            )
        if serial_retained:
            if str(fields.get("task_branch", "")) != "null":
                return result("block", reason=f"{status} serial task records a task branch")
            advance_error = _serial_bookkeeping_error(primary, base, head)
            if advance_error:
                return result(
                    "block",
                    reason=f"{status} serial task advanced past its base: {advance_error}",
                )
            primary_worktree, primary_error = _primary_worktree_report(primary, bound, head)
            if primary_error:
                return result("block", reason=primary_error)
            report["worktree"] = primary_worktree
        return result(
            "reconcile", base=base,
            reason=f"{status} task needs recovery; run reconcile for its classification",
        )

    recorded_base = str(fields.get("base", ""))
    try:
        recorded_base = require_commit(primary, require_full_sha(recorded_base))
    except IsolationError as error:
        return result("block", reason=f"done task has invalid base: {error}")

    proven, rejected = [], []
    candidates = history.get(subject, [])
    for sha, body in candidates:
        base, why = _prove_task_commit(
            primary,
            sha,
            body,
            task_file,
            recorded_base,
            task_text,
            compare_head=canonical_task_file is None,
        )
        if why is None:
            proven.append((sha, base))
        else:
            rejected.append({"commit": sha, "reason": why})
    report["rejected"] = rejected
    if len(proven) > 1:
        return result("block", reason="multiple proven landing commits: " + ", ".join(sha for sha, _ in proven))
    attested = []
    for sha, body in history.get(attest_commit_subject(task_id, title), []):
        base, why = _prove_attest_commit(
            primary, sha, body, task_file, task_text, compare_head=canonical_task_file is None
        )
        if why is None:
            attested.append((sha, base))
        else:
            rejected.append({"commit": sha, "reason": why})
    if proven and attested:
        return result("block", reason="task has both a landing commit and an attestation")
    if len(attested) > 1:
        return result("block", reason="multiple attestations: " + ", ".join(sha for sha, _ in attested))
    if attested:
        commit, base = attested[0]
        if worktree is not None and not bool(worktree["clean"]):
            return result("block", reason="attested task retains a dirty worktree", commit=commit, base=base)
        return result("attested", commit=commit, base=base)
    if proven:
        commit, base = proven[0]
        if branch_exists:
            branch_error = _task_branch_proof_error(primary, task_branch, base, commit)
            if branch_error:
                return result("block", reason=branch_error)
        if worktree is not None and not bool(worktree["clean"]):
            if only_missing_files(sidecar):
                # Only landed files are missing: a removal stopped part way, and nothing unknown is there.
                return leftover(commit, base)
            return result(
                "block",
                reason="proven task retains a dirty worktree",
                commit=commit,
                base=base,
            )
        return result("recovered", commit=commit, base=base)
    if not retained and len(candidates) == 1:
        landing = candidates[0][0]
        project_root = path.parent.parent  # .project or .project/archive/<n>
        try:
            rebased_base = _prove_rebase_adoption(
                primary, project_root, task_file, head, landing, task_text
            )
        except IsolationError as error:
            return result("block", reason=f"rebase adoption receipt is invalid: {error}")
        if rebased_base is not None:
            return result(
                "attested",
                commit=landing,
                base=rebased_base,
                provenance="owner-authorized-rebase",
            )
    if not retained and head == recorded_base:
        retry_error = _landing_retry_error(
            primary, recorded_base, task_file, task_text, subject
        )
        if retry_error is None:
            primary_worktree, primary_error = _primary_worktree_report(primary, bound, head)
            if primary_error:
                return result("block", reason=primary_error)
            report["worktree"] = primary_worktree
            return result(
                "resume",
                reason="landing was interrupted; retry land without redispatch",
                landing_retry=True,
                source_commit=None,
                base=recorded_base,
            )
    return result("block", reason="done but no landing commit proves it")


def _recovery_task_inventory(
    primary: Path, tasks_dir: Path, head: str
) -> tuple[list[Path], Optional[str]]:
    requested = tasks_dir if tasks_dir.is_absolute() else primary / tasks_dir
    if os.path.lexists(requested) and not requested.is_dir():
        raise IsolationError(f"tasks directory is not a directory: {requested}")
    resolved = requested.resolve()
    if resolved != requested.absolute():
        raise IsolationError(f"tasks directory must not use symlinks: {requested}")
    try:
        relative_dir = resolved.relative_to(primary)
    except ValueError as error:
        raise IsolationError(
            f"tasks directory is outside the primary worktree: {resolved}"
        ) from error
    relative_posix_dir = PurePosixPath(relative_dir.as_posix())
    revisions = [head]
    parents = git_output(primary, "show", "-s", "--format=%P", head).split()
    # A recovery plan checkpoint owns replacement of unstarted task briefs.
    # Ordinary commits still require the parent inventory so a deletion cannot
    # silently hide a task from recovery.
    if __package__:
        from scripts import build_recovery
    else:
        import build_recovery
    replaced = build_recovery.inventory_checkpoint(primary, head)
    if parents and not replaced:
        revisions.append(parents[0])
    tracked = set()
    for revision in revisions:
        tracked.update(
            path
            for path in git_text(
                primary,
                "ls-tree",
                "-r",
                "--name-only",
                "-z",
                revision,
                "--",
                relative_posix_dir.as_posix(),
            ).split("\0")
            if path
            and PurePosixPath(path).parent == relative_posix_dir
            and PurePosixPath(path).suffix == ".md"
        )
    task_paths = sorted(resolved.glob("*.md")) if resolved.is_dir() else []
    live = {path.relative_to(primary).as_posix() for path in task_paths}
    details = []
    missing = sorted(tracked - live)
    unexpected = sorted(live - tracked)
    if missing:
        details.append("missing " + ", ".join(missing))
    if unexpected:
        details.append("unexpected " + ", ".join(unexpected))
    return task_paths, "; ".join(details) or None


def _first_parent_records(repo: Path, revision: str) -> list[tuple[str, str, str]]:
    """First-parent commits of `revision` as (sha, subject, stripped body) in log order."""
    log = git_output(repo, "log", "--first-parent", "--format=%x1e%H%x00%s%x00%b", revision)
    records = []
    for record in filter(None, log.split("\x1e")):
        sha, subject, body = record.split("\x00", 2)
        records.append((sha, subject, body.strip()))
    return records


def _first_parent_history(repo: Path, revision: str) -> Dict[str, list[tuple[str, str]]]:
    """Map each first-parent commit subject to its [(sha, body)] in log order."""
    history: Dict[str, list[tuple[str, str]]] = {}
    for sha, subject, body in _first_parent_records(repo, revision):
        history.setdefault(subject, []).append((sha, body))
    return history


def recover(primary: Path, tasks_dir: Path) -> Dict[str, object]:
    """Prove each task's landing state from git. Read-only.

    Verdicts: `recovered` (exactly one proven landing commit; `commit` and
    `base` returned), `resume` (pending, in progress, or an exact interrupted
    landing), `reconcile` (a failed or blocked task retains isolation), `block`
    (missing or conflicting proof), and `none` (nothing to recover). Retained
    `task_branch` and worktree state are returned. Verify is not rerun: a proven
    landing commit is its own evidence.
    """
    primary = require_directory(primary, "primary worktree")
    if worktree_root(primary) != primary:
        raise IsolationError(f"primary is not its Git root: {primary}")
    bound = require_attached(primary)
    head = current_sha(primary)
    _RECOVERY_MEMO.clear()
    _RECOVERY_MEMO[("head-sha", str(primary))] = head
    try:
        with worktree_paths.readonly_placement_cache():
            return _recover_all(primary, tasks_dir, bound, head)
    finally:
        # HEAD resumes its moving-name meaning the moment the read-only run
        # ends: landing flows in the same process must never resolve it to a
        # stale recorded head.
        _RECOVERY_MEMO.pop(("head-sha", str(primary)), None)
        _RECOVERY_MEMO.pop(("head-tree", str(primary), head), None)


def _recover_all(primary: Path, tasks_dir: Path, bound: str, head: str) -> Dict[str, object]:
    task_paths, inventory_error = _recovery_task_inventory(primary, tasks_dir, head)
    if inventory_error:
        return {
            "bound_branch": bound,
            "tasks": [],
            "verdict": "block",
            "reason": "task inventory differs from trusted Git state: "
            + inventory_error,
        }
    history = _first_parent_history(primary, bound)
    branches = set(
        git_output(primary, "for-each-ref", "--format=%(refname:short)", f"refs/heads/{TASK_BRANCH_PREFIX}").splitlines()
    )
    tasks = []
    for number, path in enumerate(task_paths, start=1):
        if number % 20 == 0:
            print(f"recover: {number}/{len(task_paths)} tasks", file=sys.stderr, flush=True)
        tasks.append(_recover_task(primary, path, history, branches, head, bound))
    return {
        "bound_branch": bound,
        "tasks": tasks,
        "verdict": "block" if any(t["verdict"] == "block" for t in tasks) else "ok",
    }


def verify_landed_task_files(
    primary: Path,
    task_paths: Sequence[Path],
    canonical_tasks_dir: str,
    head: str,
) -> Dict[str, object]:
    """Prove archived task files against their canonical landing commits."""

    primary = require_directory(primary, "primary worktree")
    if worktree_root(primary) != primary:
        raise IsolationError(f"primary is not its Git root: {primary}")
    bound = require_attached(primary)
    resolved_head = require_commit(primary, require_full_sha(head))
    history = _first_parent_history(primary, resolved_head)
    branches = set(
        git_output(
            primary,
            "for-each-ref",
            "--format=%(refname:short)",
            f"refs/heads/{TASK_BRANCH_PREFIX}",
        ).splitlines()
    )
    _RECOVERY_MEMO.clear()
    _RECOVERY_MEMO[("head-sha", str(primary))] = resolved_head
    try:
        with worktree_paths.readonly_placement_cache():
            return _verify_landed_all(
                primary, list(task_paths), relative_posix(canonical_tasks_dir),
                resolved_head, history, branches, bound,
            )
    finally:
        _RECOVERY_MEMO.pop(("head-sha", str(primary)), None)
        _RECOVERY_MEMO.pop(("head-tree", str(primary), resolved_head), None)


def _verify_landed_all(
    primary: Path,
    task_paths: Sequence[Path],
    canonical_dir: str,
    resolved_head: str,
    history: Dict[str, list[tuple[str, str]]],
    branches: Set[str],
    bound: str,
) -> Dict[str, object]:
    tasks = []
    for number, path in enumerate(task_paths, start=1):
        if number % 20 == 0:
            print(f"recover: {number}/{len(task_paths)} tasks", file=sys.stderr, flush=True)
        resolved = path.resolve()
        if path.is_symlink() or not path.is_file():
            raise IsolationError(f"task artifact is missing or unsafe: {path}")
        try:
            resolved.relative_to(primary)
        except ValueError as error:
            raise IsolationError(f"task artifact is outside the primary: {path}") from error
        canonical = relative_posix(f"{canonical_dir}/{path.name}")
        task_text, _ = _read_task_text(resolved)
        fields, error = task_frontmatter(task_text)
        if error or fields is None:
            raise IsolationError(error or f"unreadable task frontmatter: {path.name}")
        if fields.get("status") == "withdrawn":
            # A cited tombstone is shippable inventory with no landing to
            # prove; an uncited one is an obligation someone dropped (#483).
            if not withdrawn_citations(task_text):
                raise IsolationError(
                    f"{fields.get('id', path.name)}: withdrawn task needs a "
                    "`- Withdrawn — <YYYY-MM-DD>: <owner ruling verbatim>` Log citation"
                )
            tasks.append({
                "task": canonical,
                "task_id": str(fields.get("id", "")),
                "status": "withdrawn",
                "verdict": "withdrawn",
                "reason": "withdrawn task is a tombstone",
            })
            continue
        if fields.get("status") != "done":
            raise IsolationError(
                f"{fields.get('id', path.name)}: task must have status: done"
            )
        tasks.append(
            _recover_task(
                primary,
                resolved,
                history,
                branches,
                resolved_head,
                bound,
                canonical,
            )
        )
    blocked = [
        task for task in tasks
        if task["verdict"] not in LANDED_VERDICTS and task["verdict"] != "withdrawn"
    ]
    if blocked:
        def failure_reason(task: Dict[str, object]) -> str:
            rejected = task.get("rejected")
            if isinstance(rejected, list) and rejected:
                details = ", ".join(
                    str(item.get("reason", "rejected"))
                    for item in rejected
                    if isinstance(item, dict)
                )
                if details:
                    return details
            return str(task.get("reason", task["verdict"]))

        reasons = "; ".join(
            f"{task.get('task_id', task['task'])}: {failure_reason(task)}"
            for task in blocked
        )
        raise IsolationError(reasons)
    return {"bound_branch": bound, "head": resolved_head, "tasks": tasks}


def _sidecar_path_for_branch(primary: Path, branch: str) -> Path:
    if branch.startswith(TASK_BRANCH_PREFIX):
        task_id = branch.removeprefix(TASK_BRANCH_PREFIX)
        validate_task_id(task_id)
        return sidecar_root(primary, "task", task_id)
    if branch.startswith(VERIFY_BRANCH_PREFIX):
        name = branch.removeprefix(VERIFY_BRANCH_PREFIX)
        validate_name(name, "verify name")
        return sidecar_root(primary, "verify", name)
    raise IsolationError(f"refusing to retire unrecognized branch {branch}")


def _landing_base(repo: Path, commit: str) -> str:
    body = git_output(repo, "log", "-1", "--format=%b", commit)
    values = [
        line.removeprefix("Base: ").strip()
        for line in body.splitlines()
        if line.startswith("Base: ")
    ]
    if len(values) != 1:
        raise IsolationError("landing commit body must contain one Base: field")
    return require_commit(repo, require_full_sha(values[0]))


def _require_first_parent_commit(repo: Path, bound: str, commit: str) -> None:
    history = git_output(repo, "rev-list", "--first-parent", bound).splitlines()
    if commit not in history:
        raise IsolationError("landing commit is not on the bound first-parent history")


def _failed_task_branch_proof_error(
    repo: Path, branch: str, task_file: str
) -> Optional[str]:
    task_file = relative_posix(task_file)
    task_path = repo / task_file
    try:
        task_text, _ = _read_task_text(task_path)
    except IsolationError as error:
        return str(error)
    fields, fields_error = task_frontmatter(task_text)
    if fields_error or fields is None:
        return fields_error or "failed task frontmatter is unreadable"
    task_id = str(fields.get("id", ""))
    try:
        if task_branch_name(task_id) != branch:
            return "failed task id does not own the retained branch"
    except IsolationError as error:
        return str(error)
    if fields.get("status") not in {"failed", "blocked"}:
        return "forced rejected-branch retirement requires failed or blocked task state"
    if fields.get("task_branch") != branch:
        return "failed task does not record the retained branch"
    if fields.get("worktree") != str(sidecar_root(repo, "task", task_id)):
        return "failed task does not record the retained worktree"
    try:
        base = require_commit(repo, require_full_sha(str(fields.get("base", ""))))
        branch_commit = require_commit(repo, branch)
    except IsolationError as error:
        return str(error)
    parent, parent_error = _single_parent(repo, branch_commit)
    if parent_error or parent != base:
        return parent_error or "retained rejected branch parent differs from its recorded base"
    body = git_output(repo, "log", "-1", "--format=%b", branch_commit)
    _, proof_error = _prove_task_commit(
        repo, branch_commit, body, task_file, base, None
    )
    return proof_error
def collect_artifact(
    primary: Path,
    source: Path,
    base: str,
    branch: str,
    source_path: str,
    destination_path: str,
    expected_destination: Optional[str] = None,
) -> Dict[str, object]:
    """Atomically collect one artifact and retain an idempotent receipt."""

    primary = require_directory(primary, "primary worktree")
    source = require_directory(source, "source worktree")
    if worktree_root(primary) != primary or worktree_root(source) != source:
        raise IsolationError("primary and source must each be their Git root")
    if common_git_dir(primary) != common_git_dir(source):
        raise IsolationError("source worktree belongs to another repository")
    resolved_base = require_commit(primary, require_full_sha(base))
    if current_sha(primary) != resolved_base:
        raise IsolationError("primary worktree HEAD differs from the recorded base")
    if current_sha(source) != resolved_base:
        raise IsolationError("source worktree HEAD differs from the recorded base")
    if not branch.startswith(VERIFY_BRANCH_PREFIX) or require_attached(source) != branch:
        raise IsolationError("source worktree is not on the expected verify branch")
    normalized_source = relative_posix(source_path)
    normalized_destination = relative_posix(destination_path)
    destination = _safe_destination(primary, normalized_destination)
    request: Dict[str, object] = {
        "schema": COLLECT_JOURNAL_SCHEMA,
        "primary_worktree": str(primary),
        "source_worktree": str(source),
        "base": resolved_base,
        "branch": branch,
        "source": normalized_source,
        "destination": normalized_destination,
        "expected_destination": expected_destination,
    }
    journal_path = _collect_journal_path(primary, request)
    changed = uncommitted_paths(source)
    journal: Optional[Dict[str, object]] = None
    if journal_path.exists() or journal_path.is_symlink():
        journal = _validated_collect_journal(primary, journal_path)
        if any(
            journal.get(key) != value for key, value in request.items()
        ):
            raise IsolationError("artifact collection journal does not match request")
        if journal["stage"] == "complete" and changed == {normalized_source}:
            journal = None  # a later sidecar run reuses the same branch and paths

    if journal is None:
        if changed != {normalized_source}:
            unexpected = sorted(changed - {normalized_source})
            detail = ", ".join(unexpected) if unexpected else "expected artifact is unchanged"
            raise IsolationError(f"unexpected sidecar paths: {detail}")
        source_file = _real_file(source, normalized_source, "artifact source")
        data = source_file.read_bytes()
        previous_data = destination.read_bytes() if destination.exists() else None
        if previous_data is not None and previous_data != data:
            actual_hash = _sha256(previous_data)
            if expected_destination == "base":
                expected_hash = _sha256(
                    _git_file(primary, resolved_base, normalized_destination)
                )
            elif expected_destination and re.fullmatch(
                r"[0-9a-f]{64}", expected_destination
            ):
                expected_hash = expected_destination
            else:
                raise IsolationError(
                    "artifact destination has different content without a proven expected version"
                )
            if actual_hash != expected_hash:
                raise IsolationError(
                    "artifact destination changed after its expected version was recorded"
                )
        journal = {
            **request,
            "bytes": len(data),
            "previous_sha256": _sha256(previous_data) if previous_data is not None else None,
            "replaced": previous_data is not None and previous_data != data,
            "sha256": _sha256(data),
            "stage": "prepared",
        }
        _write_collect_journal(journal_path, journal)
    else:
        current_hash = _sha256(destination.read_bytes()) if destination.exists() else None
        if not changed:
            if current_hash != journal["sha256"]:
                raise IsolationError(
                    "artifact receipt exists but the collected destination changed"
                )
            journal["stage"] = "complete"
            _write_collect_journal(journal_path, journal)
            return {
                key: journal[key]
                for key in (
                    "base",
                    "branch",
                    "bytes",
                    "destination",
                    "previous_sha256",
                    "replaced",
                    "sha256",
                    "source",
                )
            }
        if changed != {normalized_source}:
            unexpected = sorted(changed - {normalized_source})
            raise IsolationError(
                "unexpected sidecar paths: " + ", ".join(unexpected)
            )
        source_file = _real_file(source, normalized_source, "artifact source")
        data = source_file.read_bytes()
        if _sha256(data) != journal["sha256"]:
            raise IsolationError("artifact source changed after collection was prepared")
        if current_hash not in {journal["previous_sha256"], journal["sha256"]}:
            raise IsolationError(
                "artifact destination changed after collection was prepared"
            )

    destination.parent.mkdir(parents=True, exist_ok=True)
    if not destination.exists() or _sha256(destination.read_bytes()) != journal["sha256"]:
        temporary_name: Optional[str] = None
        try:
            with tempfile.NamedTemporaryFile(
                dir=destination.parent,
                prefix=".gsd-path-artifact-",
                delete=False,
            ) as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
                temporary_name = handle.name
            os.replace(temporary_name, destination)
            temporary_name = None
        finally:
            if temporary_name:
                Path(temporary_name).unlink(missing_ok=True)
    if _sha256(destination.read_bytes()) != journal["sha256"]:
        raise IsolationError("artifact destination does not match the prepared receipt")
    journal["stage"] = "collected"
    _write_collect_journal(journal_path, journal)

    reset = run_git(source, "reset", "-q", "HEAD", "--", normalized_source)
    if reset.returncode != 0:
        raise IsolationError("artifact was collected but its staged state could not be cleared")
    tracked = run_git(source, "ls-files", "--error-unmatch", "--", normalized_source)
    if tracked.returncode == 0:
        restored = run_git(source, "restore", "--worktree", "--", normalized_source)
        if restored.returncode != 0:
            raise IsolationError("artifact was collected but the source could not be restored")
    else:
        source_file.unlink()
    if uncommitted_paths(source):
        raise IsolationError("artifact was collected but the source worktree is still dirty")
    journal["stage"] = "complete"
    _write_collect_journal(journal_path, journal)
    return {
        key: journal[key]
        for key in (
            "base",
            "branch",
            "bytes",
            "destination",
            "previous_sha256",
            "replaced",
            "sha256",
            "source",
        )
    }


def _validate_checkpoint_message(subject: str, body: str) -> None:
    lines = [line.strip() for line in body.splitlines() if line.strip()]
    if subject == "roadmap: program roadmap approved":
        if lines != ["Why: approved roadmap checkpoint"]:
            raise IsolationError("roadmap checkpoint body is not canonical")
        return
    if subject == "plan: build plan approved":
        if (
            len(lines) != 2
            or lines[0] != "Why: approved plan checkpoint"
            or not re.fullmatch(r"Milestone: \S+", lines[1])
        ):
            raise IsolationError("plan checkpoint body is not canonical")
        return
    if re.fullmatch(r"build: abandon milestone [a-z0-9][a-z0-9-]*", subject):
        if len(lines) != 1 or not lines[0].startswith("Why: "):
            raise IsolationError("abandon checkpoint body must contain one Why line")
        reason = lines[0][len("Why: ") :]
        if not reason or reason != " ".join(reason.split()):
            raise IsolationError("abandon checkpoint reason must be normalized")
        return
    if re.fullmatch(r"build: \S.*", subject):
        if not lines or not re.fullmatch(r"Why: \S.*", lines[0]):
            raise IsolationError("build checkpoint body must start with Why")
        seen = set()
        for line in lines[1:]:
            match = re.fullmatch(r"(Wave|Tasks|Base): \S.*", line)
            if not match or match.group(1) in seen:
                raise IsolationError("build checkpoint body has an invalid field")
            seen.add(match.group(1))
        return
    raise IsolationError("unsupported pipeline checkpoint subject")


task_verify_command = _common.task_verify_command


def _ledger_pass(entries: Sequence[Dict[str, object]], command: str, commit: str) -> bool:
    entry = _common.latest_verify_entry(entries, command, commit)
    return entry is not None and entry["result"] == "pass"


def _verify_ledger_pass(repo: Path, command: str, commit: str) -> bool:
    """True when the worktree verify ledger's latest run of command at commit passed."""
    path = repo.joinpath(*PurePosixPath(VERIFY_LEDGER_PATH).parts)
    if path.is_symlink():
        raise IsolationError(f"{VERIFY_LEDGER_PATH} must be a regular file")
    try:
        return _ledger_pass(_common.verify_ledger_entries(path), command, commit)
    except ValueError as error:
        raise IsolationError(str(error)) from error


def _task_contract_error(base_text: str, text: str, label: str) -> Optional[str]:
    """Only landing metadata and an appended log may differ from the base task."""
    try:
        base_head, base_body = split_frontmatter(base_text)
        head, body = split_frontmatter(text)
    except IsolationError as error:
        return str(error)
    base_fields, _ = task_frontmatter(base_text)
    if base_fields is not None and base_fields.get("status") == "done":
        return "base task is already done"
    if _immutable_frontmatter(base_head) != _immutable_frontmatter(head) or not (
        _normalize_newlines(body).startswith(_normalize_newlines(base_body))
    ):
        return f"{label} changes the task contract recorded at its base"
    return None


def task_log_delta(base_text: str, text: str) -> str:
    """The task body appended since its base; raises unless the task is an append-only extension."""
    error = _task_contract_error(base_text, text, "task")
    if error:
        raise IsolationError(error)
    base_body = _normalize_newlines(split_frontmatter(base_text)[1])
    return _normalize_newlines(split_frontmatter(text)[1])[len(base_body):]


def _attest_body_fields(body: str) -> tuple[Dict[str, str], list[str]]:
    fields: Dict[str, str] = {}
    files: list[str] = []
    for line in body.splitlines():
        if line.startswith("- "):
            files.append(line[2:].strip())
        else:
            key, separator, value = line.partition(":")
            if separator and key in {"Task", "Base", "Head", "Verify", "Ruling", "Attestation", "Verify-JSON"}:
                fields[key] = value.strip()
    return fields, files


def _attested_changes(repo: Path, base: str, head: str, declared: Set[str]) -> list[str]:
    """Declared paths that changed between base and head, matched literally.

    Land also accepts files below a declared directory. Attestation does not:
    a recorded attestation body must stay provable.
    """
    changed = set(git_output(repo, "diff", "--name-only", base, head).splitlines())
    return sorted(changed & declared)


def _prove_attest_commit(
    repo: Path,
    sha: str,
    body: str,
    task_file: str,
    task_text: str,
    compare_head: bool = True,
) -> tuple[Optional[str], Optional[str]]:
    """Return (base, None) when `sha` attests this task, else (None, reason)."""
    fields, files = _attest_body_fields(body)
    base, head = fields.get("Base", ""), fields.get("Head", "")
    if fields.get("Task") != task_file:
        return None, "body Task: differs from the task file"
    if not fields.get("Ruling"):
        return None, "attestation has no Ruling:"
    try:
        base = require_commit(repo, require_full_sha(base))
        head = require_commit(repo, require_full_sha(head))
    except IsolationError as error:
        return None, f"attestation Base:/Head: are invalid: {error}"
    parent, parent_error = _single_parent(repo, sha)
    if parent_error or parent != head:
        return None, parent_error or "attestation parent differs from its Head:"
    if run_git(repo, "merge-base", "--is-ancestor", base, head).returncode != 0:
        return None, "attestation Head: does not descend from its Base:"
    changed = set(git_output(repo, "diff-tree", "--no-commit-id", "--name-only", "-r", sha).splitlines())
    if task_file not in changed or not changed <= {task_file, VERIFY_LEDGER_PATH}:
        return None, "attestation commit must change only the task file and the verify ledger"
    try:
        before_text = git_text(repo, "show", f"{head}:{task_file}")
        after_text = git_text(repo, "show", f"{sha}:{task_file}")
        before_head, before_body = split_frontmatter(before_text)
        after_head, after_body = split_frontmatter(after_text)
    except IsolationError as error:
        return None, str(error)
    after_fields, after_error = task_frontmatter(after_text)
    if after_error or after_fields is None:
        return None, after_error or "attested task frontmatter is unreadable"
    if _immutable_frontmatter(before_head) != _immutable_frontmatter(after_head) or not after_body.startswith(before_body):
        return None, "attestation changes the task outside landing metadata and an appended log"
    for key, value in {**LANDED_FIELDS, "base": base}.items():
        if after_fields.get(key) != value:
            return None, f"attested task frontmatter has invalid {key}"
    agent = after_fields.get("agent")
    if not isinstance(agent, str) or agent in {"", "null"}:
        return None, "attested task frontmatter has no assigned agent"
    try:
        contract_error = _task_contract_error(
            git_text(repo, "show", f"{base}:{task_file}"), after_text, "attestation"
        )
    except IsolationError as error:
        return None, str(error)
    if contract_error:
        return None, contract_error
    verify = task_verify_command(after_text)
    legacy = "Attestation" not in fields
    if legacy:
        verify = " ".join(verify.split())
        recorded_verify = fields.get("Verify")
    else:
        if fields["Attestation"] != "gsd-path/attestation/v2":
            return None, "unknown attestation version"
        try:
            recorded_verify = json.loads(fields.get("Verify-JSON", ""))
        except json.JSONDecodeError:
            return None, "attestation Verify-JSON is invalid"
    if not verify.strip() or recorded_verify != verify:
        return None, "body Verify: differs from the task's ## Verify command"
    ledger = run_git(repo, "show", f"{sha}:{VERIFY_LEDGER_PATH}")
    if ledger.returncode != 0:
        return None, "attestation commit carries no verify ledger"
    try:
        entries = _common.parse_verify_ledger(ledger.stdout)
        if legacy:
            matches = [e for e in entries if e.get("schema") is None and e["command"] == verify and e["commit"] == head]
            passed = bool(matches) and matches[-1]["result"] == "pass"
        else:
            passed = _ledger_pass(entries, verify, head)
        if not passed:
            return None, "verify ledger in the attestation has no passing run at Head:"
    except ValueError as error:
        return None, str(error)
    declared, declared_error = _declared_task_paths(after_fields)
    if declared_error or declared is None:
        return None, declared_error or "attested task files are unreadable"
    expected_files = _attested_changes(repo, base, head, declared)
    if not expected_files:
        return None, "no declared file changed between Base: and Head:"
    if files != expected_files:
        return None, "body Files: does not match the declared changes between Base: and Head:"
    expected_body = attest_commit_body(
        task_file, base, head, expected_files, verify, fields["Ruling"], legacy=legacy
    )
    if body.strip() != expected_body.strip():
        return None, "attestation body is not canonical"
    try:
        current_oid = _clean_blob_oid(repo, task_file, task_text, write=False)
        after_oid = _regular_blob_oid(repo, sha, task_file)
        head_oid = _regular_blob_oid(repo, "HEAD", task_file) if compare_head else after_oid
    except IsolationError as error:
        return None, str(error)
    if current_oid != after_oid or head_oid != after_oid:
        return None, "current done task differs from its attestation"
    return base, None


REBASE_ADOPTION_SCHEMA = "gsd-path/rebase-adoption/v1"
REBASE_ADOPTION_RECEIPT = "build/rebase-adoption.json"
REBASE_ADOPTION_PATH = ".project/" + REBASE_ADOPTION_RECEIPT


def _one_landing(history: Dict[str, list[tuple[str, str]]], subject: str) -> tuple[str, str]:
    """The single (sha, body) landing for `subject`; adoption needs exactly one."""
    candidates = history.get(subject, [])
    if len(candidates) != 1:
        raise IsolationError("rebase adoption requires one landing: " + subject)
    return candidates[0]


def _committed_task_paths(repo: Path, revision: str) -> list[str]:
    return git_text(repo, "ls-tree", "-r", "--name-only", revision, "--", ".project/tasks").splitlines()


def _ordered_edits(repo: Path, sha: str) -> list[bytes]:
    """Every changed byte, path, mode and binary payload of `sha`; hunk
    coordinates and content-addressed index headers excluded."""
    result = subprocess.run(
        ("git", "-C", str(repo), "diff", "--binary", "--full-index", "--no-renames",
         "--unified=0", sha + "^", sha),
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).decode("utf-8", errors="replace").strip()
        raise IsolationError(detail or "git command failed")
    return [line for line in io.BytesIO(result.stdout)
            if not line.startswith((b"index ", b"@@ "))]


def _task_contract_section(text: str) -> str:
    """Everything before the task's `## Log`: the part adoption keeps immutable."""
    before, separator, _ = text.partition("\n## Log\n")
    if not separator:
        raise IsolationError("task is missing its Log boundary")
    return before


def _task_proof(
    repo: Path,
    path: str,
    original: tuple[str, str],
    rebased: tuple[str, str],
    adopted: str,
    current_text: str,
) -> Dict[str, object]:
    """One receipt row: `rebased` replays the strictly proven `original` landing."""
    (original_sha, original_body), (rebased_sha, rebased_body) = original, rebased
    original_text = git_text(repo, "show", f"{original_sha}:{path}")
    fields, error = task_frontmatter(original_text)
    if error or fields is None:
        raise IsolationError(error or "invalid original task")
    base = str(fields.get("base", ""))
    _, error = _prove_task_commit(repo, original_sha, original_body, path, base, None)
    if error:
        raise IsolationError("original landing is invalid: " + error)
    parent, error = _single_parent(repo, rebased_sha)
    if error or parent is None:
        raise IsolationError(error or "invalid rebased parent")
    # Subjects already match: both landings were looked up under the same subject.
    if original_body != rebased_body:
        raise IsolationError("rebased landing message differs")
    if _ordered_edits(repo, original_sha) != _ordered_edits(repo, rebased_sha):
        raise IsolationError("rebased landing changes different bytes, paths or modes")
    if _regular_blob_oid(repo, original_sha, path) != _regular_blob_oid(repo, rebased_sha, path):
        raise IsolationError("rebased task differs from original landing")
    _regular_blob_oid(repo, adopted, path)  # rejects a symlinked task at the adopted head
    if _task_contract_section(current_text) != _task_contract_section(original_text):
        raise IsolationError("adopted task contract differs from original landing")
    return {"path": path, "original_landing": original_sha, "rebased_landing": rebased_sha,
            "original_base": base, "original_task": original_text,
            "adopted_task": current_text,
            "context_changed": git_text(repo, "diff", "--binary", original_sha + "^", original_sha)
                               != git_text(repo, "diff", "--binary", rebased_sha + "^", rebased_sha)}


def adopt_rebase(primary: Path, original_head: str, head: str, ruling: str) -> Dict[str, object]:
    """Compute the owner-ruled receipt adopting every done task's rebased landing.

    Adoption attests a pinned rebased revision, not behavioral equivalence or
    final acceptance: each done task needs its original canonical landing on
    `original_head`, one landing with identical message and ordered edits on
    `head`, and an unchanged task contract. Pending tasks are skipped; tasks in
    flight cannot be adopted.
    """
    if not ruling.strip():
        raise IsolationError("an explicit owner ruling is required")
    for sha in (original_head, head):
        require_commit(primary, require_full_sha(sha))
    if original_head == head:
        raise IsolationError("original and adopted heads must differ")
    old, new = _first_parent_history(primary, original_head), _first_parent_history(primary, head)
    paths = _committed_task_paths(primary, head)
    if not paths:
        raise IsolationError("no committed task inventory")
    tasks = []
    for path in paths:
        text = git_text(primary, "show", f"{head}:{path}")
        fields, error = task_frontmatter(text)
        if error or fields is None:
            raise IsolationError(f"{path}: {error or 'unreadable task frontmatter'}")
        status = str(fields.get("status", ""))
        if status == "pending":
            continue
        if status != "done":
            raise IsolationError(f"rebasing a {status} task is unsupported: {path}")
        subject = task_commit_subject(str(fields.get("id", "")), str(fields.get("title", "")))
        tasks.append(_task_proof(primary, path, _one_landing(old, subject), _one_landing(new, subject), head, text))
    return {"schema": REBASE_ADOPTION_SCHEMA, "original_head": original_head, "head": head,
            "ruling": ruling.strip(), "tasks": tasks}


# Proof outcomes per process, including failures: git objects are immutable, so
# a receipt or range that failed once fails for every task that asks again.
_ADOPTION_MEMO: Dict[tuple, tuple[bool, object]] = {}


def _memoized(key: tuple, compute):
    if key not in _ADOPTION_MEMO:
        try:
            _ADOPTION_MEMO[key] = (True, compute())
        except IsolationError as error:
            _ADOPTION_MEMO[key] = (False, error)
    ok, value = _ADOPTION_MEMO[key]
    if not ok:
        raise value
    return value


def _require_landings_after(repo: Path, adopted: str, head: str) -> None:
    """After adoption every product change must be a strictly proven landing."""
    _memoized(("landings", str(repo), adopted, head), lambda: _check_landings_after(repo, adopted, head))


def _check_landings_after(repo: Path, adopted: str, head: str) -> None:
    if run_git(repo, "merge-base", "--is-ancestor", adopted, head).returncode:
        raise IsolationError("adopted revision is not an ancestor")
    inventory = set(_committed_task_paths(repo, head))
    archived_paths = git_text(
        repo, "ls-tree", "-r", "--name-only", head, "--", ".project/archive"
    ).splitlines()
    for path in archived_paths:
        match = re.fullmatch(r"\.project/archive/[^/]+/tasks/([^/]+\.md)", path)
        if match:
            inventory.add(".project/tasks/" + match.group(1))
    for sha, _, body in _first_parent_records(repo, f"{adopted}..{head}"):
        changed = git_output(repo, "diff", "--name-only", sha + "^", sha).splitlines()
        # Bookkeeping, including real attestations, cannot change product paths.
        if all(path.startswith(BOOKKEEPING_PREFIXES) for path in changed):
            continue
        fields, _ = _attest_body_fields(body)
        task_file, base = fields.get("Task", ""), fields.get("Base", "")
        if task_file in inventory and re.fullmatch(r"[0-9a-f]{40}", base):
            _, error = _prove_task_commit(repo, sha, body, task_file, base, None)
            if error is None:
                continue
        raise IsolationError("product changed outside a proven landing after the adopted revision")


def _receipt_path(project_root: Path) -> Path:
    """The adoption receipt beside a live (.project/) or archived project root."""
    path = project_root / REBASE_ADOPTION_RECEIPT
    try:
        resolved = path.resolve()
    except (RuntimeError, OSError) as error:
        raise IsolationError(f"unsafe rebase adoption receipt path: {error}") from error
    if resolved != path.absolute():
        raise IsolationError("unsafe rebase adoption receipt path")
    return path


def _receipt_bytes(project_root: Path) -> Optional[bytes]:
    """The receipt's bytes, or None when the project root has no receipt."""
    path = _receipt_path(project_root)
    if not os.path.lexists(path):
        return None
    if not path.is_file():
        raise IsolationError("rebase adoption receipt is not a regular file")
    try:
        return path.read_bytes()
    except OSError as error:
        raise IsolationError(str(error)) from error


def _validated_receipt(repo: Path, raw: bytes) -> Dict[str, object]:
    """Parse and recompute a receipt once per process; git objects are immutable."""
    key = ("receipt", str(repo), hashlib.sha256(raw).hexdigest())
    return _memoized(key, lambda: _validate_receipt(repo, raw))


def _validate_receipt(repo: Path, raw: bytes) -> Dict[str, object]:
    try:
        receipt = json.loads(raw)
        if not isinstance(receipt, dict) or receipt.get("schema") != REBASE_ADOPTION_SCHEMA:
            raise IsolationError("unknown schema")
        for field in ("original_head", "head"):
            if not isinstance(receipt.get(field), str):
                raise IsolationError(f"{field} must be a full lowercase SHA")
            require_full_sha(receipt[field])
        if not isinstance(receipt.get("ruling"), str) or not receipt["ruling"].strip():
            raise IsolationError("ruling must be a non-empty string")
        if not isinstance(receipt.get("tasks"), list) or any(
            not isinstance(row, dict) for row in receipt["tasks"]
        ):
            raise IsolationError("tasks must be a list of objects")
        expected = adopt_rebase(repo, receipt["original_head"], receipt["head"], receipt["ruling"])
    except (KeyError, TypeError, ValueError) as error:
        raise IsolationError(str(error)) from error
    if receipt != expected:
        raise IsolationError("receipt does not match recomputed Git evidence")
    return receipt


def _prove_rebase_adoption(
    repo: Path, project_root: Path, task_file: str, head: str, landing: str, current_text: str
) -> Optional[str]:
    """Return the original base the receipt binds to `landing`; None without a receipt.

    `project_root` is the task artifact's own root: `.project` for live tasks,
    `.project/archive/<n>` for archived ones.
    """
    raw = _receipt_bytes(project_root)
    if raw is None:
        return None
    receipt = _validated_receipt(repo, raw)
    if receipt["head"] != head:
        _require_landings_after(repo, receipt["head"], head)
    rows = [row for row in receipt["tasks"] if row["path"] == task_file]
    if len(rows) != 1 or rows[0]["rebased_landing"] != landing:
        raise IsolationError("receipt does not bind this landing")
    if rows[0]["adopted_task"] != current_text:
        raise IsolationError("current task differs from adopted task")
    return str(rows[0]["original_base"])


def record_rebase_adoption(
    primary: Path, original_head: str, head: str, ruling: str
) -> Dict[str, object]:
    """Write the adoption receipt for the bound milestone worktree at `head`."""
    primary = require_directory(primary, "primary worktree")
    if worktree_root(primary) != primary:
        raise IsolationError(f"primary is not its Git root: {primary}")
    bound = require_bound(primary)
    if current_sha(primary) != head:
        raise IsolationError("HEAD differs from approved adopted revision")
    receipt = adopt_rebase(primary, original_head, head, ruling)
    existing = _receipt_bytes(primary / ".project")
    try:
        if existing is not None and json.loads(existing) != receipt:
            raise IsolationError("another adoption receipt already exists")
    except ValueError as error:
        raise IsolationError(f"unreadable existing receipt: {error}") from error
    target = _receipt_path(primary / ".project")
    _common.atomic_write(target, json.dumps(receipt, indent=2) + "\n")
    return {"bound_branch": bound, "head": head, "path": str(target),
            "tasks": len(receipt["tasks"]), "verdict": "adopted"}


def publication_base(repo: Path, branch: str, ship_commit: str) -> Optional[str]:
    """The adopted head a shipped, owner-adopted milestone may advance from.

    Returns None when the milestone is not an adopted one; raises when the
    archived receipt, ship commit, or archived tasks fail proof.
    """
    if __package__:
        from .pipeline_state import load_state
    else:
        try:
            from pipeline_state import load_state
        except ImportError:  # pragma: no cover - package import used by tests
            from scripts.pipeline_state import load_state
    repo = require_directory(repo, "repository")
    state, state_text, _ = load_state(repo)
    if (state.phase, state.status, state.integration, state.branch) != (
        "shipped", "done", "direct", branch
    ) or state.archive is None:
        return None
    raw = _receipt_bytes(repo / state.archive)
    if raw is None:
        return None
    if current_sha(repo) != ship_commit or uncommitted_paths(repo):
        raise IsolationError("publication requires the clean ship commit")
    if git_text(repo, "show", f"{ship_commit}:.project/STATE.md") != state_text:
        raise IsolationError("ship state differs from committed state")
    receipt = _validated_receipt(repo, raw)
    parent, error = _single_parent(repo, ship_commit)
    if error or parent != receipt["head"]:
        raise IsolationError("ship parent is not the adopted revision")
    changed = git_output(repo, "diff", "--name-only", parent, ship_commit).splitlines()
    if any(not name.startswith(".project/") for name in changed):
        raise IsolationError("ship commit changes product files")
    expected = (ship_subject(Path(state.archive).name) + "\n\n"
                + ship_commit_body(state.archive, parent)).strip()
    if git_text(repo, "show", "-s", "--format=%B", ship_commit).strip() != expected:
        raise IsolationError("ship commit message is not canonical")
    for row in receipt["tasks"]:
        name = Path(str(row["path"])).name
        task = _real_file(repo, f"{state.archive}/tasks/{name}", "archived task")
        if _read_task_text(task)[0] != row["adopted_task"]:
            raise IsolationError("archived task differs from adopted record")
    return parent


def attest(
    primary: Path, task_file: str, ruling: str, base: Optional[str] = None
) -> Dict[str, object]:
    """Record an owner ruling that a done task's work is already on the branch.

    The attestation is one .project/-only commit that stamps the task's landed
    state (and carries an uncommitted verify-ledger line) and names the base,
    the attested HEAD, the declared files that changed between them, the task
    Verify recorded as passing at that HEAD, and the ruling verbatim. `recover`
    reports it as `attested`, never `recovered`.
    """
    primary = require_directory(primary, "primary worktree")
    if worktree_root(primary) != primary:
        raise IsolationError(f"primary is not its Git root: {primary}")
    bound = require_bound(primary)
    task_file = relative_posix(task_file)
    if not task_file.startswith(".project/tasks/"):
        raise IsolationError("task file must live under .project/tasks/")
    ruling_text = " ".join(ruling.split())
    if not ruling_text:
        raise IsolationError("--ruling must not be empty")
    pending = uncommitted_paths(primary)
    dirty = sorted(pending - BOOKKEEPING_PATHS)
    if dirty:
        raise IsolationError("primary worktree is dirty: " + ", ".join(dirty))
    head = current_sha(primary)
    task_path = primary / task_file
    task_text, task_mode = _read_task_text(task_path)
    fields, error = task_frontmatter(task_text)
    if error or fields is None:
        raise IsolationError(error or "unreadable task frontmatter")
    task_id, title = str(fields.get("id", "")), str(fields.get("title", ""))
    validate_task_id(task_id)
    if fields.get("status") != "done":
        raise IsolationError("only a done task can be attested")
    try:
        subject = attest_commit_subject(task_id, title)
    except ValueError as exc:
        raise IsolationError(str(exc)) from exc
    report = recover(primary, Path(task_file).parent)
    mine = next((task for task in report["tasks"] if task.get("task_id") == task_id), None)
    if mine is None:
        raise IsolationError(f"task recovery did not report {task_id}: {report.get('reason', '')}")
    if mine["verdict"] in LANDED_VERDICTS:
        raise IsolationError(f"task is already {mine['verdict']} at {mine['commit']}")
    reason = str(mine.get("reason", ""))
    if mine["verdict"] != "block" or not reason.startswith(
        ("done but no landing commit proves it", "done task has invalid base")
    ):
        raise IsolationError(f"task recovery is not a missing landing: {reason or mine['verdict']}")
    if mine.get("rejected"):
        raise IsolationError(
            "task has rejected landing evidence on the branch; resolve it before attesting: "
            + "; ".join(str(item.get("reason", "")) for item in mine["rejected"])
        )
    if mine.get("worktree") is not None or mine.get("task_branch") is not None:
        raise IsolationError("task retains isolation; retire it before attesting")
    recorded = str(fields.get("base", ""))
    resolved_base = require_commit(primary, base or recorded)
    if base and recorded not in {"", "null"} and not resolved_base.startswith(recorded):
        raise IsolationError("--base may only repair the recorded base, not replace it")
    if run_git(primary, "merge-base", "--is-ancestor", resolved_base, head).returncode != 0:
        raise IsolationError("base is not an ancestor of HEAD")
    _regular_blob_oid(primary, resolved_base, task_file)
    contract_error = _task_contract_error(
        git_text(primary, "show", f"{resolved_base}:{task_file}"), task_text, "task"
    )
    if contract_error:
        raise IsolationError(contract_error + "; only landing metadata and an appended log may change")
    declared, declared_error = _declared_task_paths(fields)
    if declared_error or declared is None:
        raise IsolationError(declared_error or "task files are unreadable")
    changed = _attested_changes(primary, resolved_base, head, declared)
    if not changed:
        raise IsolationError("no declared file changed between the base and HEAD; nothing to attest")
    verify = task_verify_command(task_text)
    if not verify:
        raise IsolationError("task has no ## Verify bash command")
    if not _verify_ledger_pass(primary, verify, head):
        raise IsolationError(
            f"verify ledger has no passing run of the task Verify at {head}; "
            "run it and record it with build_state.py verify-record first"
        )
    frontmatter, body = split_frontmatter(task_text)
    frontmatter = [
        f"base: {resolved_base}" if _frontmatter_key(line) == "base" else line
        for line in frontmatter
    ]
    normalized = "---\n" + "\n".join(frontmatter) + "\n---\n" + body
    stamped = _landed_task_text(normalized, resolved_base)
    if not stamped.endswith("\n"):
        stamped += "\n"
    stamped += f"- attested: {ruling_text}\n"
    task_bytes = task_text.encode("utf-8")
    index_tree = git_output(primary, "write-tree")
    commit_body = attest_commit_body(task_file, resolved_base, head, changed, verify, ruling_text)
    try:
        _replace_regular_file(task_path, stamped.encode("utf-8"), task_mode)
        # The ledger line proving Verify at HEAD travels inside the attestation.
        commit = _commit_pending(
            primary, {task_file, *(pending & {VERIFY_LEDGER_PATH})}, subject, commit_body
        )
    except BaseException as error:
        try:
            _restore_landing_state(primary, task_path, task_bytes, task_mode, index_tree)
        except IsolationError as restore_error:
            raise IsolationError(f"{error}; {restore_error}") from error
        raise
    _, proof_error = _prove_attest_commit(primary, commit, commit_body.strip(), task_file, stamped)
    if proof_error:
        # Move HEAD back and restore the index and task file; leave every other
        # worktree path (ledger, discussion records) exactly as it was.
        if current_sha(primary) != commit:
            raise IsolationError("HEAD moved after the rejected attestation commit")
        moved = run_git(primary, "update-ref", "HEAD", head, commit)
        if moved.returncode != 0:
            raise IsolationError((moved.stderr or moved.stdout).strip() or "could not restore HEAD")
        _restore_landing_state(primary, task_path, task_bytes, task_mode, index_tree)
        raise IsolationError(f"attestation proof failed: {proof_error}")
    return {
        "bound_branch": bound,
        "commit": commit,
        "base": resolved_base,
        "head": head,
        "files": changed,
        "subject": subject,
        "verdict": "attested",
    }


def _committed_ship_active(repo: Path) -> bool:
    """True when the STATE.md committed at HEAD is ship/active."""

    result = run_git(repo, "show", "HEAD:.project/STATE.md")
    if result.returncode != 0:
        return False
    frontmatter = result.stdout.split("\n---", 1)[0]
    fields = {
        key: _unquote(value)
        for key, value in re.findall(r"(?m)^(phase|status):(.*)$", frontmatter)
    }
    return fields.get("phase") == "ship" and fields.get("status") == "active"


def _patch_reentry_build_active(repo: Path) -> bool:
    """True when the worktree STATE is the sanctioned patch-re-entry build.

    A blocked final review leaves HEAD at `build: complete milestone`
    (ship/active) on purpose: the patch plan runs uncommitted and the patch
    build's own checkpoint commits the artifacts (SHIP.md). This reads the
    worktree STATE the checkpoint is about to commit and accepts only the
    documented shape: the Log ends with the build restart, the event before
    it closes the plan stay with the patch approval, and that stay opened
    with `patch plan reopened` — a resumed planner logs `patch planning
    blocked` and `planning resumed` inside the same stay (#531). A
    hand-flipped build/active during final review carries no such Log tail
    and stays refused (#429, #526).
    """

    state = repo / ".project" / "STATE.md"
    try:
        text = state.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    frontmatter = text.split("\n---", 1)[0]
    fields = {
        key: _unquote(value)
        for key, value in re.findall(r"(?m)^(phase|status):(.*)$", frontmatter)
    }
    if not (fields.get("phase") == "build" and fields.get("status") == "active"):
        return False
    events: List[Tuple[str, str]] = []
    for line in text.splitlines():
        match = re.fullmatch(r"- \d{4}-\d{2}-\d{2} — (\S+) — (.+)", line)
        if match:
            events.append((match.group(1), match.group(2)))
    # The final event must be the build restart, the event before it must
    # close the plan stay with the patch approval, and that stay must open
    # with the reopen; every plan event between them (a blocked, resumed
    # planner) stays inside the run (#531).
    if len(events) < 2 or events[-1] != ("build", "build started"):
        return False
    if events[-2] != ("plan", "patch plan approved"):
        return False
    stay = 0
    for phase, _event in reversed(events[:-1]):
        if phase != "plan":
            break
        stay += 1
    return events[-(stay + 1)] == ("plan", "patch plan reopened")


def checkpoint(
    repo: Path,
    expected_head: str,
    subject: str,
    body: str,
    allow_paths: Sequence[str],
) -> Dict[str, object]:
    """Create one allowlisted pipeline checkpoint with a canonical message."""

    repo = require_directory(repo, "primary worktree")
    if worktree_root(repo) != repo:
        raise IsolationError(f"primary is not its Git root: {repo}")
    require_bound(repo)
    expected = require_commit(repo, require_full_sha(expected_head))
    _validate_checkpoint_message(subject.strip(), body)
    allowed = [relative_posix(path).rstrip("/") for path in allow_paths]
    if not allowed or any(
        path in {"", "."}
        or not (path == ".project" or path.startswith(".project/"))
        for path in allowed
    ):
        raise IsolationError("checkpoint allow paths must stay under .project/")
    current = current_sha(repo)
    if current != expected:
        parents = git_output(repo, "show", "-s", "--format=%P", current).split()
        actual_subject = git_output(repo, "show", "-s", "--format=%s", current)
        actual_body = git_output(repo, "show", "-s", "--format=%b", current)
        paths = committed_paths_since(repo, expected) if parents == [expected] else set()
        paths_allowed = paths and all(
            any(
                path == allowed_path or path.startswith(allowed_path + "/")
                for allowed_path in allowed
            )
            for path in paths
        )
        if (
            parents == [expected]
            and actual_subject == subject.strip()
            and actual_body == body.strip()
            and paths_allowed
            and not uncommitted_paths(repo)
        ):
            return {
                "commit": current,
                "paths": sorted(paths),
                "status": "already-complete",
                "subject": subject.strip(),
            }
        raise IsolationError("primary HEAD differs from --expected-head")
    if (
        subject.strip().startswith("build:")
        and _committed_ship_active(repo)
        and not _patch_reentry_build_active(repo)
    ):
        raise IsolationError(
            "STATE is ship/active: final review creates no pre-ship commit; leave its "
            "outputs uncommitted for archive_milestone.py, and send findings through "
            "the patch plan (see SHIP.md)"
        )
    pending = uncommitted_paths(repo)
    forced: Set[str] = set()
    # Build only: an approval undo resets to a parent without the ledger and would drop it.
    if (
        subject.strip().startswith("build:")
        and any(
            VERIFY_LEDGER_PATH == path or VERIFY_LEDGER_PATH.startswith(path + "/")
            for path in allowed
        )
        and ignored_legacy_ledger(repo)
    ):
        try:
            _common.verify_ledger_entries(repo / VERIFY_LEDGER_PATH)
        except ValueError as error:
            raise IsolationError(str(error)) from error
        forced.add(VERIFY_LEDGER_PATH)
        pending.add(VERIFY_LEDGER_PATH)
    if not pending:
        raise IsolationError("no changes to checkpoint")
    unexpected = sorted(
        path
        for path in pending
        if not any(
            path == allowed_path or path.startswith(allowed_path + "/")
            for allowed_path in allowed
        )
    )
    if unexpected:
        raise IsolationError("unexpected paths: " + ", ".join(unexpected))
    # An unsupported entry violates only if it will exist after this
    # checkpoint commits: _commit_pending stages exactly the pending paths
    # from the worktree, so a staged or completed removal (git rm / git mv)
    # passes and the removal lands here instead of forcing a plain commit
    # (#466). A kept worktree file (rm --cached, untracked junk) would be
    # re-staged and still blocks.
    unsupported = sorted({
        path.split("/")[1]
        for path in pending
        if path.startswith(".project/")
        and path.split("/")[1] not in PROJECT_ENTRIES
        and ((repo / path).exists() or (repo / path).is_symlink())
    })
    if unsupported:
        raise IsolationError(
            "unsupported .project artifacts: " + ", ".join(unsupported)
            + "; remove them before the checkpoint"
        )
    normalized_subject = subject.strip()
    if normalized_subject.startswith("build:"):
        # Build owns fix-task additions and brief repairs, never the task
        # inventory: a deleted or renamed brief is a replan. Abandon moves
        # briefs into .project/archive/ inside the same checkpoint.
        abandon = re.fullmatch(
            r"build: abandon milestone [a-z0-9][a-z0-9-]*", normalized_subject
        )
        archived = set()
        if abandon:
            for path in pending:
                match = re.fullmatch(
                    r"\.project/archive/[^/]+/tasks/([^/]+\.md)", path
                )
                if match and (repo / path).is_file():
                    archived.add(match.group(1))
        removed = sorted(
            path
            for path in pending
            if path.startswith(".project/tasks/")
            and path.endswith(".md")
            and "/" not in path[len(".project/tasks/") :]
            and not (repo / path).is_file()
            and path.rsplit("/", 1)[1] not in archived
        )
        if removed:
            raise IsolationError(
                "build checkpoints never delete or rename task briefs: "
                + ", ".join(removed)
            )
    return {
        "commit": _commit_pending(repo, pending, normalized_subject, body, forced),
        "paths": sorted(pending),
        "status": "committed",
        "subject": normalized_subject,
    }


def _unlanded_task_commits(repo: Path, bound: str, branch: str) -> list[str]:
    """Return branch commits whose patch is not on the bound branch."""
    return [
        line[2:]
        for line in git_output(repo, "cherry", bound, branch).splitlines()
        if line.startswith("+ ")
    ]


def _require_landed_task_branch(
    primary: Path,
    bound: str,
    branch: str,
    landed_commit: Optional[str],
    task_file: Optional[str],
) -> None:
    """Refuse to delete a task branch while it still holds unlanded commits."""
    unlanded = _unlanded_task_commits(primary, bound, branch)
    if not unlanded:
        return
    if landed_commit:
        landed = require_commit(primary, require_full_sha(landed_commit))
        _require_first_parent_commit(primary, bound, landed)
        base = _landing_base(primary, landed)
        proof_error = _task_branch_proof_error(primary, branch, base, landed)
    elif task_file:
        proof_error = _failed_task_branch_proof_error(primary, branch, task_file)
    else:
        proof_error = (
            "pass --landed-commit <landing commit> or --task-file <failed task file>"
        )
    if proof_error:
        raise IsolationError(
            f"refusing to retire {branch}: {len(unlanded)} commit(s) are not landed "
            f"on {bound}: {', '.join(unlanded)}; {proof_error}; run: "
            f"python3 {Path(__file__).resolve()} recover --repo {primary}"
        )


def retire(
    primary: Path,
    worktree: Optional[Path],
    branch: Optional[str],
    force: bool,
    landed_commit: Optional[str] = None,
    task_file: Optional[str] = None,
) -> Dict[str, object]:
    primary = require_directory(primary, "primary worktree")
    bound = require_attached(primary)
    if branch == bound:
        raise IsolationError("refusing to retire the bound branch")
    expected_worktree = (
        _sidecar_path_for_branch(primary, branch) if branch else None
    )
    if worktree is None:
        if expected_worktree is None:
            raise IsolationError("retire requires --worktree or --branch")
        resolved_worktree = expected_worktree
    else:
        resolved_worktree = worktree.resolve()
        if (
            branch
            and not resolved_worktree.exists()
            and expected_worktree is not None
            and resolved_worktree != expected_worktree
        ):
            raise IsolationError("absent worktree path does not match the sidecar branch")
    if resolved_worktree == primary:
        if branch:
            raise IsolationError("refusing to retire a sidecar branch through the primary")
        return {
            "bound_branch": bound,
            "branch": None,
            "retired": False,
            "reason": "serial",
            "worktree": str(primary),
        }
    if not resolved_worktree.exists():
        branch_retired = False
        if branch:
            if branch == bound:
                raise IsolationError("refusing to delete the bound branch")
            if not (
                branch.startswith(TASK_BRANCH_PREFIX)
                or branch.startswith(VERIFY_BRANCH_PREFIX)
            ):
                raise IsolationError(f"refusing to retire unrecognized branch {branch}")
            _delete_task_authorization(primary, branch)
            existing = run_git(
                primary, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"
            )
            if existing.returncode == 0:
                deleted = run_git(primary, "branch", "-d", branch)
                if deleted.returncode != 0 and not force:
                    raise IsolationError(
                        (deleted.stderr or deleted.stdout).strip()
                        or f"could not delete {branch}"
                    )
                if deleted.returncode != 0:
                    if not branch.startswith(TASK_BRANCH_PREFIX):
                        raise IsolationError(
                            "forced branch-only retirement requires a task branch"
                        )
                    if landed_commit:
                        landed = require_commit(primary, require_full_sha(landed_commit))
                        _require_first_parent_commit(primary, bound, landed)
                        base = _landing_base(primary, landed)
                        proof_error = _task_branch_proof_error(
                            primary, branch, base, landed
                        )
                    elif task_file:
                        proof_error = _failed_task_branch_proof_error(
                            primary, branch, task_file
                        )
                    else:
                        raise IsolationError(
                            "forced branch-only task retirement requires --landed-commit or --task-file"
                        )
                    if proof_error:
                        raise IsolationError(proof_error)
                    # A half-retire can leave the missing checkout registered, which blocks -D.
                    if _registered_worktrees(primary).get(resolved_worktree) == f"refs/heads/{branch}":
                        cleared = run_git(
                            primary, "worktree", "remove", str(resolved_worktree)
                        )
                        if cleared.returncode != 0:
                            raise IsolationError(
                                (cleared.stderr or cleared.stdout).strip()
                                or "could not clear stale worktree registration"
                            )
                    deleted = run_git(primary, "branch", "-D", branch)
                    if deleted.returncode != 0:
                        raise IsolationError(
                            (deleted.stderr or deleted.stdout).strip()
                            or f"could not delete {branch}"
                        )
                branch_retired = True
        release_workspace_quietly(primary)
        return {
            "bound_branch": bound,
            "branch": branch,
            "retired": True,
            "reason": "branch-only" if branch_retired else "already-absent",
            "worktree": str(resolved_worktree),
        }
    if worktree_root(resolved_worktree) != resolved_worktree:
        raise IsolationError(f"worktree is not its Git root: {resolved_worktree}")
    if common_git_dir(primary) != common_git_dir(resolved_worktree):
        raise IsolationError("worktree belongs to another repository")
    current = require_attached(resolved_worktree)
    if current == bound:
        raise IsolationError("refusing to retire a worktree on the bound branch")
    if branch and current != branch:
        raise IsolationError(f"worktree is on {current}, expected {branch}")
    if current.startswith(TASK_BRANCH_PREFIX) or current.startswith(VERIFY_BRANCH_PREFIX):
        retire_branch = current
    else:
        raise IsolationError(f"refusing to retire unrecognized branch {current}")
    if retire_branch.startswith(TASK_BRANCH_PREFIX):
        _require_landed_task_branch(
            primary, bound, retire_branch, landed_commit, task_file
        )
    _delete_task_authorization(primary, retire_branch)
    if not force:
        dirty = git_output(
            resolved_worktree, "status", "--porcelain", "--untracked-files=all"
        )
        if dirty:
            raise IsolationError(
                "worktree is dirty; pass --force only from the retry-retirement path"
            )
    _remove_worktree(primary, resolved_worktree, force)
    deleted = run_git(primary, "branch", "-D", retire_branch)
    if deleted.returncode != 0:
        raise IsolationError(
            (deleted.stderr or deleted.stdout).strip() or f"could not delete {retire_branch}"
        )
    release_workspace_quietly(primary)
    return {
        "bound_branch": bound,
        "branch": retire_branch,
        "retired": True,
        "reason": "removed",
        "worktree": str(resolved_worktree),
    }


def retire_unused_verify(
    primary: Path, worktree: Path, base: str, branch: str
) -> Dict[str, object]:
    """Retire a Verify sidecar only when it is provably untouched since creation."""
    primary = require_directory(primary, "primary worktree")
    if worktree_root(primary) != primary:
        raise IsolationError(f"primary is not its Git root: {primary}")
    if not branch.startswith(VERIFY_BRANCH_PREFIX):
        raise IsolationError("unused Verify retirement requires a verify branch")
    expected = _sidecar_path_for_branch(primary, branch)
    resolved_worktree = worktree.resolve()
    if resolved_worktree != expected:
        raise IsolationError("unused Verify path differs from its branch")
    expected_base = require_commit(primary, require_full_sha(base))

    if os.path.lexists(worktree):
        if worktree.is_symlink() or not worktree.is_dir() or worktree.resolve() != worktree:
            raise IsolationError(f"unused Verify path is not an owned worktree: {worktree}")
        if worktree_root(worktree) != worktree:
            raise IsolationError(f"unused Verify path is not its Git root: {worktree}")
        if common_git_dir(primary) != common_git_dir(worktree):
            raise IsolationError("unused Verify sidecar belongs to another repository")
        if require_attached(worktree) != branch:
            raise IsolationError("unused Verify sidecar branch changed")
        if current_sha(worktree) != expected_base:
            raise IsolationError("unused Verify sidecar HEAD changed; preserving it")
        dirty = git_output(
            worktree,
            "status",
            "--porcelain",
            "--untracked-files=all",
            "--ignored=matching",
        )
        if dirty:
            raise IsolationError("unused Verify sidecar has uncommitted files; preserving it")
    else:
        branch_head = run_git(
            primary, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"
        )
        if branch_head.returncode == 0 and branch_head.stdout.strip() != expected_base:
            raise IsolationError("unused Verify branch HEAD changed; preserving it")
        for registered_path, registered_branch in _registered_worktrees(primary).items():
            if registered_branch == f"refs/heads/{branch}" and registered_path != expected:
                raise IsolationError("unused Verify branch is checked out at another path")

    return retire(primary, expected, branch, False)


def retire_stale_verify(primary: Path, worktree: Path, branch: str) -> Dict[str, object]:
    """Retire the Verify sidecar of an earlier prepare-task only when it is proven untouched.

    The reflog of its branch is the record of its creation base. It must hold only the
    creation, at a commit of the bound branch; `retire_unused_verify` then proves the checkout.
    """
    try:
        created = git_output(primary, "reflog", "show", "--format=%H", f"refs/heads/{branch}").split()
        if len(created) != 1:
            raise IsolationError("its branch moved after its creation, or has no record of its creation")
        if run_git(primary, "merge-base", "--is-ancestor", created[0], "HEAD").returncode != 0:
            raise IsolationError("its branch is not at a commit of the bound branch")
        return retire_unused_verify(primary, worktree, created[0], branch)
    except IsolationError as error:
        raise IsolationError(f"Verify sidecar {worktree} is kept: {error}") from error


def parser() -> argparse.ArgumentParser:
    argument_parser = argparse.ArgumentParser(description=__doc__)
    subparsers = argument_parser.add_subparsers(dest="command", required=True)

    isolate_task_parser = subparsers.add_parser(
        "isolate-task", help="create or reuse a named task checkout"
    )
    isolate_task_parser.add_argument("--repo", type=Path, required=True)
    isolate_task_parser.add_argument("--base", required=True)
    isolate_task_parser.add_argument("--task-id", required=True)
    isolate_task_parser.add_argument("--round-size", type=int, required=True)

    activate_task_parser = subparsers.add_parser(
        "activate-task", help="record one helper-owned task dispatch"
    )
    activate_task_parser.add_argument("--repo", type=Path, required=True)
    activate_task_parser.add_argument("--base")
    activate_task_parser.add_argument("--task-id", required=True)
    activate_task_parser.add_argument("--agent")
    activate_task_parser.add_argument("--task-file")
    activate_task_parser.add_argument("--task-branch")
    activate_task_parser.add_argument(
        "--reauthorize", action="store_true",
        help="after a Verify failed in finish for a cause outside the product, "
             "re-record the authorization that finish cleared, for the same live "
             "copy at the same base, without re-isolating (#572). Requires --reason. "
             "Needs this attempt's saved failed Verify and marker; refused after "
             "deactivate-task and for a task that round dispatched. A product "
             "failure needs the full retry"
    )
    activate_task_parser.add_argument(
        "--reason",
        help="with --reauthorize, required: the environmental cause. It is saved in the "
             "attempt record and proves nothing; the operator is responsible for the decision"
    )

    merge_member_parser = subparsers.add_parser(
        "merge-member-upstream", help="merge the member default branch into its bound checkout"
    )
    merge_member_parser.add_argument("--repo", type=Path, required=True, help="coordinator root")
    merge_member_parser.add_argument("--member", required=True)

    isolate_member_parser = subparsers.add_parser(
        "isolate-member-task", help="create a member task sidecar at the member bound tip"
    )
    isolate_member_parser.add_argument("--repo", type=Path, required=True, help="coordinator root")
    isolate_member_parser.add_argument("--member", required=True)
    isolate_member_parser.add_argument("--task-id", required=True)

    activate_member_parser = subparsers.add_parser(
        "activate-member-task", help="record one member task dispatch in its sidecar"
    )
    activate_member_parser.add_argument("--repo", type=Path, required=True, help="coordinator root")
    activate_member_parser.add_argument("--member", required=True)
    activate_member_parser.add_argument("--task-id", required=True)
    activate_member_parser.add_argument("--agent")
    activate_member_parser.add_argument("--task-file")
    activate_member_parser.add_argument("--base")
    activate_member_parser.add_argument(
        "--reauthorize", action="store_true",
        help="re-record the authorization a failed finish cleared, for the same "
             "live copy at the same member base, without re-isolating (#461); "
             "--task-file/--base come from the recorded activation, which the "
             "live copy must match"
    )

    retire_member_parser = subparsers.add_parser(
        "retire-member-task", help="remove a member task sidecar and branch before a retry"
    )
    retire_member_parser.add_argument("--repo", type=Path, required=True, help="coordinator root")
    retire_member_parser.add_argument("--member", required=True)
    retire_member_parser.add_argument("--task-id", required=True)
    retire_member_parser.add_argument("--force", action="store_true",
                                      help="discard a rejected attempt whose Log the coordinator task holds")
    retire_member_parser.add_argument("--task-file")

    runtime_hotfix_parser = subparsers.add_parser(
        "runtime-hotfix",
        help="authorize a runtime hotfix for one active task and re-verify it (#480)",
    )
    runtime_hotfix_parser.add_argument("--repo", type=Path, required=True)
    runtime_hotfix_parser.add_argument("--task-id", required=True)
    runtime_hotfix_parser.add_argument(
        "--runtime", required=True,
        help="64-hex runtime digest printed by runtime_store.py publish, validated before recording",
    )
    runtime_hotfix_parser.add_argument(
        "--authorized-by", required=True,
        help="the authorizing ruling, recorded verbatim in the task Log receipt",
    )
    deactivate_task_parser = subparsers.add_parser(
        "deactivate-task",
        help="revoke one helper-owned task dispatch (parallel tasks only: a serial "
             "task has no task branch and no authorization to deactivate). This "
             "rejects the attempt: --reauthorize refuses it afterwards",
    )
    deactivate_task_parser.add_argument("--repo", type=Path, required=True)
    deactivate_task_parser.add_argument("--task-id", required=True)
    deactivate_task_parser.add_argument(
        "--task-branch", required=True,
        help="the parallel isolate's branch gsd-path-task/<id>",
    )

    probe_parser = subparsers.add_parser(
        "probe-worktree",
        help="create and remove one throwaway worktree; exit 1 when the host refuses it",
    )
    probe_parser.add_argument("--repo", type=Path, required=True)
    probe_parser.add_argument("--placement", choices=("task", "bound", "verify"), default="verify")
    probe_parser.add_argument("--coordinator", type=Path)

    isolate_verify_parser = subparsers.add_parser(
        "isolate-verify", help="create a named verify sidecar"
    )
    isolate_verify_parser.add_argument("--repo", type=Path, required=True)
    isolate_verify_parser.add_argument("--base", required=True)
    isolate_verify_parser.add_argument("--name", required=True)
    isolate_verify_parser.add_argument("--historical-task")

    land_parser = subparsers.add_parser("land", help="commit a task onto the bound branch")
    land_parser.add_argument("--repo", type=Path, required=True)
    land_parser.add_argument("--source", type=Path, required=True)
    land_parser.add_argument("--base", required=True)
    land_parser.add_argument("--task-id", required=True)
    land_parser.add_argument("--title", required=True)
    land_parser.add_argument("--task-file", required=True)
    land_parser.add_argument("--allow-path", action="append", default=[], dest="allow_paths")

    attest_parser = subparsers.add_parser(
        "attest", help="record an owner ruling that a done task's work is already on the branch"
    )
    attest_parser.add_argument("--repo", type=Path, required=True)
    attest_parser.add_argument("--task-file", required=True)
    attest_parser.add_argument("--ruling", required=True)
    attest_parser.add_argument("--base", help="full or abbreviated base SHA; defaults to the task's recorded base")

    adopt_parser = subparsers.add_parser(
        "adopt-rebase", help="record an owner ruling adopting every done task's rebased landing"
    )
    adopt_parser.add_argument("--repo", type=Path, required=True)
    adopt_parser.add_argument("--original-head", required=True, help="preserved original tip, full SHA")
    adopt_parser.add_argument("--head", required=True, help="rebased HEAD being adopted, full SHA")
    adopt_parser.add_argument("--ruling", required=True)

    recover_parser = subparsers.add_parser(
        "recover", help="prove landed task commits from git; read-only"
    )
    recover_parser.add_argument("--repo", type=Path, required=True)
    recover_parser.add_argument("--tasks-dir", type=Path, default=Path(".project/tasks"))

    collect_parser = subparsers.add_parser(
        "collect-artifact", help="atomically collect one verified sidecar artifact"
    )
    collect_parser.add_argument("--repo", type=Path, required=True)
    collect_parser.add_argument("--source", type=Path, required=True)
    collect_parser.add_argument("--base", required=True)
    collect_parser.add_argument("--branch", required=True)
    collect_parser.add_argument("--source-path", required=True)
    collect_parser.add_argument("--destination-path", required=True)
    collect_parser.add_argument(
        "--expected-destination",
        help="base or the recorded SHA-256 of an existing destination",
    )

    checkpoint_parser = subparsers.add_parser(
        "checkpoint", help="commit allowlisted pipeline bookkeeping"
    )
    checkpoint_parser.add_argument("--repo", type=Path, required=True)
    checkpoint_parser.add_argument("--expected-head", required=True)
    checkpoint_parser.add_argument("--subject", required=True)
    checkpoint_parser.add_argument("--body", required=True)
    checkpoint_parser.add_argument(
        "--allow-path", action="append", required=True, dest="allow_paths"
    )

    retire_parser = subparsers.add_parser("retire", help="remove a named sidecar checkout")
    retire_parser.add_argument("--repo", type=Path, required=True)
    retire_parser.add_argument("--worktree", type=Path)
    retire_parser.add_argument("--branch")
    retire_parser.add_argument("--force", action="store_true")
    retire_parser.add_argument("--landed-commit")
    retire_parser.add_argument("--task-file")
    return argument_parser


def main(argv: Optional[Sequence[str]] = None, *, probed: Sequence[Tuple[Path, str]] = ()) -> int:
    argument_parser = parser()
    arguments = argument_parser.parse_args(argv)
    try:
        if arguments.command == "activate-task" and (
            (arguments.reauthorize and (
                arguments.reason is None
                or arguments.agent or arguments.task_file or arguments.base or arguments.task_branch))
            or (not arguments.reauthorize and (
                arguments.reason is not None
                or not (arguments.agent and arguments.task_file and arguments.base)))
        ):
            argument_parser.error(
                "activate-task requires --agent, --task-file, and --base, "
                "or only --reauthorize and --reason (which use the recorded activation)"
            )
        if arguments.command == "activate-member-task" and (
            (arguments.reauthorize and (arguments.agent or arguments.task_file or arguments.base))
            or (not arguments.reauthorize
                and not (arguments.agent and arguments.task_file and arguments.base))
        ):
            argument_parser.error(
                "activate-member-task requires --agent, --task-file, and --base, "
                "or --reauthorize alone (which uses the recorded activation)"
            )
        # Hosts can invoke these directly, including after an update between prepare and activate.
        if arguments.command in ("isolate-task", "isolate-verify", "activate-task", "retire", "runtime-hotfix",
                                 "isolate-member-task", "activate-member-task", "retire-member-task"):
            if arguments.command in ("isolate-task", "isolate-member-task"):
                placements = task_placements(arguments.repo, getattr(arguments, "member", None),
                                             getattr(arguments, "round_size", 1))
            elif arguments.command == "activate-task":
                placements = [(dispatch_primary(arguments.repo), "verify")]
            elif getattr(arguments, "member", None):
                placements = [(member_checkout(arguments.repo, arguments.member)[0], "task")]
            else:
                kind = "verify"
                if arguments.command == "retire" and (
                    (arguments.branch or "").startswith(TASK_BRANCH_PREFIX)
                    or (arguments.worktree and arguments.worktree.parent.name == "task")
                ):
                    kind = "task"
                placements = [(arguments.repo, kind)]
            for checkout, kind in placements:
                if (checkout.resolve(), kind) in probed:
                    continue
                probe = probe_worktree(checkout, kind)
                if probe["status"] != "ok":
                    raise IsolationError(str(probe["message"]))
        if arguments.command == "isolate-task":
            result = isolate_task(
                arguments.repo,
                arguments.base,
                arguments.task_id,
                arguments.round_size,
            )
        elif arguments.command == "activate-task":
            if arguments.reauthorize:
                result = reauthorize_task(arguments.repo, arguments.task_id, arguments.reason)
            else:
                result = activate_task(
                    arguments.repo,
                    arguments.base,
                    arguments.task_id,
                    arguments.agent,
                    arguments.task_file,
                    arguments.task_branch,
                )
        elif arguments.command == "merge-member-upstream":
            local_only = {"GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": ""}
            previous = {key: os.environ.get(key) for key in local_only}
            os.environ.update(local_only)
            try:
                result = merge_member_upstream(arguments.repo, arguments.member)
            except (OSError, ValueError, KeyError) as error:
                raise IsolationError(f"{arguments.repo}: {error}. Check the named file and retry.") from error
            finally:
                for key, value in previous.items():
                    if value is None:
                        del os.environ[key]
                    else:
                        os.environ[key] = value
        elif arguments.command == "isolate-member-task":
            result = isolate_member_task(arguments.repo, arguments.member, arguments.task_id)
        elif arguments.command == "activate-member-task":
            if arguments.reauthorize:
                result = reauthorize_member_task(arguments.repo, arguments.member, arguments.task_id)
            else:
                result = activate_member_task(arguments.repo, arguments.member, arguments.task_id,
                                              arguments.agent, arguments.task_file, arguments.base)
        elif arguments.command == "retire-member-task":
            copy_rejected = retire_member_task(arguments.repo, arguments.member, arguments.task_id,
                                               arguments.force, arguments.task_file)
            result = {"member": arguments.member, "retired": True, "task_id": arguments.task_id}
            if copy_rejected:
                result["copy_rejected"] = copy_rejected
        elif arguments.command == "runtime-hotfix":
            result = runtime_hotfix(
                arguments.repo,
                arguments.task_id,
                arguments.runtime,
                arguments.authorized_by,
            )
        elif arguments.command == "deactivate-task":
            result = reject_task(
                arguments.repo,
                arguments.task_id,
                arguments.task_branch,
            )
        elif arguments.command == "probe-worktree":
            result = probe_worktree(arguments.repo, arguments.placement, arguments.coordinator)
            if result["status"] != "ok":
                print(json.dumps(result, sort_keys=True))
                print(result["message"], file=sys.stderr)
                return 1
        elif arguments.command == "isolate-verify":
            result = isolate_verify(arguments.repo, arguments.base, arguments.name, arguments.historical_task)
        elif arguments.command == "land":
            result = land(
                arguments.repo,
                arguments.source,
                arguments.base,
                arguments.task_id,
                arguments.title,
                arguments.task_file,
                arguments.allow_paths,
            )
        elif arguments.command == "attest":
            result = attest(
                arguments.repo, arguments.task_file, arguments.ruling, arguments.base
            )
        elif arguments.command == "adopt-rebase":
            result = record_rebase_adoption(
                arguments.repo, arguments.original_head, arguments.head, arguments.ruling
            )
        elif arguments.command == "recover":
            result = recover(arguments.repo, arguments.tasks_dir)
        elif arguments.command == "collect-artifact":
            result = collect_artifact(
                arguments.repo,
                arguments.source,
                arguments.base,
                arguments.branch,
                arguments.source_path,
                arguments.destination_path,
                arguments.expected_destination,
            )
        elif arguments.command == "checkpoint":
            result = checkpoint(
                arguments.repo,
                arguments.expected_head,
                arguments.subject,
                arguments.body,
                arguments.allow_paths,
            )
        else:
            result = retire(
                arguments.repo,
                arguments.worktree,
                arguments.branch,
                arguments.force,
                arguments.landed_commit,
                arguments.task_file,
            )
    except IsolationError as error:
        print(str(error), file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
