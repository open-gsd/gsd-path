#!/usr/bin/env python3
# gsd-path project runtime
"""Deterministic GSD Path branch names and pipeline commit messages.

Bound work lives on `gsd-path/M00N` for that milestone. The remote default
that STATE.md records (`main` when unrecorded) stays a separate trunk. Ship
merges the bound branch onto it;
the next milestone binds a new unused `gsd-path/M00N` and retires the
integrated previous branch, locally and on origin.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
import subprocess
import sys

# Runtime helpers must not modify their immutable installation.
sys.dont_write_bytecode = True
from pathlib import Path
from typing import Optional, Sequence

if __package__:
    from . import _common
else:
    try:
        import _common
    except ImportError:  # pragma: no cover - package import used by tests
        from scripts import _common


ARCHIVE_NAME_RE = re.compile(r"^(\d{3,})-([a-z0-9][a-z0-9-]*)$")
BOUND_BRANCH_RE = _common.BOUND_BRANCH_RE
MILESTONE_ID_RE = re.compile(r"^M(\d{3,})$")

LEGACY_SHIP_PREFIX = "ship: "
LEGACY_INTEGRATE_PREFIX = "integrate: "
LEGACY_BIND_NEXT_JOURNAL_SCHEMA = "gsd-path/bind-next-journal/v1"
BIND_NEXT_JOURNAL_SCHEMA = "gsd-path/bind-next-journal/v2"
BIND_NEXT_JOURNAL_DIR = "gsd-path-bind-next"


class PipelineGitError(ValueError):
    """Raised when a milestone id, archive name, or branch cannot be derived."""


def milestone_id(number: int) -> str:
    if number < 1:
        raise PipelineGitError(f"milestone number must be >= 1, got {number}")
    return f"M{number:03d}"


def milestone_number(token: str) -> int:
    bound = BOUND_BRANCH_RE.fullmatch(token)
    if bound:
        number = int(bound.group(1))
        if number < 1:
            raise PipelineGitError(f"milestone number must be >= 1, got {number}")
        return number
    milestone = MILESTONE_ID_RE.fullmatch(token)
    if milestone:
        number = int(milestone.group(1))
        if number < 1:
            raise PipelineGitError(f"milestone number must be >= 1, got {number}")
        return number
    archive = ARCHIVE_NAME_RE.fullmatch(token)
    if archive:
        number = int(archive.group(1))
        if number < 1:
            raise PipelineGitError(f"milestone number must be >= 1, got {number}")
        return number
    raise PipelineGitError(f"not a milestone id, bound branch, or archive name: {token}")


def bound_branch_name(number: int) -> str:
    return f"gsd-path/{milestone_id(number)}"


def is_bound_branch(name: str) -> bool:
    match = BOUND_BRANCH_RE.fullmatch(name)
    return match is not None and int(match.group(1)) >= 1


def archive_slug(archive_name: str) -> str:
    match = ARCHIVE_NAME_RE.fullmatch(archive_name)
    if not match:
        raise PipelineGitError(f"invalid archive name: {archive_name}")
    milestone_number(archive_name)
    return match.group(2)


def ship_subject(archive_name: str) -> str:
    number = milestone_number(archive_name)
    return f"ship: {milestone_id(number)} — {archive_slug(archive_name)}"


def integrate_subject(archive_name: str, default_branch: str) -> str:
    # The bare name, under the rule that records it; `origin/trunk` is a legal bare name.
    if not _common.valid_default_branch(default_branch):
        raise PipelineGitError(f"default branch is invalid: {default_branch}")
    number = milestone_number(archive_name)
    return (
        f"integrate: {milestone_id(number)} — "
        f"merge {bound_branch_name(number)} into {default_branch}"
    )


def legacy_ship_subject(archive_name: str) -> str:
    return f"{LEGACY_SHIP_PREFIX}{archive_name}"


def legacy_integrate_subject(archive_name: str) -> str:
    return f"{LEGACY_INTEGRATE_PREFIX}{archive_name}"


def is_ship_subject(subject: str, archive_name: str) -> bool:
    return subject in {ship_subject(archive_name), legacy_ship_subject(archive_name)}


def is_integrate_subject(subject: str, archive_name: str, default_branch: str) -> bool:
    return subject in {
        integrate_subject(archive_name, default_branch),
        legacy_integrate_subject(archive_name),
    }


MEMBER_SHIP_ROW = re.compile(
    r"(?m)^Member-Reviewed-HEAD: (?P<name>[^@\s]+)@(?P<reviewed_head>[0-9a-f]{40})\n"
    r"Member: (?P=name) (?P<merge>[0-9a-f]{40}) (?P<tag>\S+)$"
)


def ship_member_rows(body: str) -> list:
    """Closed-member rows named by a ship body; callers compare the rebuilt body exactly."""
    return [match.groupdict() for match in MEMBER_SHIP_ROW.finditer(body)]


def ship_commit_body(archive_path: str, reviewed_head: str, members: Sequence[dict] = ()) -> str:
    """The ship body; a multi-repo milestone adds each closed member in lock order."""
    return f"Archive: {archive_path}\nReviewed-HEAD: {reviewed_head}\n" + "".join(
        f"Member-Reviewed-HEAD: {row['name']}@{row['reviewed_head']}\n"
        f"Member: {row['name']} {row['merge']} {row['tag']}\n"
        for row in members
    )


_TRAILER_LINE = re.compile(r"^[A-Za-z-]+:\s")


def ship_body_matches(body: str, expected_body: str) -> bool:
    """True when body equals the contract or adds only optional git trailers after it."""
    normalized = body.rstrip("\n")
    expected = expected_body.rstrip("\n")
    if normalized == expected:
        return True
    prefix = expected + "\n"
    if not normalized.startswith(prefix):
        return False
    remainder = normalized[len(prefix):]
    if not remainder:
        return True
    for line in remainder.splitlines():
        if not line.strip():
            return False
        if not _TRAILER_LINE.match(line):
            return False
    return True


def integrate_commit_body(
    archive_path: str,
    ship_commit: str,
    default_branch: str,
    bound_branch: str,
) -> str:
    return (
        f"Archive: {archive_path}\n"
        f"Ship: {ship_commit}\n"
        f"Default: {default_branch}\n"
        f"Branch: {bound_branch}\n"
    )


def task_commit_subject(task_id: str, title: str) -> str:
    cleaned = title.strip()
    if not cleaned:
        raise PipelineGitError("title is empty")
    return f"{task_id}: {cleaned}"


def attest_commit_subject(task_id: str, title: str) -> str:
    cleaned = title.strip()
    if not cleaned:
        raise PipelineGitError("title is empty")
    return f"attest: {task_id} — {cleaned}"


def attest_commit_body(
    task_file: str,
    base: str,
    head: str,
    paths: Sequence[str],
    verify_command: str,
    ruling: str,
    *,
    legacy: bool = False,
) -> str:
    lines = [f"Task: {task_file}", f"Base: {base}", f"Head: {head}", "Files:"]
    lines.extend(f"- {path}" for path in sorted(paths))
    if legacy:
        lines.append(f"Verify: {' '.join(verify_command.split())}")
    else:
        lines.append("Attestation: gsd-path/attestation/v2")
        lines.append(f"Verify-JSON: {json.dumps(verify_command)}")
    lines.append(f"Ruling: {' '.join(ruling.split())}")
    return "\n".join(lines) + "\n"


def task_commit_body(task_file: str, paths: Sequence[str], base: str) -> str:
    ordered = sorted(paths)
    lines = [f"Task: {task_file}", f"Base: {base}", "Files:"]
    if ordered:
        lines.extend(f"- {path}" for path in ordered)
    else:
        lines.append("- (none)")
    return "\n".join(lines) + "\n"


def default_branch_name(remote_default: str) -> str:
    if remote_default.startswith("origin/"):
        return remote_default.removeprefix("origin/")
    return remote_default


def _run_git(
    repo: Path,
    *args: str,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        encoding="utf-8", errors="replace",
    )
    if check and result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip()
        raise PipelineGitError(f"git {' '.join(args)} failed: {detail}")
    return result


def _ref_exists(repo: Path, ref: str) -> bool:
    result = _run_git(
        repo,
        "show-ref",
        "--verify",
        "--quiet",
        ref,
        check=False,
    )
    if result.returncode not in {0, 1}:
        raise PipelineGitError(f"could not inspect bound branch: {ref}")
    return result.returncode == 0


def _origin_remote_exists(repo: Path) -> bool:
    result = _run_git(repo, "remote", "get-url", "origin", check=False)
    return result.returncode == 0


def _require_worktree_root(repo: Path) -> Path:
    if repo.is_symlink() or not repo.is_dir():
        raise PipelineGitError(f"repo must be a real worktree directory: {repo}")
    resolved = repo.resolve()
    top = _run_git(resolved, "rev-parse", "--show-toplevel").stdout.strip()
    if Path(top).resolve() != resolved:
        raise PipelineGitError(f"repo must be the worktree root: {resolved}")
    return resolved


def _symbolic_branch(repo: Path) -> str:
    result = _run_git(
        repo,
        "symbolic-ref",
        "--quiet",
        "--short",
        "HEAD",
        check=False,
    )
    if result.returncode != 0:
        raise PipelineGitError("primary worktree must be on a named branch")
    return result.stdout.strip()


def worktree_list_porcelain(repo: Path) -> tuple[str, bool]:
    """Return worktree list output and whether it is NUL-separated."""
    result = _run_git(repo, "worktree", "list", "--porcelain", "-z", check=False)
    if result.returncode == 0:
        return result.stdout, True
    result = _run_git(repo, "worktree", "list", "--porcelain", check=False)
    if result.returncode != 0:
        message = (result.stderr or result.stdout).strip() or "could not list worktrees"
        raise PipelineGitError(message)
    return result.stdout, False


def branch_worktrees_from_porcelain(output: str, *, nul_separated: bool) -> dict[str, Path]:
    worktrees: dict[str, Path] = {}
    if nul_separated:
        current_path: Optional[Path] = None
        for field in output.split("\0"):
            if not field:
                continue
            if field.startswith("worktree "):
                current_path = Path(field.removeprefix("worktree ")).resolve()
            elif field.startswith("branch ") and current_path is not None:
                ref = field.removeprefix("branch ")
                prefix = "refs/heads/"
                if ref.startswith(prefix):
                    worktrees[ref.removeprefix(prefix)] = current_path
        return worktrees
    for block in output.strip().split("\n\n"):
        fields = block.splitlines()
        if not fields or not fields[0].startswith("worktree "):
            continue
        current_path = Path(fields[0].removeprefix("worktree ")).resolve()
        for line in fields[1:]:
            if line.startswith("branch refs/heads/"):
                worktrees[line.removeprefix("branch refs/heads/")] = current_path
    return worktrees


def _branch_worktrees(repo: Path) -> dict[str, Path]:
    """Return every checked-out local branch from Git's worktree registry."""
    output, nul_separated = worktree_list_porcelain(repo)
    return branch_worktrees_from_porcelain(output, nul_separated=nul_separated)


def _remote_ref_sha(repo: Path, ref: str) -> Optional[str]:
    if not _origin_remote_exists(repo):
        raise PipelineGitError("origin remote is not configured")
    result = _run_git(
        repo,
        "ls-remote",
        "--exit-code",
        "--heads",
        "origin",
        ref,
        check=False,
    )
    if result.returncode == 0:
        rows = [line.split("\t", 1) for line in result.stdout.splitlines() if line]
        if len(rows) != 1 or len(rows[0]) != 2 or rows[0][1] != ref:
            raise PipelineGitError(f"origin returned ambiguous ref data for {ref}")
        return rows[0][0]
    if result.returncode == 2:
        return None
    raise PipelineGitError(f"could not inspect {ref} on origin: git ls-remote failed")


def _remote_branch_exists(repo: Path, branch: str) -> bool:
    return _remote_ref_sha(repo, f"refs/heads/{branch}") is not None


def _milestone_tag_fields(repo: Path, ref: str) -> dict[str, str]:
    tag_type = _run_git(repo, "cat-file", "-t", ref, check=False)
    if tag_type.returncode != 0 or tag_type.stdout.strip() != "tag":
        return {}
    contents = _run_git(repo, "for-each-ref", "--format=%(contents)", ref).stdout
    fields: dict[str, str] = {}
    for line in contents.splitlines():
        match = re.fullmatch(r"(Mode|Pull-Request|Ship|Landing|Auto-Merge): (.+)", line)
        if match:
            if match.group(1) in fields:
                raise PipelineGitError("milestone tag repeats metadata")
            fields[match.group(1)] = match.group(2)
    return fields


def _validated_shipped_state(repo: Path) -> dict[str, object]:
    validator = Path(__file__).with_name("pipeline_state.py")
    result = subprocess.run(
        [
            sys.executable,
            str(validator),
            "validate",
            "--repo",
            str(repo),
        ],
        capture_output=True,
        encoding="utf-8", errors="replace",
    )
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip()
        raise PipelineGitError(f"could not validate shipped STATE.md: {detail}")
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise PipelineGitError("pipeline state validator returned invalid JSON") from error
    state = payload.get("state") if isinstance(payload, dict) else None
    if not isinstance(state, dict):
        raise PipelineGitError("pipeline state validator omitted state")
    return state


# Metadata a published milestone tag must carry, per integration mode, before
# bind-next accepts a previous bound branch that the forge deleted on merge.
TAG_PROOF_FIELDS = {
    "pull-request": {"Mode", "Pull-Request", "Ship", "Landing"},
    "external-landing": {"Mode", "Ship", "Landing"},
}


def _require_tag_integration_proof(
    repo: Path,
    ship: str,
    base: str,
    previous_branch: str,
) -> str:
    state = _validated_shipped_state(repo)
    if state.get("phase") != "shipped" or state.get("status") != "done":
        raise PipelineGitError("bind-next requires shipped/done state")
    if state.get("branch") != previous_branch:
        raise PipelineGitError("shipped state does not name the previous branch")
    mode = state.get("integration")
    if mode not in TAG_PROOF_FIELDS:
        raise PipelineGitError(
            "shipped integration mode is not pull-request or external-landing"
        )
    archive = state.get("archive")
    if not isinstance(archive, str):
        raise PipelineGitError("shipped state does not name an archive")
    archive_pattern = r"\.project/archive/(\d{3,}-[a-z0-9][a-z0-9-]*)/?"
    match = re.fullmatch(archive_pattern, archive)
    if match is None or milestone_number(match.group(1)) != milestone_number(
        previous_branch
    ):
        raise PipelineGitError("shipped archive does not match the previous branch")
    ref = f"refs/tags/milestone/{match.group(1)}"
    fields = _milestone_tag_fields(repo, ref)
    adopted = mode == "pull-request" and fields.get("Mode") == _common.ADOPTED_LANDING_MODE
    expected = {"Mode", "Ship", "Landing"} if adopted else TAG_PROOF_FIELDS[mode]
    accepted = mode == "pull-request" and not adopted and "Auto-Merge" in fields
    if accepted and fields["Auto-Merge"] != "accepted":
        raise PipelineGitError("pull-request integration proof has invalid auto-merge metadata")
    if set(fields) - ({"Auto-Merge"} if accepted else set()) != expected:
        raise PipelineGitError(f"{mode} integration proof is incomplete")
    if (not adopted and fields["Mode"] != mode) or fields["Ship"] != ship:
        raise PipelineGitError(f"{mode} integration proof does not match shipped state")
    if mode == "pull-request" and not adopted and re.fullmatch(
        r"https://github\.com/[^/]+/[^/]+/pull/[1-9][0-9]*",
        fields["Pull-Request"],
    ) is None:
        raise PipelineGitError("pull-request integration proof has an invalid PR URL")
    landing = fields["Landing"]
    if re.fullmatch(r"[0-9a-f]{40}", landing) is None:
        raise PipelineGitError(f"{mode} integration proof has an invalid landing")
    local_object = _run_git(repo, "rev-parse", ref).stdout.strip()
    local_target = _run_git(repo, "rev-parse", f"{ref}^{{commit}}").stdout.strip()
    if local_target != landing:
        raise PipelineGitError(f"{mode} integration tag does not point at landing")
    remote = _run_git(
        repo,
        "ls-remote",
        "--exit-code",
        "--tags",
        "origin",
        ref,
        f"{ref}^{{}}",
        check=False,
    )
    if remote.returncode != 0:
        raise PipelineGitError(f"{mode} integration tag is not published")
    rows = dict(
        line.split("\t", 1)[::-1]
        for line in remote.stdout.splitlines()
        if "\t" in line
    )
    if rows != {ref: local_object, f"{ref}^{{}}": landing}:
        raise PipelineGitError(f"published {mode} integration tag differs")
    parents = _run_git(
        repo,
        "rev-list",
        "--parents",
        "-n",
        "1",
        landing,
    ).stdout.split()
    rebased = (
        mode == "pull-request"
        and not adopted
        and not accepted
        and len(parents) == 2
        and _common.rebase_landing_problem(repo, ship, landing) is None
    )
    exact = len(parents) == 3 and parents[2] == ship
    if accepted and not exact:
        raise PipelineGitError("pull-request integration proof has invalid merge topology")
    if not rebased and (adopted or accepted or not exact):
        if not adopted and not accepted and (
            mode != "pull-request" or _common.merge_landing_problem(repo, ship, landing) is not None
        ):
            raise PipelineGitError(f"{mode} integration proof has invalid merge topology")
        problem = _common.landed_changes_problem(repo, ship, landing, base)
        if problem is not None:
            raise PipelineGitError(f"the milestone's landing is not proven: {problem}")
    first_parent = _run_git(repo, "rev-list", "--first-parent", base).stdout.splitlines()
    if landing not in first_parent:
        raise PipelineGitError(
            f"{mode} integration landing is not on the default branch first-parent history"
        )
    return landing


def _git_path(repo: Path, name: str) -> Path:
    value = _run_git(repo, "rev-parse", "--git-path", name).stdout.strip()
    path = Path(value)
    if not path.is_absolute():
        path = repo / path
    return path.resolve()


def bind_next_journal_path(repo: Path, branch: str) -> Path:
    """Return the durable ownership journal path for one target branch."""
    if not is_bound_branch(branch):
        raise PipelineGitError(f"invalid bound branch: {branch}")
    return _git_path(repo, BIND_NEXT_JOURNAL_DIR) / f"M{milestone_number(branch):03d}.json"


def _read_bind_next_journal(path: Path) -> dict[str, object]:
    if path.is_symlink() or not path.is_file():
        raise PipelineGitError(f"bind-next journal must be a real file: {path}")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise PipelineGitError(f"bind-next journal is unreadable: {path}: {error}") from error
    if not isinstance(value, dict):
        raise PipelineGitError(f"bind-next journal must contain an object: {path}")
    return value


def _write_bind_next_journal(path: Path, value: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.parent / f".{path.name}.tmp"
    if temporary.exists() or temporary.is_symlink():
        raise PipelineGitError(f"bind-next journal temporary path exists: {temporary}")
    descriptor: Optional[int] = None
    try:
        descriptor = os.open(
            temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _common.O_BINARY, 0o600
        )
        with os.fdopen(descriptor, "wb") as handle:
            descriptor = None
            handle.write((json.dumps(value, indent=2, sort_keys=True) + "\n").encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
        _common.replace(temporary, path)
        _common.fsync_directory(path.parent)
    finally:
        if descriptor is not None:
            os.close(descriptor)
        if temporary.exists() or temporary.is_symlink():
            temporary.unlink()


def _require_state_remote_default(repo: Path, remote_default: str) -> str:
    """Return the default branch STATE.md records; `remote_default` must name it.

    No STATE.md yet (bind-initial before initialize) or no field means main.
    An unreadable STATE.md also means main, as before the field existed: the
    callers that need a valid state check it themselves.
    """
    if __package__:
        from . import pipeline_state
    else:
        try:
            import pipeline_state
        except ImportError:  # pragma: no cover - package import used by tests
            from scripts import pipeline_state

    default_name, unreadable = "main", ""
    if (repo / ".project" / "STATE.md").exists():
        try:
            default_name = pipeline_state.load_state(repo)[0].default_branch
        except (OSError, pipeline_state.PipelineStateError) as error:
            unreadable = f" (STATE.md is unreadable: {error})"
    if remote_default != f"origin/{default_name}":
        raise PipelineGitError(
            f"remote default must be origin/{default_name}, got {remote_default}{unreadable}"
        )
    return default_name


def _initial_binding_snapshot(repo: Path) -> Optional[tuple]:
    """Admit only clean work or the validated, untracked initializer state."""
    dirty = _run_git(repo, "status", "--porcelain=v1", "-z", "--untracked-files=all").stdout
    if not dirty:
        return None
    if dirty != "?? .project/STATE.md\0":
        raise PipelineGitError("primary worktree is not clean")
    if __package__:
        from . import pipeline_state
    else:
        try:
            import pipeline_state
        except ImportError:  # pragma: no cover - package import used by tests
            from scripts import pipeline_state

    project = repo / ".project"
    path = project / "STATE.md"
    try:
        directory = project.lstat()
        state_file = path.lstat()
        if (not stat.S_ISDIR(directory.st_mode)
                or not stat.S_ISREG(state_file.st_mode)
                or state_file.st_nlink != 1
                or set(project.iterdir()) != {path}):
            raise PipelineGitError("initial state must be the sole regular, unlinked .project file")
        state = pipeline_state.validate_state(repo)["state"]
        if (state["phase"] not in {"inspect", "define"}
                or state["status"] != "active"
                or any(state[key] is not None for key in ("branch", "milestone", "archive"))):
            raise PipelineGitError("untracked state is not an unbound initial state")
        return (directory.st_dev, directory.st_ino, state_file.st_dev,
                state_file.st_ino, path.read_bytes())
    except (OSError, pipeline_state.PipelineStateError) as error:
        raise PipelineGitError(f"invalid initial state: {error}") from error


def bind_initial_milestone_branch(
    repo: Path,
    branch: str,
    remote_default: str,
    base: str,
) -> dict[str, str]:
    """Bind the first milestone at an exact fetched remote-default SHA."""
    resolved = _require_worktree_root(repo)
    if not is_bound_branch(branch):
        raise PipelineGitError(f"invalid bound branch: {branch}")
    default_name = _require_state_remote_default(resolved, remote_default)

    default_sha = _run_git(
        resolved,
        "rev-parse",
        "--verify",
        f"{remote_default}^{{commit}}",
    ).stdout.strip()
    base_sha = _run_git(
        resolved,
        "rev-parse",
        "--verify",
        f"{base}^{{commit}}",
    ).stdout.strip()
    if base != base_sha:
        raise PipelineGitError(f"base must be the full commit SHA: {base}")
    if base_sha != default_sha:
        raise PipelineGitError(
            f"validated base is stale: {base_sha} != {remote_default} {default_sha}"
        )
    remote_sha = _remote_ref_sha(resolved, f"refs/heads/{default_name}")
    if remote_sha != default_sha:
        raise PipelineGitError(
            f"fetched {remote_default} is stale relative to origin"
        )
    initial_state = _initial_binding_snapshot(resolved)

    current = _symbolic_branch(resolved)
    head = _run_git(resolved, "rev-parse", "HEAD").stdout.strip()
    if head != base_sha:
        raise PipelineGitError(
            f"primary worktree is not at {remote_default}: {head} != {default_sha}"
        )
    worktrees = _branch_worktrees(resolved)
    if current not in worktrees or worktrees[current] != resolved:
        raise PipelineGitError("repo is not the registered path for its current worktree")
    owner = worktrees.get(branch)
    if owner is not None and owner != resolved:
        raise PipelineGitError(f"bound branch is checked out by another worktree: {owner}")
    if _remote_branch_exists(resolved, branch):
        raise PipelineGitError(f"bound branch already exists: refs/heads/{branch} on origin")

    if current == branch:
        status = "already-bound"
    else:
        if is_bound_branch(current):
            raise PipelineGitError(
                f"current branch is already bound to another milestone: {current}"
            )
        local_ref = f"refs/heads/{branch}"
        if _ref_exists(resolved, local_ref):
            raise PipelineGitError(f"bound branch already exists: {local_ref}")
        if _initial_binding_snapshot(resolved) != initial_state:
            raise PipelineGitError("initial state changed before branch binding")
        _run_git(resolved, "switch", "--no-track", "-c", branch, base_sha)
        status = "bound"

    if _initial_binding_snapshot(resolved) != initial_state:
        raise PipelineGitError("initial state changed during branch binding")

    return {
        "schema": "gsd-path/bind-initial/v1",
        "status": status,
        "base": default_sha,
        "branch": branch,
        "previous_branch": current,
    }


def retire_previous_branch(
    repo: Path,
    previous_branch: str,
    expected_sha: str,
    *,
    allow_remote_absent: bool = False,
    rebased: bool = False,
    published_sha: Optional[str] = None,
) -> None:
    """Delete an integrated previous bound branch, locally and on origin.

    Retirement is hygiene, never reachability: callers prove the branch tip is
    an ancestor of the validated remote default first, and the milestone tag
    preserves the integration merge. The live remote branch is deleted first
    with an expected-SHA lease; local cleanup follows only after that proof.
    `published_sha` is the origin tip the caller proved, when it is not the ship.
    """
    local_ref = f"refs/heads/{previous_branch}"
    if _ref_exists(repo, local_ref):
        local_sha = _run_git(repo, "rev-parse", f"{local_ref}^{{commit}}").stdout.strip()
        if local_sha != expected_sha:
            raise PipelineGitError(
                f"previous branch moved after ship: {local_sha} != {expected_sha}"
            )

    remote_ref = f"refs/heads/{previous_branch}"
    remote_sha = _remote_ref_sha(repo, remote_ref)
    if remote_sha is None:
        if not allow_remote_absent:
            raise PipelineGitError(f"origin/{previous_branch} is missing before retirement")
    else:
        published_sha = published_sha or expected_sha
        if remote_sha != published_sha:
            raise PipelineGitError(
                f"origin/{previous_branch} moved after ship: {remote_sha} != {published_sha}"
            )
        push = _run_git(
            repo,
            "push",
            f"--force-with-lease={remote_ref}:{published_sha}",
            "origin",
            "--delete",
            previous_branch,
            check=False,
        )
        if push.returncode != 0:
            detail = (push.stderr or push.stdout).strip()
            raise PipelineGitError(
                f"could not delete origin/{previous_branch} with expected-SHA lease: {detail}"
            )
        if _remote_ref_sha(repo, remote_ref) is not None:
            raise PipelineGitError(f"origin/{previous_branch} still exists after retirement")

    tracking_ref = f"refs/remotes/origin/{previous_branch}"
    if _ref_exists(repo, tracking_ref):
        _run_git(repo, "update-ref", "-d", tracking_ref)
    if _ref_exists(repo, local_ref):
        # A rebased ship is not an ancestor of HEAD, so -d would refuse it.
        _run_git(repo, "branch", "-D" if rebased else "-d", previous_branch)


def _retire_members(repo: Path, ship_sha: str) -> None:
    """Retire each member the ship commit names; each step is idempotent for a resumed bind-next."""
    message = _run_git(repo, "show", "-s", "--format=%B", ship_sha).stdout
    rows = ship_member_rows(message)
    if not rows:
        return
    if __package__:
        from . import integration
    else:
        import integration
    archive = re.search(r"(?m)^Archive: (\S+)$", message)
    try:
        for row in rows:
            integration.retire_member(repo, row["name"], archive.group(1), row["reviewed_head"],
                                      row["merge"], row["tag"])
    except integration.ArchiveError as error:
        raise PipelineGitError(f"member retirement failed: {error}") from error


def bind_next_milestone_branch(
    repo: Path,
    branch: str,
    previous_branch: str,
    ship: str,
    remote_default: str,
    base: str,
    landing: str,
    allow_remote_absent: bool = False,
) -> dict[str, str]:
    """Move a clean primary worktree onto a new bound branch after integration."""
    repo = _require_worktree_root(repo)
    if __package__:
        from . import program
    else:
        import program
    try:
        program.gate(repo, "binding another milestone")
    except program.Error as error:
        raise PipelineGitError(str(error)) from error
    if not is_bound_branch(branch):
        raise PipelineGitError(f"invalid bound branch: {branch}")
    if not is_bound_branch(previous_branch):
        raise PipelineGitError(f"invalid previous bound branch: {previous_branch}")
    if milestone_number(branch) <= milestone_number(previous_branch):
        raise PipelineGitError(f"next branch {branch} must follow {previous_branch}")
    default_name = _require_state_remote_default(repo, remote_default)

    default_sha = _run_git(
        repo,
        "rev-parse",
        "--verify",
        f"{remote_default}^{{commit}}",
    ).stdout.strip()
    base_sha = _run_git(
        repo,
        "rev-parse",
        "--verify",
        f"{base}^{{commit}}",
    ).stdout.strip()
    if base != base_sha:
        raise PipelineGitError(f"base must be the full commit SHA: {base}")
    if base_sha != default_sha:
        raise PipelineGitError(
            f"validated base is stale: {base_sha} != {remote_default} {default_sha}"
        )
    live_default_sha = _remote_ref_sha(repo, f"refs/heads/{default_name}")
    if live_default_sha != default_sha:
        raise PipelineGitError(f"fetched {remote_default} is stale relative to origin")
    ship_sha = _run_git(
        repo,
        "rev-parse",
        "--verify",
        f"{ship}^{{commit}}",
    ).stdout.strip()
    if ship != ship_sha:
        raise PipelineGitError(f"ship must be the full commit SHA: {ship}")
    landing_sha = _run_git(
        repo,
        "rev-parse",
        "--verify",
        f"{landing}^{{commit}}",
    ).stdout.strip()
    if landing != landing_sha:
        raise PipelineGitError(f"landing must be the full commit SHA: {landing}")
    previous_ref = f"refs/heads/{previous_branch}"
    if _ref_exists(repo, previous_ref):
        previous_sha = _run_git(
            repo,
            "rev-parse",
            "--verify",
            f"{previous_ref}^{{commit}}",
        ).stdout.strip()
        if previous_sha != ship_sha:
            raise PipelineGitError(
                f"previous branch moved after ship: {previous_sha} != {ship_sha}"
            )
    integrated = _run_git(
        repo,
        "merge-base",
        "--is-ancestor",
        ship_sha,
        landing_sha,
        check=False,
    )
    # A forge rebase merge lands copies of the ship commits (#418); the
    # pull-request milestone tag must then prove the landing. An adopted tag
    # is read first: a replayed landing must not be taken for a rebase merge,
    # which would retire the only ref that keeps the ship commit.
    adopted_landing = _common.adopted_landing(repo, ship_sha)
    adopted = adopted_landing is not None
    if adopted and adopted_landing != landing_sha:
        raise PipelineGitError(
            f"the milestone tag records the adopted landing {adopted_landing}, not {landing_sha}")
    # An accepted auto-merge must prove its exact tag and landing even when
    # the bound branch still exists and the ship commit is an ancestor.
    tag = _common._milestone_tag(repo, ship_sha)
    accepted_auto = tag and any(line.startswith("Auto-Merge:") for line in _common._tag_lines(repo, f"refs/tags/{tag}"))
    rebased = (
        integrated.returncode == 1
        and not accepted_auto
        and not adopted
        and _common.rebase_landing_problem(repo, ship_sha, landing_sha) is None
    )
    if integrated.returncode == 1 and not rebased and not adopted:
        raise PipelineGitError("milestone landing does not contain the ship commit")
    if integrated.returncode not in (0, 1):
        detail = integrated.stderr.strip() or integrated.stdout.strip()
        raise PipelineGitError(f"could not verify milestone landing: {detail}")
    landing_integrated = _run_git(
        repo,
        "merge-base",
        "--is-ancestor",
        landing_sha,
        base_sha,
        check=False,
    )
    if landing_integrated.returncode == 1:
        raise PipelineGitError("milestone landing is not integrated into the validated base")
    if landing_integrated.returncode != 0:
        detail = landing_integrated.stderr.strip() or landing_integrated.stdout.strip()
        raise PipelineGitError(f"could not verify integrated branch: {detail}")
    proven = allow_remote_absent or rebased or accepted_auto or _common.landing_needs_proof(repo, ship_sha, landing_sha)
    if proven:
        proven_landing = _require_tag_integration_proof(
            repo,
            ship_sha,
            base_sha,
            previous_branch,
        )
        if proven_landing != landing_sha:
            raise PipelineGitError(
                "validated landing does not match the milestone tag integration proof"
            )

    symbolic_branch = _run_git(
        repo,
        "symbolic-ref",
        "--quiet",
        "--short",
        "HEAD",
        check=False,
    )
    if symbolic_branch.returncode != 0:
        raise PipelineGitError("primary worktree must be on a named branch")
    current = symbolic_branch.stdout.strip()
    status = "already-bound" if current == branch else "bound"
    if _run_git(repo, "status", "--porcelain", "--untracked-files=all").stdout:
        raise PipelineGitError("primary worktree is not clean")
    if _remote_branch_exists(repo, branch):
        raise PipelineGitError(f"bound branch already exists: refs/heads/{branch} on origin")

    request: dict[str, object] = {
        "schema": BIND_NEXT_JOURNAL_SCHEMA,
        "repo": str(repo),
        "branch": branch,
        "previous_branch": previous_branch,
        "ship": ship_sha,
        "remote_default": remote_default,
        "base": base_sha,
        "landing": landing_sha,
    }
    if allow_remote_absent:
        request["allow_remote_absent"] = True
    journal_path = bind_next_journal_path(repo, branch)
    new_journal = False
    if journal_path.exists() or journal_path.is_symlink():
        journal = _read_bind_next_journal(journal_path)
        legacy = journal.get("schema") == LEGACY_BIND_NEXT_JOURNAL_SCHEMA
        expected_fields = set(request) | {"stage"}
        if legacy:
            legacy_fields = expected_fields - {"landing"}
            if set(journal) != legacy_fields and set(journal) != expected_fields:
                raise PipelineGitError("bind-next journal has unsupported fields")
        elif set(journal) != expected_fields:
            raise PipelineGitError("bind-next journal has unsupported fields")
        mismatches = {
            key: {"expected": value, "actual": journal.get(key)}
            for key, value in request.items()
            if key != "schema"
            and (key != "landing" or "landing" in journal)
            and journal.get(key) != value
        }
        if not legacy and journal.get("schema") != BIND_NEXT_JOURNAL_SCHEMA:
            mismatches["schema"] = {
                "expected": BIND_NEXT_JOURNAL_SCHEMA,
                "actual": journal.get("schema"),
            }
        if mismatches:
            raise PipelineGitError(
                f"bind-next journal does not match request: {json.dumps(mismatches, sort_keys=True)}"
            )
        if journal.get("stage") not in {"prepared", "switched", "retired"}:
            raise PipelineGitError("bind-next journal has invalid stage")
        if legacy:
            journal["schema"] = BIND_NEXT_JOURNAL_SCHEMA
            journal["landing"] = landing_sha
            _write_bind_next_journal(journal_path, journal)
    else:
        if current == branch:
            raise PipelineGitError(
                f"current target branch {branch} has no matching bind-next journal"
            )
        if current != previous_branch:
            raise PipelineGitError(
                f"current branch {current} does not match previous branch {previous_branch}"
            )
        local_branch_ref = f"refs/heads/{branch}"
        if _ref_exists(repo, local_branch_ref):
            raise PipelineGitError(f"bound branch already exists: {local_branch_ref}")
        journal = {**request, "stage": "prepared"}
        new_journal = True

    stage = journal["stage"]
    if current not in {previous_branch, branch}:
        raise PipelineGitError(
            f"current branch {current} does not match bind-next journal ownership"
        )
    if current == previous_branch and stage != "prepared":
        raise PipelineGitError(
            f"bind-next journal stage {stage} conflicts with current {previous_branch}"
        )
    if current == branch:
        head = _run_git(repo, "rev-parse", "HEAD").stdout.strip()
        if head != base_sha:
            raise PipelineGitError(
                f"existing {branch} is not at {remote_default}: {head} != {default_sha}"
            )
        if stage == "prepared":
            journal["stage"] = "switched"
            _write_bind_next_journal(journal_path, journal)

    remote_previous = _remote_ref_sha(repo, f"refs/heads/{previous_branch}")
    if remote_previous is None:
        if adopted and integrated.returncode == 1:
            raise PipelineGitError(
                f"origin/{previous_branch} is missing; an adopted landing keeps the ship commit only there"
            )
        if not allow_remote_absent and (
            current != branch or journal["stage"] not in {"switched", "retired"}
        ):
            raise PipelineGitError(
                f"origin/{previous_branch} is missing before retirement"
            )
    elif remote_previous != ship_sha:
        if accepted_auto:
            raise PipelineGitError("accepted auto-merge requires the exact ship commit on the bound branch")
        # "Update branch" on the pull request may have put clean merges of the
        # default branch after the ship commit (#605); nothing else may be there.
        problem = _common.updated_head_problem(repo, ship_sha, remote_previous, base_sha)
        if problem is not None:
            raise PipelineGitError(
                f"origin/{previous_branch} moved after ship: {remote_previous} != {ship_sha}: {problem}"
            )
        if not proven and _require_tag_integration_proof(
                repo, ship_sha, base_sha, previous_branch) != landing_sha:
            raise PipelineGitError(
                "validated landing does not match the milestone tag integration proof"
            )

    if current == previous_branch:
        if new_journal:
            _write_bind_next_journal(journal_path, journal)
        _run_git(repo, "switch", "--no-track", "-c", branch, base_sha)
        journal["stage"] = "switched"
        _write_bind_next_journal(journal_path, journal)

    # When an adopted landing does not contain the ship commit, the bound branch
    # is the only ref that keeps it reachable: it is not retired.
    if not adopted or integrated.returncode == 0:
        retire_previous_branch(
            repo,
            previous_branch,
            ship_sha,
            allow_remote_absent=(
                allow_remote_absent or journal["stage"] in {"switched", "retired"}
            ),
            rebased=rebased,
            published_sha=remote_previous,
        )
    _retire_members(repo, ship_sha)
    journal["stage"] = "retired"
    _write_bind_next_journal(journal_path, journal)
    return {
        "schema": "gsd-path/bind-next/v1",
        "status": status,
        "base": default_sha,
        "landing": landing_sha,
        "branch": branch,
        "previous_branch": previous_branch,
    }


def closeout_main(repo: Path, ship: str, base: str, *, apply: bool = False,
                  runtime_pin_sha: Optional[str] = None) -> dict:
    """Return a verified closed checkout to the published default without retiring evidence."""
    if __package__:
        from . import integration
    else:
        import integration
    repo = _require_worktree_root(repo)
    state = _validated_shipped_state(repo)
    if state.get("phase") != "shipped" or state.get("status") != "done":
        raise PipelineGitError("closeout requires shipped/done state")
    bound, default = state["branch"], state.get("default_branch", "main")
    if not isinstance(bound, str) or not is_bound_branch(bound) or not all(re.fullmatch(r"[0-9a-f]{40}", sha) for sha in (ship, base)):
        raise PipelineGitError("closeout requires an exact bound ship and remote-default SHA")
    if _run_git(repo, "rev-parse", f"refs/heads/{bound}").stdout.strip() != ship:
        raise PipelineGitError("closed milestone branch differs from the approved ship")
    branch = _symbolic_branch(repo)
    if branch not in (bound, default) or _run_git(repo, "rev-parse", "HEAD").stdout.strip() != (ship if branch == bound else base):
        raise PipelineGitError("closeout requires the exact ship or its approved default landing")
    if _run_git(repo, "diff", "--cached", "--quiet", check=False).returncode:
        raise PipelineGitError("closeout refuses staged changes")
    changed = _run_git(repo, "status", "--porcelain", "-z", "--untracked-files=all").stdout
    if any(row[3:] != ".gsd-path/runtime.json" for row in changed.split("\0") if row):
        raise PipelineGitError("closeout refuses changes outside the runtime pin")
    pin = repo / ".gsd-path/runtime.json"
    if pin.parent.is_symlink() or pin.is_symlink() or not pin.is_file():
        raise PipelineGitError("runtime pin must be a real file")
    pin_bytes = pin.read_bytes()
    pin_sha = hashlib.sha256(pin_bytes).hexdigest()
    head_pin = _run_git(repo, "show", "HEAD:.gsd-path/runtime.json").stdout.encode("utf-8")
    target_pin = _run_git(repo, "show", f"{base}:.gsd-path/runtime.json").stdout.encode("utf-8")
    try:
        for content in (pin_bytes, target_pin):
            declaration = json.loads(content)
            if (declaration.get("schema") != "gsd-path/runtime/v1"
                    or not re.fullmatch(r"[0-9a-f]{64}", declaration.get("digest", ""))):
                raise ValueError("invalid runtime declaration")
    except (ValueError, TypeError, AttributeError) as error:
        raise PipelineGitError("closeout requires valid current and target runtime pins") from error
    if apply and (runtime_pin_sha is None or (pin_sha != runtime_pin_sha and pin_bytes not in (head_pin, target_pin))):
        raise PipelineGitError("runtime pin changed since preview")
    if _run_git(repo, "diff", "--quiet", ship, base, "--", ".project", check=False).returncode:
        raise PipelineGitError("default branch changes the closed milestone artifacts")
    owner = _branch_worktrees(repo).get(default)
    if owner is not None and owner != repo:
        raise PipelineGitError("default branch is checked out in another worktree")
    local_main = integration.optional_ref(repo, f"refs/heads/{default}")
    if local_main and _run_git(repo, "merge-base", "--is-ancestor", local_main, base, check=False).returncode:
        raise PipelineGitError("local default branch cannot be fast-forwarded")
    try:
        proof = integration.validate_integrated(repo, state["milestone"], historical=True)
    except (integration.ArchiveError, OSError) as error:
        raise PipelineGitError(str(error)) from error
    if proof["base"] != base or _remote_ref_sha(repo, f"refs/heads/{default}") != base:
        raise PipelineGitError("remote default changed since approval")
    tag_ref = f"refs/tags/{proof['tag']}"
    published = integration.live_remote_ref(repo, tag_ref)
    local_tag = integration.optional_ref(repo, tag_ref)
    if published is None:
        raise PipelineGitError("published milestone tag is missing")
    backup = None
    if local_tag and local_tag != published:
        try:
            integration.require_generated_integration_commit(repo,
                _run_git(repo, "rev-parse", f"{tag_ref}^{{commit}}").stdout.strip(),
                state["archive"], Path(state["archive"]).name, ship, default, bound)
        except integration.ArchiveError as error:
            raise PipelineGitError("local milestone tag is not an abandoned direct integration") from error
        backup = f"refs/gsd-path/closeout/{Path(state['archive']).name}/local-tag/{local_tag}"
    result = {"status": "preview", "ship": ship, "base": base, "branch": default,
              "runtime_pin_sha": pin_sha, "preserved_local_tag": backup, "proof": proof,
              "runtime_pin": {"from": json.loads(pin_bytes)["digest"], "to": json.loads(target_pin)["digest"]}}
    if not apply:
        return result
    if pin.read_bytes() != pin_bytes or integration.live_remote_ref(repo, tag_ref) != published:
        raise PipelineGitError("runtime pin or published tag changed during closeout")
    if backup:
        existing = integration.optional_ref(repo, backup)
        if existing not in (None, local_tag):
            raise PipelineGitError("local tag backup conflicts")
        _run_git(repo, "update-ref", backup, local_tag, existing or "0" * 40)
    if local_tag != published:
        _run_git(repo, "update-ref", tag_ref, published, local_tag or "0" * 40)
    _run_git(repo, "update-ref", f"refs/heads/{default}", base, local_main or "0" * 40)
    if pin_bytes != head_pin:
        _common.atomic_write(pin, head_pin.decode("utf-8"))
    _run_git(repo, "switch", default)
    if _run_git(repo, "status", "--porcelain").stdout:
        raise PipelineGitError("closeout did not produce a clean checkout")
    try:
        result["proof"] = integration.validate_integrated(repo, state["milestone"], refresh=False, historical=True)
    except integration.ArchiveError as error:
        raise PipelineGitError(str(error)) from error
    return dict(result, status="complete")


def retire_maintenance_checkout(repo: Path, checkout: Path, head: str, *, apply: bool = False) -> dict:
    """Delete only a clean redundant clone whose committed history is retained."""
    if __package__:
        from . import integration
    else:
        import integration
    repo, checkout = _require_worktree_root(repo), _require_worktree_root(checkout)
    if repo == checkout or repo.is_relative_to(checkout) or checkout.is_relative_to(repo):
        raise PipelineGitError("maintenance checkout must be a separate clone")
    if not (checkout / ".git").is_dir() or (checkout / ".git").is_symlink():
        raise PipelineGitError("maintenance cleanup requires an independent Git directory")
    for root in (repo, checkout):
        if _run_git(root, "rev-parse", "HEAD").stdout.strip() != head:
            raise PipelineGitError("both checkouts must be at the approved default HEAD")
    if _run_git(repo, "remote", "get-url", "origin").stdout != _run_git(checkout, "remote", "get-url", "origin").stdout:
        raise PipelineGitError("maintenance checkout has a different origin")
    if _run_git(checkout, "status", "--porcelain", "--untracked-files=all").stdout:
        raise PipelineGitError("maintenance checkout contains local changes")
    ignored = _run_git(checkout, "ls-files", "--others", "--ignored", "--exclude-standard", "-z").stdout
    for path in ignored.split("\0"):
        if path and not (path.startswith((".venv/", ".cache/", "dist/"))
                         or "__pycache__" in Path(path).parts):
            raise PipelineGitError(f"maintenance checkout contains unrecognized ignored data: {path}")
    retained = set(_run_git(repo, "rev-list", "--all").stdout.splitlines())
    redundant = set(_run_git(checkout, "rev-list", "--all").stdout.splitlines())
    if not redundant <= retained:
        raise PipelineGitError("maintenance checkout contains history not retained in the original")
    state = _validated_shipped_state(repo)
    try:
        proof = integration.validate_integrated(repo, state["milestone"], refresh=False, historical=True)
    except integration.ArchiveError as error:
        raise PipelineGitError(str(error)) from error
    if proof["base"] != head or _symbolic_branch(repo) != state.get("default_branch", "main"):
        raise PipelineGitError("original checkout must be at the verified remote default")
    result = {"status": "preview", "checkout": str(checkout), "head": head,
              "preserved_commits": len(redundant), "proof": proof}
    if apply:
        _common.rmtree_force(checkout)
        return dict(result, status="complete")
    return result


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    closeout = subparsers.add_parser("closeout-main", help="return a verified closed checkout to its published default")
    closeout.add_argument("--repo", required=True, type=Path)
    closeout.add_argument("--ship", required=True)
    closeout.add_argument("--base", required=True)
    closeout.add_argument("--runtime-pin-sha")
    closeout.add_argument("--apply", action="store_true")
    retire = subparsers.add_parser("retire-maintenance", help="remove a verified redundant maintenance clone")
    retire.add_argument("--repo", required=True, type=Path)
    retire.add_argument("--checkout", required=True, type=Path)
    retire.add_argument("--head", required=True)
    retire.add_argument("--apply", action="store_true")
    bind_next = subparsers.add_parser(
        "bind-next",
        help=(
            "bind the next milestone branch at the integrated remote default "
            "and retire the previous bound branch"
        ),
    )
    bind_next.add_argument("--repo", required=True, type=Path)
    bind_next.add_argument("--branch", required=True)
    bind_next.add_argument("--previous-branch", required=True)
    bind_next.add_argument("--ship", required=True)
    bind_next.add_argument("--remote-default", required=True)
    bind_next.add_argument("--base", required=True)
    bind_next.add_argument("--landing", required=True)
    bind_next.add_argument("--allow-missing-previous", action="store_true")
    bind_initial = subparsers.add_parser(
        "bind-initial",
        help="bind the first milestone branch at the exact fetched remote default",
    )
    bind_initial.add_argument("--repo", required=True, type=Path)
    bind_initial.add_argument("--branch", required=True)
    bind_initial.add_argument("--remote-default", required=True)
    bind_initial.add_argument("--base", required=True)
    return parser.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)
    try:
        if args.command == "retire-maintenance":
            result = retire_maintenance_checkout(args.repo, args.checkout, args.head, apply=args.apply)
        elif args.command == "closeout-main":
            result = closeout_main(args.repo, args.ship, args.base,
                                   apply=args.apply, runtime_pin_sha=args.runtime_pin_sha)
        elif args.command == "bind-next":
            result = bind_next_milestone_branch(
                args.repo,
                args.branch,
                args.previous_branch,
                args.ship,
                args.remote_default,
                args.base,
                args.landing,
                args.allow_missing_previous,
            )
        elif args.command == "bind-initial":
            result = bind_initial_milestone_branch(
                args.repo,
                args.branch,
                args.remote_default,
                args.base,
            )
        else:  # pragma: no cover - argparse rejects unknown commands
            raise PipelineGitError(f"unknown command: {args.command}")
    except PipelineGitError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
