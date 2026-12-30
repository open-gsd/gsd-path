#!/usr/bin/env python3
# gsd-path project runtime
"""Validate, route, and change GSD Path state without model-side parsing.

The helper owns the fixed-format STATE.md interface. It checkpoints plan and
roadmap approvals, opens and promotes a lookahead track, and classifies plan
drift before the promoted milestone can enter build.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile

# Runtime helpers must not modify their immutable installation.
sys.dont_write_bytecode = True
from dataclasses import asdict, dataclass
from datetime import date
from pathlib import Path, PurePosixPath
from typing import Iterator, Mapping, Optional, Sequence

if __package__:
    from .isolation import (
        IsolationError,
        _is_link_like,
        authorized_task_worktree,
        checkpoint as isolation_checkpoint,
        collect_artifact_recoveries,
    )
    from . import _common
    from . import roadmap
else:
    try:
        from isolation import (
            IsolationError,
            _is_link_like,
            authorized_task_worktree,
            checkpoint as isolation_checkpoint,
            collect_artifact_recoveries,
        )
        import _common
        import roadmap
    except ModuleNotFoundError as error:  # pragma: no cover - package imports used by tests
        if error.name not in {"isolation", "_common", "roadmap"}:
            raise
        from scripts.isolation import (
            IsolationError,
            _is_link_like,
            authorized_task_worktree,
            checkpoint as isolation_checkpoint,
            collect_artifact_recoveries,
        )
        from scripts import _common, roadmap

try:  # pragma: no cover - exercised only on Windows
    import fcntl
except ImportError:  # pragma: no cover - exercised only on Windows
    fcntl = None  # type: ignore[assignment]


PIPELINE_MARKER = _common.PIPELINE_MARKER
PHASES = (
    "inspect",
    "define",
    "research",
    "decide",
    "roadmap",
    "plan",
    "build",
    "ship",
    "shipped",
)
STATUSES = ("active", "done", "blocked")
PRE_APPROVAL_KINDS = ("intent", "plan")
PRE_APPROVAL_MARKER = "pre-approval: "
STATE_FIELDS = (
    "pipeline",
    "project",
    "milestone",
    "phase",
    "status",
    "branch",
    "archive",
    "integration_default",
    "integration",
    "integration_source",
)
LEGACY_STATE_FIELDS = STATE_FIELDS[:7]
INTEGRATION_MODES = ("direct", "pull-request", "external-landing")
INTEGRATION_SOURCES = ("default", "milestone")
NULL = "null"
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
BOUND_BRANCH_RE = _common.BOUND_BRANCH_RE
ARCHIVE_RE = re.compile(r"^\.project/archive/(\d{3,})-([a-z0-9][a-z0-9-]*)/?$")
FRONTMATTER_RE = re.compile(r"^([a-z_]+):\s*([^#]*?)(?:\s+#.*)?$")
TASK_ID_RE = re.compile(r"^T\d{3,}$")
TASK_FILE_RE = re.compile(r"^(T\d{3,})-[a-z0-9][a-z0-9-]*\.md$")
PLAN_APPROVAL_SUBJECT = "plan: build plan approved"
PROMOTION_SCHEMA = "gsd-path/promote-next/v1"
STATE_SCHEMA = "gsd-path/state/v1"
ROUTE_SCHEMA = "gsd-path/route/v1"
STATUS_SCHEMA = "gsd-path/status/v1"
LEGACY_BIND_NEXT_JOURNAL_SCHEMA = "gsd-path/bind-next-journal/v1"
BIND_NEXT_JOURNAL_SCHEMA = "gsd-path/bind-next-journal/v2"
BIND_NEXT_JOURNAL_DIR = "gsd-path-bind-next"
PROMOTION_TRACKS = ("intent", "research", "plan", "tasks", "review")
LOOKAHEAD_PHASES = ("inspect", "define", "research", "decide", "plan")
LOOKAHEAD_FIXED_ARTIFACTS = {
    "STATE.md": "inspect",
    "research/evidence-codebase.md": "inspect",
    "research/DOCS-AUDIT.md": "inspect",
    "intent/INTENT.md": "define",
    "research/RESEARCH.md": "research",
    "research/SYNTHESIS.md": "decide",
    "plan/PLAN.md": "plan",
    "review/PLAN-PANEL.md": "plan",
    "review/PLAN-PANEL.skipped.json": "plan",
}
LOOKAHEAD_EVIDENCE_RE = re.compile(r"^research/evidence-[a-z0-9][a-z0-9-]*\.md$")
PROMOTION_RESIDUAL = ".gsd-path-promote-next-residual"
CHECKPOINT_SCHEMA = "gsd-path/state-checkpoint/v1"
CHECKPOINT_JOURNAL_NAME = "gsd-path-state-checkpoint.json"
CHECKPOINT_KINDS = ("plan", "roadmap", "roadmap-reslice")
SHIPMENT_SCHEMA = "gsd-path/shipment/v1"
SHIPMENT_JOURNAL_NAME = "gsd-path-shipment.json"
UNDO_TRANSACTION_SCHEMA = "gsd-path/undo-transaction/v2"
UNDO_TRANSACTION_NAME = "gsd-path-undo.json"

CROSS_PHASE_TRANSITIONS = {
    ("inspect", "done", "define", "active"),
    ("define", "done", "research", "active"),
    ("define", "done", "plan", "active"),
    ("research", "done", "decide", "active"),
    ("decide", "done", "roadmap", "active"),
    ("define", "active", "roadmap", "active"),
    ("decide", "done", "plan", "active"),
    ("roadmap", "done", "define", "active"),
    ("plan", "done", "build", "active"),
    ("plan", "active", "define", "active"),
    ("plan", "blocked", "define", "active"),
    ("build", "blocked", "define", "active"),
    ("build", "blocked", "plan", "active"),
    ("build", "active", "ship", "active"),
    ("build", "done", "ship", "active"),
    ("ship", "active", "shipped", "done"),
    ("build", "active", "roadmap", "active"),
    ("build", "blocked", "roadmap", "active"),
    ("ship", "blocked", "plan", "active"),
    ("ship", "blocked", "define", "active"),
    ("define", "active", "ship", "blocked"),
    ("shipped", "done", "ship", "blocked"),
    ("shipped", "done", "define", "active"),
    ("shipped", "done", "inspect", "active"),
    ("roadmap", "active", "inspect", "active"),
}


class PipelineStateError(RuntimeError):
    """Raised when pipeline state cannot be proven or changed safely."""


@dataclass(frozen=True)
class PipelineState:
    pipeline: str
    project: str
    milestone: Optional[str]
    phase: str
    status: str
    branch: Optional[str]
    archive: Optional[str]
    integration_default: str
    integration: str
    integration_source: str
    default_branch: str = "main"

    def json(self) -> dict[str, Optional[str]]:
        # ponytail: default_branch stays out of this payload; guard_hook, install
        # and the daemon probe accept only the closed STATE_FIELDS set.
        payload = asdict(self)
        del payload["default_branch"]
        return payload


@dataclass(frozen=True)
class ApprovedTaskContract:
    path: str
    text: str
    files: tuple[str, ...]


# Standalone transaction imports must reuse this state module and its types.
if __name__ == "__main__":
    sys.modules.setdefault("pipeline_state", sys.modules[__name__])


def _run_git(
    repo: Path,
    *arguments: str,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    command = _common.git_command(repo, *arguments)
    result = subprocess.run(
        command,
        capture_output=True,
        encoding="utf-8", errors="replace",
    )
    if (
        check
        and result.returncode != 0
        and arguments
        and arguments[0] == "commit"
        and _common.git_index_lock_retryable(result.stderr)
    ):
        result = subprocess.run(
            command,
            capture_output=True,
            encoding="utf-8", errors="replace",
        )
    if check and result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip()
        raise PipelineStateError(f"git {' '.join(arguments)} failed: {detail}")
    return result


def _repo_root(repo: Path) -> Path:
    if repo.is_symlink() or not repo.is_dir():
        raise PipelineStateError(f"repo must be a real directory: {repo}")
    resolved = repo.resolve()
    top = _run_git(resolved, "rev-parse", "--show-toplevel", check=False)
    if top.returncode == 0 and Path(top.stdout.strip()).resolve() != resolved:
        raise PipelineStateError(f"repo must be the worktree root: {resolved}")
    return resolved


def _track_root(repo: Path, project_dir: str) -> Path:
    repo = repo.resolve()
    relative = PurePosixPath(project_dir)
    if relative.is_absolute() or ".." in relative.parts or not relative.parts:
        raise PipelineStateError(f"project-dir must stay inside repo: {project_dir}")
    root = repo.joinpath(*relative.parts)
    if root.is_symlink() or not root.is_dir():
        raise PipelineStateError(f"project directory must be real: {root}")
    if repo not in root.resolve().parents:
        raise PipelineStateError(f"project directory escapes repo: {root}")
    return root


def _read_real_file(path: Path, label: str) -> str:
    if path.is_symlink() or not path.is_file():
        raise PipelineStateError(f"{label} must be a real file: {path}")
    return path.read_text(encoding="utf-8")


def _extension_roadmap(path: Path) -> str:
    if path.is_symlink() or not path.is_file():
        raise PipelineStateError(f"ROADMAP.md must be a real file: {path}")
    return path.read_bytes().decode("utf-8")


def _optional_real_file(path: Path, label: str) -> Optional[str]:
    if not path.exists() and not path.is_symlink():
        return None
    return _read_real_file(path, label)


def _parse_frontmatter(text: str, label: str) -> dict[str, str]:
    lines = text.splitlines()
    if not lines or lines[0] != "---":
        raise PipelineStateError(f"{label} is missing YAML frontmatter")
    values: dict[str, str] = {}
    for line in lines[1:]:
        if line == "---":
            return values
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        match = FRONTMATTER_RE.fullmatch(line)
        if match is None:
            raise PipelineStateError(f"{label} has unsupported frontmatter: {line}")
        key, raw_value = match.groups()
        if key in values:
            raise PipelineStateError(f"{label} repeats frontmatter field: {key}")
        values[key] = raw_value.strip().strip("\"'")
    raise PipelineStateError(f"{label} frontmatter is not closed")


def _nullable(value: str) -> Optional[str]:
    return None if value == NULL else value


def _bound_branch_number(value: str) -> Optional[int]:
    match = BOUND_BRANCH_RE.fullmatch(value)
    if match is None:
        return None
    number = int(match.group(1))
    return number if number >= 1 else None


def _state_from_text(text: str, label: str = "STATE.md") -> PipelineState:
    values = _parse_frontmatter(text, label)
    missing = [field for field in LEGACY_STATE_FIELDS if field not in values]
    extra = sorted(set(values) - set(STATE_FIELDS) - {"default_branch"})
    if missing:
        raise PipelineStateError(f"{label} is missing fields: {', '.join(missing)}")
    if extra:
        raise PipelineStateError(f"{label} has unknown fields: {', '.join(extra)}")
    integration_pair = {"integration_default", "integration"}
    integration_fields = integration_pair | {"integration_source"}
    present_integration_fields = integration_fields & set(values)
    if present_integration_fields not in (set(), integration_pair, integration_fields):
        raise PipelineStateError(
            f"{label} integration_default and integration must appear together"
        )

    integration_default = values.get("integration_default", "direct")
    integration = values.get("integration", "direct")
    integration_source = values.get("integration_source")
    if integration_source is None:
        integration_source = (
            "default" if integration == integration_default else "milestone"
        )

    state = PipelineState(
        pipeline=values["pipeline"],
        project=values["project"],
        milestone=_nullable(values["milestone"]),
        phase=values["phase"],
        status=values["status"],
        branch=_nullable(values["branch"]),
        archive=_nullable(values["archive"]),
        integration_default=integration_default,
        integration=integration,
        integration_source=integration_source,
        default_branch=values.get("default_branch", "main"),
    )
    _validate_state_values(state, label)
    return state


def _validate_state_values(state: PipelineState, label: str) -> None:
    if state.pipeline != PIPELINE_MARKER:
        raise PipelineStateError(f"{label} pipeline must be {PIPELINE_MARKER}")
    if state.project == NULL or not SLUG_RE.fullmatch(state.project):
        raise PipelineStateError(f"{label} project must be a slug")
    if state.milestone is not None and not SLUG_RE.fullmatch(state.milestone):
        raise PipelineStateError(f"{label} milestone must be null or a slug")
    if state.phase not in PHASES:
        raise PipelineStateError(f"{label} has invalid phase: {state.phase}")
    if state.status not in STATUSES:
        raise PipelineStateError(f"{label} has invalid status: {state.status}")
    if state.integration_default not in INTEGRATION_MODES:
        raise PipelineStateError(
            f"{label} has invalid integration_default: {state.integration_default}"
        )
    if state.integration not in INTEGRATION_MODES:
        raise PipelineStateError(f"{label} has invalid integration: {state.integration}")
    if state.integration_source not in INTEGRATION_SOURCES:
        raise PipelineStateError(
            f"{label} has invalid integration_source: {state.integration_source}"
        )
    if (
        state.integration_source == "default"
        and state.integration != state.integration_default
    ):
        raise PipelineStateError(
            f"{label} default-sourced integration must match integration_default"
        )
    if not _common.valid_default_branch(state.default_branch):
        raise PipelineStateError(
            f"{label} has invalid default_branch: {state.default_branch}"
        )
    if state.branch is not None and _bound_branch_number(state.branch) is None:
        raise PipelineStateError(f"{label} has invalid branch: {state.branch}")
    archive_match = ARCHIVE_RE.fullmatch(state.archive or "")
    if state.archive is not None and (
        archive_match is None or int(archive_match.group(1)) < 1
    ):
        raise PipelineStateError(f"{label} has invalid archive: {state.archive}")
    if state.phase == "shipped" and state.status != "done":
        raise PipelineStateError(f"{label} shipped phase requires status done")
    if state.phase == "shipped" and state.archive is None:
        raise PipelineStateError(f"{label} shipped phase requires an archive")
    if state.archive is not None and state.phase not in {"build", "ship", "shipped"}:
        raise PipelineStateError(
            f"{label} archive is only legal during build, ship, or shipped"
        )
    if state.phase in {"ship", "shipped"} and state.branch is None:
        raise PipelineStateError(f"{label} {state.phase} phase requires a branch")
    if archive_match is not None:
        if state.milestone != archive_match.group(2):
            raise PipelineStateError(f"{label} archive does not match milestone")
        branch_number = _bound_branch_number(state.branch or "")
        if branch_number is None or branch_number != int(archive_match.group(1)):
            raise PipelineStateError(f"{label} archive does not match branch")


def _is_lookahead(project_dir: str) -> bool:
    return PurePosixPath(project_dir) == PurePosixPath(".project/next")


def _validate_state_context(
    state: PipelineState,
    project_dir: str,
    label: str,
) -> None:
    if not _is_lookahead(project_dir):
        return
    if state.branch is not None or state.archive is not None:
        raise PipelineStateError(f"{label} lookahead branch and archive must be null")
    if state.phase not in LOOKAHEAD_PHASES:
        raise PipelineStateError(f"{label} lookahead cannot enter {state.phase}")


def load_state(repo: Path, project_dir: str = ".project") -> tuple[PipelineState, str, Path]:
    root = _track_root(repo, project_dir)
    path = root / "STATE.md"
    text = _read_real_file(path, "STATE.md")
    state = _state_from_text(text)
    _validate_state_context(state, project_dir, "STATE.md")
    if _is_lookahead(project_dir):
        _validate_next_layout(root, state)
    return state, text, path


def validate_state(repo: Path, project_dir: str = ".project") -> dict[str, object]:
    resolved = _repo_root(repo)
    state, _, path = load_state(resolved, project_dir)
    return {
        "schema": STATE_SCHEMA,
        "status": "valid",
        "path": str(path),
        "state": state.json(),
        "default_branch": state.default_branch,
    }


def undo_transaction(repo: Path) -> Optional[dict[str, object]]:
    resolved = _repo_root(repo)
    path = _git_path(resolved, UNDO_TRANSACTION_NAME)
    if not path.exists() and not path.is_symlink():
        return None
    value = _read_json(path)
    expected = {
        "schema",
        "repo",
        "kind",
        "expected_head",
        "parent",
        "branch",
        "worktree_fingerprint",
        "archive",
        "archive_fingerprint",
        "discussion",
    }
    if value.get("kind") == "member-task":
        # A member landing undo also names the member reset it performs first.
        expected |= {"member", "landing", "member_parent"}
    if set(value) != expected or value.get("schema") != UNDO_TRANSACTION_SCHEMA:
        raise PipelineStateError("undo transaction has invalid fields")
    if value.get("repo") != str(resolved):
        raise PipelineStateError("undo transaction belongs to another worktree")
    kind = value.get("kind")
    if kind not in {"checkpoint", "uncommitted-archive", "member-task"}:
        raise PipelineStateError("undo transaction has invalid kind")
    for field in ("expected_head", "parent") + (("landing", "member_parent") if kind == "member-task" else ()):
        field_value = value.get(field)
        if not isinstance(field_value, str) or not re.fullmatch(
            r"[0-9a-f]{40,64}", field_value
        ):
            raise PipelineStateError(f"undo transaction has invalid {field}")
    branch = value.get("branch")
    if not isinstance(branch, str) or BOUND_BRANCH_RE.fullmatch(branch) is None:
        raise PipelineStateError("undo transaction has invalid branch")
    fingerprint = value.get("worktree_fingerprint")
    if not isinstance(fingerprint, str) or not re.fullmatch(
        r"[0-9a-f]{64}", fingerprint
    ):
        raise PipelineStateError("undo transaction has invalid worktree fingerprint")
    archive = value.get("archive")
    archive_fingerprint = value.get("archive_fingerprint")
    if kind in {"checkpoint", "member-task"} and (
        archive is not None or archive_fingerprint is not None
    ):
        raise PipelineStateError(f"{kind} undo transaction cannot name an archive")
    if kind == "member-task" and not isinstance(value.get("member"), str):
        raise PipelineStateError("member-task undo transaction has invalid member")
    if kind == "uncommitted-archive" and (
        not isinstance(archive, str) or ARCHIVE_RE.fullmatch(archive) is None
    ):
        raise PipelineStateError("archive undo transaction has invalid archive")
    if kind == "uncommitted-archive" and (
        not isinstance(archive_fingerprint, str)
        or not re.fullmatch(r"[0-9a-f]{64}", archive_fingerprint)
    ):
        raise PipelineStateError(
            "archive undo transaction has invalid archive fingerprint"
        )
    discussion = value.get("discussion")
    if discussion is not None and (
        not isinstance(discussion, dict)
        or set(discussion) != {"DIALOGUE.md", "ANSWERS.md"}
        or any(not isinstance(content, str) for content in discussion.values())
    ):
        raise PipelineStateError("undo transaction has invalid discussion records")
    return value


def transaction_journals(repo: Path) -> dict[str, Optional[str]]:
    """Return paths of any in-progress helper journals. Read-only."""
    resolved = _repo_root(repo)
    found: dict[str, Optional[str]] = {}
    named = {
        "checkpoint": CHECKPOINT_JOURNAL_NAME,
        "shipment": SHIPMENT_JOURNAL_NAME,
        "promotion": "gsd-path-promote-next.json",
        "abandon": "gsd-path-abandon.json",
    }
    for key, name in named.items():
        path = _git_path(resolved, name)
        found[key] = str(path) if path.exists() or path.is_symlink() else None
    state, _, _ = load_state(resolved)
    bind_recovery = _bind_next_recovery(resolved, state)
    found["bind_next"] = (
        str(bind_recovery["route"]["journal"])
        if bind_recovery is not None
        else None
    )
    transaction = undo_transaction(resolved)
    found["undo"] = (
        str(_git_path(resolved, UNDO_TRANSACTION_NAME))
        if transaction is not None
        else None
    )
    try:
        collect = collect_artifact_recoveries(resolved)
    except IsolationError as error:
        raise PipelineStateError(str(error)) from error
    found["collect_artifact"] = str(collect[0]["journal"]) if collect else None
    return found


def _optional_rev(repo: Path, spec: str) -> Optional[str]:
    result = _run_git(repo, "rev-parse", "--verify", "--quiet", spec, check=False)
    sha = result.stdout.strip()
    return sha if result.returncode == 0 and sha else None


def _is_ancestor(repo: Path, ancestor: str, descendant: str) -> bool:
    result = _run_git(
        repo,
        "merge-base",
        "--is-ancestor",
        ancestor,
        descendant,
        check=False,
    )
    if result.returncode == 0:
        return True
    if result.returncode == 1:
        return False
    detail = result.stderr.strip() or result.stdout.strip() or "git ancestry probe failed"
    raise PipelineStateError(detail)


def _live_annotated_tag(repo: Path, tag_ref: str) -> tuple[str, str]:
    result = _run_git(
        repo,
        "ls-remote",
        "--exit-code",
        "origin",
        tag_ref,
        f"{tag_ref}^{{}}",
        check=False,
    )
    if result.returncode == 2:
        raise PipelineStateError("published milestone tag is missing on origin")
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip()
        raise PipelineStateError(
            f"could not inspect published milestone tag on origin: {detail}"
        )
    refs: dict[str, str] = {}
    for line in result.stdout.splitlines():
        fields = line.split("\t", 1)
        if (
            len(fields) != 2
            or fields[1] in refs
            or re.fullmatch(r"[0-9a-f]{40}", fields[0]) is None
        ):
            raise PipelineStateError("origin returned invalid milestone tag data")
        refs[fields[1]] = fields[0]
    peeled_ref = f"{tag_ref}^{{}}"
    if set(refs) != {tag_ref, peeled_ref}:
        raise PipelineStateError("origin milestone tag is missing or not annotated")
    return refs[tag_ref], refs[peeled_ref]


def _commit_subject_body(repo: Path, revision: str = "HEAD") -> tuple[str, str]:
    raw = _run_git(repo, "cat-file", "commit", revision).stdout
    try:
        message = raw.split("\n\n", 1)[1]
    except IndexError as error:
        raise PipelineStateError(f"commit {revision} has no message body") from error
    subject, _, rest = message.partition("\n")
    return subject.strip(), rest.lstrip("\n")


def _pending_answers(repo: Path) -> tuple[list[dict[str, str]], Optional[str]]:
    answers = repo / ".project" / "discuss" / "ANSWERS.md"
    if not answers.exists() and not answers.is_symlink():
        return [], None
    try:
        if __package__:
            from .discussion_records import DiscussionError, pending_records
        else:
            try:
                from discussion_records import DiscussionError, pending_records
            except ModuleNotFoundError as error:  # pragma: no cover - package imports used by tests
                if error.name != "discussion_records":
                    raise
                from scripts.discussion_records import DiscussionError, pending_records
    except ModuleNotFoundError as error:
        if error.name not in {"scripts", "scripts.discussion_records"}:
            raise
        return [], "discussion_records helper is unavailable"
    try:
        records = pending_records(answers.parent)
    except (DiscussionError, OSError, UnicodeDecodeError, ValueError) as error:
        return [], str(error)
    pending: list[dict[str, str]] = []
    for record in records:
        pending.append(
            {
                "answer": str(record.get("answer") or ""),
                "owner": str(record.get("owner") or ""),
                "target": str(record.get("target") or ""),
                "status": str(record.get("status") or ""),
            }
        )
    return pending, None


def _next_skill(route: Mapping[str, object]) -> Optional[str]:
    action = route.get("action")
    phase = route.get("phase")
    if action == "run-phase" and isinstance(phase, str):
        return f"gsd-path-{phase}"
    if action in {
        "bind-initial",
        "resume-checkpoint",
        "resume-shipment",
        "resume-promotion",
        "resume-next-handoff",
        "resume-undo",
        "validate-integrated",
        "block",
    }:
        return "gsd-path-undo" if action == "resume-undo" else "gsd-path"
    return None


def _local_program_baseline(repo: Path, state: PipelineState) -> tuple[str, Optional[str]]:
    shown = _common.run_git(repo, "show", "HEAD:.project/ROADMAP.md")
    current = shown.stdout if not shown.returncode else None
    if current and any("gsd-path/" + row["id"] == state.branch
                       and row["fields"].get("Status", (-1, ""))[1] == "abandoned"
                       for row in roadmap.roadmap_blocks(current)):
        return "HEAD", current
    if state.milestone is not None:
        return "HEAD", current
    if not current and not _optional_rev(repo, "HEAD"):
        return "HEAD", current
    changes = _common.run_git(repo, "log", "--first-parent", "--format=%H", "--", ".project/ROADMAP.md")
    if changes.returncode:
        raise PipelineStateError(changes.stderr.strip())
    baseline = None
    for revision in changes.stdout.splitlines():
        prior = _common.run_git(repo, "show", f"{revision}:.project/ROADMAP.md")
        if prior.returncode:
            break
        if roadmap.program_terminal(prior.stdout):
            baseline = revision, prior.stdout
        elif baseline:
            break
    return baseline or ("HEAD", current)


def _program_baseline(repo: Path, state: PipelineState) -> tuple[str, Optional[str]]:
    ref = f"refs/remotes/origin/{state.default_branch}"
    shown = _common.run_git(repo, "show", f"{ref}:.project/ROADMAP.md")
    if not shown.returncode and roadmap.program_terminal(shown.stdout):
        return ref, shown.stdout
    return _local_program_baseline(repo, state)


def _terminal_program_roadmap(
    resolved: Path,
    state: PipelineState,
    lookahead: bool,
) -> Optional[tuple[str, str]]:
    if lookahead or state.milestone is not None or state.phase not in {"inspect", "define", "roadmap"}:
        return None
    revision, committed = _program_baseline(resolved, state)
    return (revision, committed) if committed and roadmap.program_terminal(committed) else None


def next_program_number(resolved: Path, max_roadmap: int) -> int:
    project = resolved / ".project"
    max_archive = 0
    if (project / "archive").is_dir():
        if __package__:
            from .archive_milestone import ArchiveError, archive_sequence_entries
        else:
            try:
                from archive_milestone import ArchiveError, archive_sequence_entries
            except ModuleNotFoundError:  # pragma: no cover - package imports
                from scripts.archive_milestone import ArchiveError, archive_sequence_entries
        try:
            max_archive = max(archive_sequence_entries(resolved), default=0)
        except ArchiveError as error:
            raise PipelineStateError(str(error)) from error
    return max(max_roadmap, max_archive) + 1


def program_extension_status(
    repo: Path,
    *,
    snapshot: Optional[Mapping[str, object]] = None,
) -> dict[str, object]:
    """Report whether a shipped program roadmap is verified and ready to extend."""
    resolved = _repo_root(repo)
    project = _track_root(resolved, ".project")
    path = project / "ROADMAP.md"
    if not path.is_file() or path.is_symlink():
        raise PipelineStateError("program extension requires ROADMAP.md")
    text = _read_real_file(path, "ROADMAP.md")
    terminal = roadmap.program_terminal(text)
    if snapshot is None:
        state = load_state(resolved)[0].json()
        completion = _completion_status(resolved, state, ".project")
    else:
        state = snapshot["state"]
        completion = snapshot["completion"]
    shipped = bool(state["phase"] == "shipped" and state["status"] == "done" and state["archive"])
    integrated = completion["status"] == "verified"
    extendable = bool(terminal and shipped and integrated)
    result: dict[str, object] = {
        "roadmap_terminal": terminal,
        "integrated": integrated,
        "extendable": extendable,
        "select_base_status": (
            "complete" if terminal else roadmap.select_lookahead(text).get("status")
        ),
    }
    if terminal:
        blocks = roadmap.roadmap_blocks(text)
        max_roadmap = max((int(block["id"][1:]) for block in blocks), default=0)
        next_number = next_program_number(resolved, max_roadmap)
        result["next_id"] = f"M{next_number:03d}"
        result["next_branch"] = f"gsd-path/M{next_number:03d}"
    if integrated:
        proof = completion["proof"]
        result["ship"] = proof["commit"]
        result["landing"] = proof["landing"]
        result["base"] = proof["base"]
        result["mode"] = proof["mode"]
    if not extendable:
        if not terminal:
            result["reason"] = "program roadmap still has non-terminal milestones"
        elif not shipped:
            result["reason"] = (
                f"program extension requires shipped/done state, got {state['phase']}/{state['status']}"
            )
        else:
            result["reason"] = str(
                completion.get("reason") or "milestone integration is not verified"
            )
    if snapshot is None:
        result["state"] = state
    return result


def _completion_status(repo: Path, state: Mapping[str, object], project_dir: str) -> dict:
    if project_dir != ".project" or state.get("phase") != "shipped":
        return {"status": "not-shipped"}
    if __package__:
        from . import integration
    else:
        import integration
    try:
        proof = integration.validate_integrated(
            repo, str(state.get("milestone") or ""), refresh=False, historical=True)
    except (integration.ArchiveError, OSError) as error:
        return {"status": "unverified", "reason": str(error)}
    return {"status": "verified", "proof": proof}


def _member_status(repo: Path, state: Mapping[str, object]) -> Optional[list]:
    """Locked members and their ship close, when this milestone has a member lock."""
    if __package__:
        from scripts import members
    else:
        import members
    archive = state.get("archive")
    locks = [repo / ".project" / "build" / "members.json"]
    if isinstance(archive, str) and archive not in {"", "null"}:
        locks.insert(0, repo / archive.rstrip("/") / "build" / "members.json")
    lock = next((path for path in locks if path.is_file()), None)
    if lock is None:
        return None
    closed = {}
    match = re.fullmatch(r"gsd-path/M(\d{3,})", str(state.get("branch") or ""))
    if match is not None:
        common = Path(_run_git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir").stdout.strip())
        closed = {row["name"]: row.get("status") for row in members.milestone_member_close(common, int(match.group(1)))}
    entries = json.loads(lock.read_text(encoding="utf-8"))["members"]
    return [{"name": entry["name"], "branch": entry["branch"], "close": closed.get(entry["name"])}
            for entry in entries]


def status_state(repo: Path, project_dir: str = ".project") -> dict[str, object]:
    """Report owned state, route, and git facts without advancing a phase."""
    resolved = _repo_root(repo)
    routed = route_state(resolved, project_dir)
    state = routed["state"]
    route = routed["route"]
    has_git = (
        _run_git(resolved, "rev-parse", "--git-dir", check=False).returncode == 0
    )
    head = _optional_rev(resolved, "HEAD") if has_git else None
    branch = _current_branch(resolved) if has_git else None
    origin_branch = (
        _optional_rev(resolved, f"refs/remotes/origin/{branch}")
        if branch
        else None
    )
    # The key keeps its name for status consumers; the ref follows STATE.
    default_branch = routed["default_branch"]
    origin_main = (
        _optional_rev(resolved, f"refs/remotes/origin/{default_branch}") if has_git else None
    )
    pending, pending_error = _pending_answers(resolved)
    lookahead = resolved / ".project" / "next"
    subject = ""
    if head is not None:
        subject, _ = _commit_subject_body(resolved, head)
    journals = transaction_journals(resolved) if has_git else {
        "checkpoint": None,
        "shipment": None,
        "promotion": None,
        "abandon": None,
        "bind_next": None,
        "undo": None,
        "collect_artifact": None,
    }
    completion = _completion_status(resolved, state, project_dir)
    member_rows = _member_status(resolved, state) if has_git and project_dir == ".project" else None
    factory_snapshot = None
    if project_dir == ".project":
        if __package__:
            from . import factory_status
        else:
            import factory_status
        profile = factory_status.resolve_factory(resolved)
        if profile["enabled"]:
            factory_snapshot = factory_status.enrich_status(
                resolved,
                {
                    "state": state,
                    "completion": completion,
                    "route": route,
                    "pending_answers": pending,
                    "pending_error": pending_error,
                },
            )
    handoff = phase_handoff(
        state, route, _track_root(resolved, project_dir) / "STATE.md", completion, factory_snapshot
    )
    result = {
        "schema": STATUS_SCHEMA,
        "advance": False,
        "completion": completion,
        "state": state,
        "default_branch": default_branch,
        "route": route,
        "path": str(_track_root(resolved, project_dir) / "STATE.md"),
        "git": {
            "branch": branch,
            "head": head,
            "subject": subject,
            "dirty": _worktree_changes(resolved) if has_git else [],
            "origin_branch": origin_branch,
            "origin_main": origin_main,
            "published": bool(
                head
                and origin_branch
                and _is_ancestor(resolved, head, origin_branch)
            ),
            "ancestor_of_origin_main": bool(
                head and origin_main and _is_ancestor(resolved, head, origin_main)
            ),
        },
        "pending_answers": pending,
        "pending_error": pending_error,
        "lookahead": lookahead.exists() or lookahead.is_symlink(),
        "journals": journals,
        "next_skill": _next_skill(route if isinstance(route, dict) else {}),
        "handoff": handoff,
    }
    if factory_snapshot is not None:
        result["factory_snapshot"] = factory_snapshot
    if member_rows is not None:
        result["members"] = member_rows
    return result


def phase_handoff(state: Mapping[str, object], route: Mapping[str, object], path: Path,
                  completion: Mapping[str, object],
                  factory_snapshot: Optional[Mapping[str, object]] = None) -> dict[str, str]:
    """Present the authoritative route without granting continuation authority."""
    action = route["action"]
    if action == "run-phase":
        next_action = f"Invoke $gsd-path to continue with {route['phase']}."
        router_next = f"Continue with {route['phase']}; honor its input and approval gates."
    else:
        next_action = router_next = f"{action}: {route['reason']}"
    if route.get("offer"):
        next_action, router_next = (
            f"{text.rstrip('.')}. {route['offer']}" for text in (next_action, router_next))
    outcome = f"{state['phase']}/{state['status']}"
    if route.get("repair_ruling"):
        outcome += f". Owner authorized one more plan repair: {route['repair_ruling']}"
    if completion["status"] == "unverified":
        outcome = f"Unverified: {outcome}"
    handoff = {
        "outcome": outcome,
        "review": str(path),
        "next": next_action,
        "phase_next": next_action,
        "router_next": router_next,
    }
    if isinstance(factory_snapshot, Mapping) and factory_snapshot.get("milestone_terminal"):
        pr = factory_snapshot.get("pull_request")
        url = pr.get("url") if isinstance(pr, Mapping) else None
        detail = f" Factory stop reached; pull request {url} is merge-ready." if url else (
            " Factory verified-pr stop reached; hand off to the control plane for merge."
        )
        handoff["factory_next"] = (
            "Halt unattended execution for human or control-plane merge; do not run interactive ship prompts."
            + detail
        )
    elif isinstance(factory_snapshot, Mapping) and factory_snapshot.get("factory", {}).get("enabled"):
        handoff["factory_next"] = (
            "Continue the routed phase under factory mode; poll factory-snapshot or status for blockers."
        )
    return handoff


def _current_branch(repo: Path) -> Optional[str]:
    result = _run_git(
        repo,
        "symbolic-ref",
        "--quiet",
        "--short",
        "HEAD",
        check=False,
    )
    if result.returncode == 1:
        return None
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip()
        raise PipelineStateError(f"could not inspect current branch: {detail}")
    return result.stdout.strip()


def _intent_lane(track: Path) -> Optional[str]:
    text = _optional_real_file(track / "intent" / "INTENT.md", "INTENT.md")
    if text is None:
        return None
    match = re.search(r"(?m)^Lane:\s*(standard|quick|milestone)\b", text)
    if match is None:
        return "standard"
    return match.group(1)


def _active_roadmap_has_questions(project: Path, milestone: Optional[str] = None) -> bool:
    text = _read_real_file(project / "ROADMAP.md", "ROADMAP.md")
    try:
        return roadmap.has_questions(text, milestone)
    except roadmap.RoadmapError as error:
        raise PipelineStateError(str(error)) from error

def _valid_patch_findings(repo: Path) -> bool:
    validator = Path(__file__).resolve().with_name("check_handoffs.py")
    if validator.is_symlink() or not validator.is_file():
        raise PipelineStateError(f"patch validator must be a real file: {validator}")
    result = subprocess.run(
        [
            sys.executable,
            "-B",
            str(validator),
            "patch",
            "--repo",
            str(repo),
        ],
        capture_output=True,
        encoding="utf-8", errors="replace",
    )
    return result.returncode == 0


TAKEOVER_JOURNAL_NAME = "gsd-path-adopt-repository.json"
TAKEOVER_OFFER = (
    "This project is not on GitHub yet: Path can create the repository, or use an empty one that you already have, after "
    "it shows you every file that goes online and you approve; your state and your files stay as they are."
)
PUBLISH_OFFER = (
    "This project is not on GitHub yet and holds work that is not Path's own ({}), so Path does not publish it. "
    "Before you publish it yourself, look through the history: private files deleted later are still in it. Then commit "
    "your work, create an empty GitHub repository as origin, push the default branch with all its commits, and run the "
    "router again."
)
# What Path itself writes, by exact name. A folder name proves nothing: a file of the owner can be in any folder.
_OWN_ROOTS = frozenset("agents claude cursor github grok kimi-code kiro opencode qwen".split())
_OWN_SKILLS = frozenset(["path", "gsd-path", *("gsd-path-" + name for name in (
    "build decide define discuss docs-audit forensics inspect loop migrate plan research roadmap ship undo").split())])
_OWN_SKILL_FILES = frozenset([
    "SKILL.md", "VERSION", "agents/openai.yaml", "examples/ci-repair.LOOP.md",
    *(f"{name}.md" for name in "BUILD DECIDE DEFINE DOCS-AUDIT INSPECT PLAN RESEARCH ROADMAP SHIP".split()),
    *(f"references/{name}.md" for name in (
        "build-abandon build-native build-recovery codebase-mapper coder config decider dispatch docs-auditor "
        "jev-review model-policy operating-rules planner researcher reviewer-final reviewer-panel "
        "reviewer-skeptic reviewer-wave reviewer roadmapper runtime-selection spec-probes").split()),
    *(f"scripts/{name}.py" for name in (
        "_common archive_milestone bootstrap_repository build_recovery build_state check_docs_audit "
        "check_handoffs check_task_briefs check_update core_hook_gate core_hook_settings detect_project "
        "discussion_records discussion_validate dispatch_driver factory_status forge_checks git_guard integration isolation "
        "jev_review lean_verification loop_run members migrate_core model_policy path_config pipeline_diagnose "
        "pipeline_git pipeline_state pipeline_undo program promote_lookahead review_findings review_panel roadmap "
        "state_checkpoint state_promote status_runtime task_context token_budget workflow_run worktree_paths").split()),
    *(f"templates/{name}.md" for name in (
        "answers archive-manifest charter codebase dialogue docs-audit evidence examples/final-review "
        "examples/gap-review examples/wave-review final-review gap-review intent loop patch-findings plan-panel "
        "plan repository research-handoff roadmap skeptic state synthesis task wave-panel wave-review").split()),
])
_OWN_FILES = frozenset([
    ".cursor/agents/gsd-path.md",
    *(f".gsd-path/{name}" for name in "config.json git_guard.py guard_hook.py runtime.json status_runtime.py".split()),
    *(f".project/{name}" for name in (
        "STATE.md CHARTER.md ROADMAP.md SYNTHESIS.md LESSONS.md MEMBERS.md REPOSITORY.md config.json model-policy.json "
        "intent/INTENT.md research/RESEARCH.md research/SYNTHESIS.md research/DOCS-AUDIT.md "
        "research/evidence-codebase.md discuss/DIALOGUE.md discuss/ANSWERS.md").split()),
])
# The installer keeps the owner's text beside its own, so these count only when nothing else is in them.
_OWN_CONTRACTS = {
    "AGENTS.md": re.compile(r"\s*<!-- gsd-path:begin -->\n(?:(?!<!-- gsd-path:).)*<!-- gsd-path:end -->\s*", re.S),
    "WORKFLOW.md": re.compile(r"# WORKFLOW\.md — GSD Path Pipeline SOP\n.*", re.S),
    ".claude/CLAUDE.md": re.compile(r"@\.\./AGENTS\.md\n@\.\./WORKFLOW\.md\n"),
}
_HOOK_SETTINGS = frozenset({".claude/settings.json", ".codex/hooks.json", ".cursor/hooks.json"})


def _own_file(path: str, read) -> bool:
    """Whether Path wrote this file, and nothing of the owner is in it."""
    if path in _OWN_CONTRACTS:
        try:
            return _OWN_CONTRACTS[path].fullmatch(read().replace("\r\n", "\n")) is not None
        except (OSError, ValueError):
            return False
    if path not in _HOOK_SETTINGS:
        root, _, rest = path.partition("/skills/")
        skill, _, name = rest.partition("/")
        return path in _OWN_FILES or (
            root[:1] == "." and root[1:] in _OWN_ROOTS and skill in _OWN_SKILLS and name in _OWN_SKILL_FILES)
    commands: list[str] = []

    def pairs(items):
        commands.extend(value for key, value in items if key.startswith("command") and isinstance(value, str))
        return dict(items)

    try:
        settings = json.loads(read(), object_pairs_hook=pairs)
    except (OSError, ValueError):
        return False
    return (isinstance(settings, dict) and set(settings) <= {"hooks", "version"} and bool(commands)
            and all(re.search(r"\.gsd-path[/\\]+guard_hook\.py", command) for command in commands))


def _through_link(repo: Path, path: str) -> bool:
    """A link or junction shows a file of another folder under a name in this one."""
    current = repo
    for part in PurePosixPath(path).parts:
        current /= part
        if os.path.lexists(current) and _is_link_like(current.lstat()):
            return True
    return False


def origin_address(repo: Path) -> Optional[str]:
    """The address of origin as its owner wrote it, before Git rewrites anything."""
    if not (repo / ".git").exists():
        return None
    listed = _run_git(repo, "config", "--get-all", "remote.origin.url", check=False).stdout.splitlines()
    return listed[0] if listed else None


def _origin_commits(repo: Path) -> Optional[set[str]]:
    """The commits that origin names, from the last fetch or from origin itself; None when it cannot be read."""
    tracked = _run_git(repo, "for-each-ref", "--format=%(objectname)", "refs/remotes/origin").stdout.split()
    if tracked:
        return set(tracked)
    if origin_address(repo) is None:
        return set()
    try:
        listed = subprocess.run(
            _common.git_command(repo, "ls-remote", "origin"), capture_output=True, encoding="utf-8", errors="replace",
            timeout=20, env={**_common.git_environment(), "GIT_TERMINAL_PROMPT": "0"})
    except subprocess.TimeoutExpired:
        return None
    return {line.split("\t")[0] for line in listed.stdout.splitlines()} if listed.returncode == 0 else None


def adoption_published(repo: Path) -> bool:
    """Whether origin holds exactly the commit that a stopped adoption was approved to publish."""
    journal = repo / ".git" / TAKEOVER_JOURNAL_NAME
    try:
        commit = json.loads(journal.read_text(encoding="utf-8"))["preview"]["commit"]
    except (OSError, ValueError, KeyError, TypeError):
        return False
    return not journal.is_symlink() and _origin_commits(repo) == {commit}


def repository_takeover(repo: Path) -> Optional[dict[str, object]]:
    """Whether Path may create the GitHub repository of this unbound project; None when bind-initial applies.

    The proof is a history without commits, or with commits of Path's own files
    only, and no file of anyone else in the folder. It changes nothing.
    """
    git_dir = repo / ".git"
    commits: list[str] = []
    if git_dir.is_symlink() or git_dir.is_file():
        return None  # a linked worktree or a submodule belongs to another repository
    listing = ("ls-files", "-z", "--cached", "--others", "--exclude-standard")
    if git_dir.exists():
        if adoption_published(repo):
            return {"mode": "adopt-repository", "offer": TAKEOVER_OFFER}
        if _origin_commits(repo) != set():
            return None
        head = _optional_rev(repo, "HEAD")
        commits = _run_git(repo, "--no-replace-objects", "rev-list", "--all", *([head] if head else [])).stdout.split()
        listed = _run_git(repo, *listing).stdout
    else:
        if _run_git(repo, "rev-parse", "--git-dir", check=False).returncode == 0:
            return None  # a folder inside another repository
        with tempfile.TemporaryDirectory(prefix="gsd-path-adopt-") as store:
            # The same listing as after `git init`, without making a Git directory in the folder.
            _run_git(Path(store), "init", "-q")
            environment = {**_common.git_environment(), "GIT_DIR": str(Path(store) / ".git"),
                           "GIT_WORK_TREE": str(repo)}
            result = _common.run_git(repo, *listing, env=environment)
            if result.returncode != 0:
                raise PipelineStateError(f"could not list the project files: {result.stderr.strip()}")
            listed = result.stdout
    paths = sorted(set(listed.split("\0")) - {""})
    foreign = [path for path in paths
               if _through_link(repo, path) or not _own_file(path, lambda: (repo / path).read_text(encoding="utf-8"))]
    for commit in commits:
        if foreign:
            break
        tree = _run_git(repo, "--no-replace-objects", "ls-tree", "-r", "-z", commit).stdout
        for entry in filter(None, tree.split("\0")):
            fields, path = entry.split("\t", 1)
            if fields.split()[0] not in {"100644", "100755"} or not _own_file(
                    path, lambda: _run_git(repo, "--no-replace-objects", "show", f"{commit}:{path}").stdout):
                foreign.append(path)
    if foreign:
        return {"mode": "publish-first", "foreign": foreign,
                "offer": PUBLISH_OFFER.format(json.dumps(foreign[0]) + (", …" if len(foreign) > 1 else ""))}
    return {
        "mode": "adopt-repository", "offer": TAKEOVER_OFFER, "commits": commits, "paths": paths,
        "files": [path for path in paths if not path.startswith(".project/") and (repo / path).is_file()],
    }


def _selected_initial_branch(project: Path, state: PipelineState) -> str:
    roadmap = project / "ROADMAP.md"
    if roadmap.exists() or roadmap.is_symlink():
        text = _read_real_file(roadmap, "ROADMAP.md")
        lines = text.splitlines(keepends=True)
        active: list[tuple[str, str]] = []
        for slug, (milestone_id, start, end) in _roadmap_sections(text).items():
            statuses = [
                match.group(1)
                for line in lines[start:end]
                if (match := re.match(r"^Status:\s*(\S+)", line)) is not None
            ]
            if statuses == ["active"]:
                active.append((milestone_id, slug))
        if len(active) != 1:
            raise PipelineStateError("ROADMAP.md must have exactly one active milestone")
        milestone_id, slug = active[0]
        if state.milestone is not None and state.milestone != slug:
            raise PipelineStateError("STATE.milestone does not match active roadmap entry")
        return f"gsd-path/{milestone_id}"

    archive = project / "archive"
    numbers: list[int] = []
    if archive.exists() or archive.is_symlink():
        if archive.is_symlink() or not archive.is_dir():
            raise PipelineStateError(f"archive root must be a real directory: {archive}")
        for child in archive.iterdir():
            if _common.is_ignored_junk(child):
                continue
            match = re.fullmatch(r"(\d{3,})-[a-z0-9][a-z0-9-]*", child.name)
            if (
                child.is_symlink()
                or not child.is_dir()
                or match is None
                or int(match.group(1)) < 1
            ):
                raise PipelineStateError(f"archive root has invalid entry: {child}")
            numbers.append(int(match.group(1)))
    number = max(numbers) + 1 if numbers else 1
    return f"gsd-path/M{number:03d}"


def _route_result(
    state: PipelineState,
    action: str,
    *,
    phase: Optional[str] = None,
    mode: Optional[str] = None,
    reason: str,
) -> dict[str, object]:
    route = {"action": action, "reason": reason}
    if phase is not None:
        route["phase"] = phase
    if mode is not None:
        route["mode"] = mode
    return {
        "schema": ROUTE_SCHEMA,
        "state": state.json(),
        "default_branch": state.default_branch,
        "route": route,
    }


def _legacy_bind_next_landing(repo: Path, state: PipelineState) -> str:
    if ARCHIVE_RE.fullmatch(state.archive or "") is None:
        raise PipelineStateError("legacy bind-next journal requires a shipped archive")
    archive_name = PurePosixPath(state.archive or "").name
    tag_ref = f"refs/tags/milestone/{archive_name}"
    published_ref = f"refs/remotes/origin/tags/milestone/{archive_name}"
    for label, ref in (("local", tag_ref), ("published", published_ref)):
        tag_type = _run_git(repo, "cat-file", "-t", ref, check=False)
        if tag_type.returncode != 0 or tag_type.stdout.strip() != "tag":
            raise PipelineStateError(
                f"legacy bind-next journal {label} milestone tag is missing or not annotated"
            )
    local_object = _run_git(repo, "rev-parse", "--verify", tag_ref).stdout.strip()
    published_object = _run_git(
        repo,
        "rev-parse",
        "--verify",
        published_ref,
    ).stdout.strip()
    if local_object != published_object:
        raise PipelineStateError(
            "legacy bind-next journal milestone tags do not match"
        )
    landing = _run_git(
        repo,
        "rev-parse",
        "--verify",
        f"{tag_ref}^{{commit}}",
    ).stdout.strip()
    published_landing = _run_git(
        repo,
        "rev-parse",
        "--verify",
        f"{published_ref}^{{commit}}",
    ).stdout.strip()
    if landing != published_landing:
        raise PipelineStateError(
            "legacy bind-next journal milestone tag landings do not match"
        )
    return landing


def _bind_next_journal_recovery(
    repo: Path,
    state: PipelineState,
    path: Path,
    transaction: dict[str, object],
    current: Optional[str],
) -> Optional[dict[str, object]]:
    required = (
        "branch",
        "previous_branch",
        "ship",
        "remote_default",
        "base",
        "stage",
    )
    expected_fields = {"schema", "repo", *required}
    optional_fields = {"allow_remote_absent"}
    if transaction["schema"] == BIND_NEXT_JOURNAL_SCHEMA:
        expected_fields.add("landing")
    else:
        optional_fields.add("landing")
    if (
        not expected_fields <= set(transaction)
        or set(transaction) - expected_fields - optional_fields
    ):
        raise PipelineStateError("bind-next journal has unsupported fields")
    if any(not isinstance(transaction.get(key), str) for key in required):
        raise PipelineStateError("bind-next journal is missing request fields")
    landing_value = transaction.get("landing")
    if transaction["schema"] == BIND_NEXT_JOURNAL_SCHEMA and not isinstance(
        landing_value, str
    ):
        raise PipelineStateError("bind-next journal is missing request fields")
    if landing_value is not None and not isinstance(landing_value, str):
        raise PipelineStateError("bind-next journal has invalid landing")
    allow_remote_absent = transaction.get("allow_remote_absent", False)
    if not isinstance(allow_remote_absent, bool):
        raise PipelineStateError("bind-next journal has invalid allow_remote_absent")
    branch = str(transaction["branch"])
    previous = str(transaction["previous_branch"])
    ship = str(transaction["ship"])
    base = str(transaction["base"])
    stage = str(transaction["stage"])
    branch_number = _bound_branch_number(branch)
    previous_number = _bound_branch_number(previous)
    if branch_number is None or previous_number is None:
        raise PipelineStateError("bind-next journal has invalid branch fields")
    if branch_number <= previous_number:
        raise PipelineStateError("bind-next journal target does not follow previous branch")
    if path.name != f"M{branch_number:03d}.json":
        raise PipelineStateError("bind-next journal path does not match target branch")
    if any(not re.fullmatch(r"[0-9a-f]{40}", value) for value in (ship, base)):
        raise PipelineStateError("bind-next journal has invalid ship or base SHA")
    for label, value in (("ship", ship), ("base", base)):
        resolved = _run_git(
            repo,
            "rev-parse",
            "--verify",
            f"{value}^{{commit}}",
            check=False,
        )
        if resolved.returncode != 0 or resolved.stdout.strip() != value:
            raise PipelineStateError(f"bind-next journal {label} is not an existing full SHA")
    landing = (
        landing_value
        if isinstance(landing_value, str)
        else _legacy_bind_next_landing(repo, state)
    )
    if re.fullmatch(r"[0-9a-f]{40}", landing) is None:
        raise PipelineStateError("bind-next journal has invalid landing SHA")
    resolved_landing = _run_git(
        repo,
        "rev-parse",
        "--verify",
        f"{landing}^{{commit}}",
        check=False,
    )
    if resolved_landing.returncode != 0 or resolved_landing.stdout.strip() != landing:
        raise PipelineStateError("bind-next journal landing is not an existing full SHA")
    if _common.landing_needs_proof(repo, ship, landing):
        problem = _common.landed_changes_problem(repo, ship, landing, base)
        if problem is not None:
            raise PipelineStateError(f"bind-next journal landing is not proven: {problem}")
        if _legacy_bind_next_landing(repo, state) != landing:
            raise PipelineStateError("bind-next journal landing is not the published milestone landing")
    elif (
        not _is_ancestor(repo, ship, landing)
        and _common.rebase_landing_problem(repo, ship, landing) is not None
    ):
        raise PipelineStateError("bind-next journal landing does not contain ship")
    if not _is_ancestor(repo, landing, base):
        raise PipelineStateError("bind-next journal landing is not an ancestor of base")
    if transaction["remote_default"] != f"origin/{state.default_branch}":
        raise PipelineStateError("bind-next journal has invalid remote default")
    if stage not in {"prepared", "switched", "retired"}:
        raise PipelineStateError("bind-next journal has invalid stage")

    stale_retired = False
    if stage == "retired":
        target_ref = _run_git(
            repo,
            "show-ref",
            "--verify",
            "--quiet",
            f"refs/heads/{branch}",
            check=False,
        )
        if target_ref.returncode not in {0, 1}:
            detail = (target_ref.stderr or target_ref.stdout).strip()
            raise PipelineStateError(
                f"could not check bind-next target branch {branch}: {detail}"
            )
        target_exists = target_ref.returncode == 0
        stale_retired = current not in {previous, branch} or not target_exists
    if stale_retired:
        # If the completed target is gone while the previous branch is checked
        # out, still prove that branch has not moved away from the recorded ship.
        if current == previous:
            head = _run_git(repo, "rev-parse", "HEAD").stdout.strip()
            if head != ship:
                raise PipelineStateError("bind-next previous branch is not at journal ship")
        return None

    if current not in {previous, branch}:
        raise PipelineStateError("bind-next journal does not own the current branch")
    if current == previous and stage != "prepared":
        raise PipelineStateError("bind-next journal stage conflicts with previous branch")
    head = _run_git(repo, "rev-parse", "HEAD").stdout.strip()
    if current == previous:
        if head != ship:
            raise PipelineStateError("bind-next previous branch is not at journal ship")
        if _run_git(repo, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}", check=False).returncode == 0:
            raise PipelineStateError("bind-next prepared journal collides with target branch")
    else:
        if head != base:
            raise PipelineStateError("bind-next target branch is not at journal base")
    result = _route_result(
        state,
        "resume-next-handoff",
        reason="a matching bind-next ownership journal is incomplete",
    )
    result["route"].update(
        {
            "previous_branch": previous,
            "branch": branch,
            "stage": stage,
            "ship": ship,
            "remote_default": transaction["remote_default"],
            "base": base,
            "landing": landing,
            "allow_remote_absent": allow_remote_absent,
            "journal": str(path),
            "dirty": _worktree_changes(repo),
        }
    )
    return result


def _bind_next_recovery(
    repo: Path,
    state: PipelineState,
) -> Optional[dict[str, object]]:
    journal_root = _git_path(repo, BIND_NEXT_JOURNAL_DIR)
    if not journal_root.exists() and not journal_root.is_symlink():
        return None
    if journal_root.is_symlink() or not journal_root.is_dir():
        raise PipelineStateError(f"bind-next journal root must be a real directory: {journal_root}")

    matches: list[tuple[Path, dict[str, object]]] = []
    for path in sorted(journal_root.glob("*.json")):
        transaction = _read_json(path)
        if transaction.get("schema") not in {
            LEGACY_BIND_NEXT_JOURNAL_SCHEMA,
            BIND_NEXT_JOURNAL_SCHEMA,
        }:
            raise PipelineStateError(f"bind-next journal has invalid schema: {path}")
        if transaction.get("repo") != str(repo):
            raise PipelineStateError(f"bind-next journal belongs to another worktree: {path}")
        if transaction.get("previous_branch") == state.branch:
            matches.append((path, transaction))
    if not matches:
        return None
    if state.phase != "shipped" or state.status != "done":
        if len(matches) != 1:
            raise PipelineStateError("multiple bind-next journals claim the current STATE branch")
        raise PipelineStateError("bind-next journal requires STATE shipped/done")

    current = _current_branch(repo)
    recoveries: list[dict[str, object]] = []
    for path, transaction in matches:
        recovery = _bind_next_journal_recovery(
            repo,
            state,
            path,
            transaction,
            current,
        )
        if recovery is not None:
            recoveries.append(recovery)
    if len(recoveries) > 1:
        raise PipelineStateError("multiple bind-next journals claim the current STATE branch")
    return recoveries[0] if recoveries else None


def _pending_discussion_block(repo: Path, phase: Optional[str]) -> Optional[str]:
    pending, error = _pending_answers(repo)
    if error:
        return f"pending discussion cannot be validated: {error}"
    if not pending or (phase and all(record["owner"] == f"gsd-path-{phase}" for record in pending)):
        return None
    owners = ", ".join(f"{record['answer']} ({record['owner']})" for record in pending)
    return f"pending discussion requires its owner disposition: {owners}; see {repo / '.project/discuss/ANSWERS.md'}"


def route_state(repo: Path, project_dir: str = ".project") -> dict[str, object]:
    """Route ordinary phase work only when its pending discussion owner can enter."""
    result = _route_state(repo, project_dir)
    route = result["route"]
    if project_dir == ".project" and route["action"] == "run-phase":
        recovery = _build_recovery().context(_repo_root(repo))
        if recovery and recovery["active"]:
            result["recovery"] = recovery
            if route.get("phase") == "define":
                route["mode"] = "corrections"
            elif route.get("phase") == "plan" and recovery.get("source", "build") == "build":
                route["mode"] = "build-repair"
                if recovery.get("ruling"):
                    route["repair_ruling"] = recovery["ruling"]
    if route["action"] == "run-phase" and result["state"]["archive"] is None:
        reason = _pending_discussion_block(_repo_root(repo), route.get("phase"))
        if reason:
            result["route"] = {"action": "block", "reason": reason}
            return result
    if project_dir == ".project" and (result["state"]["phase"], result["state"]["status"]) == ("ship", "blocked"):
        resolved = _repo_root(repo)
        if (route["action"] in {"run-phase", "block"} and _current_branch(resolved) == result["state"]["branch"]
                and _build_recovery().ship_correction_open(resolved, load_state(resolved)[0])):
            route["offer"] = _build_recovery().SHIP_OFFER
    return result


def _route_state(repo: Path, project_dir: str = ".project") -> dict[str, object]:
    """Return the next deterministic pipeline action for one state track."""
    resolved = _repo_root(repo)
    state, state_text, _ = load_state(resolved, project_dir)
    track = _track_root(resolved, project_dir)
    project = _track_root(resolved, ".project")
    lookahead = PurePosixPath(project_dir) == PurePosixPath(".project/next")

    if not lookahead:
        git_dir = _run_git(resolved, "rev-parse", "--git-dir", check=False)
        if git_dir.returncode == 0:
            undo = undo_transaction(resolved)
            if undo is not None:
                result = _route_result(
                    state,
                    "resume-undo",
                    reason="a journaled undo transaction is incomplete",
                )
                result["route"].update(
                    {
                        "kind": undo["kind"],
                        "expected_head": undo["expected_head"],
                        "journal": str(_git_path(resolved, UNDO_TRANSACTION_NAME)),
                    }
                )
                return result
            shipment_journal = _git_path(resolved, SHIPMENT_JOURNAL_NAME)
            if shipment_journal.exists() or shipment_journal.is_symlink():
                transaction = _read_json(shipment_journal)
                expected_keys = {
                    "schema", "repo", "archive", "event", "roadmap_before",
                    "roadmap_after", "state_before", "state_after",
                }
                if set(transaction) != expected_keys or transaction.get("schema") != SHIPMENT_SCHEMA or transaction.get("repo") != str(resolved):
                    raise PipelineStateError("shipment journal is invalid")
                result = _route_result(
                    state,
                    "resume-shipment",
                    reason="a journaled shipment metadata transaction is incomplete",
                )
                result["route"].update(
                    {"archive": transaction["archive"], "event": transaction["event"]}
                )
                return result
            checkpoint_journal = _git_path(resolved, CHECKPOINT_JOURNAL_NAME)
            if checkpoint_journal.exists() or checkpoint_journal.is_symlink():
                if __package__:
                    from . import state_checkpoint
                else:
                    import state_checkpoint
                transaction = state_checkpoint._approval_journal(
                    resolved,
                    _read_json(checkpoint_journal),
                )
                result = _route_result(
                    state,
                    "resume-checkpoint",
                    reason=("a planning draft checkpoint is incomplete" if transaction["kind"] == "plan-draft"
                            else "a journaled plan or roadmap approval is incomplete"),
                )
                result["route"].update(
                    {
                        "kind": transaction["kind"],
                        "project_dir": transaction["project_dir"],
                        "journal": str(checkpoint_journal),
                    }
                )
                return result
            promotion_journal = _git_path(
                resolved,
                "gsd-path-promote-next.json",
            )
            if promotion_journal.exists() or promotion_journal.is_symlink():
                transaction = _read_json(promotion_journal)
                required = {
                    "schema": PROMOTION_SCHEMA,
                    "repo": str(resolved),
                }
                if any(transaction.get(key) != value for key, value in required.items()):
                    raise PipelineStateError(
                        "promotion journal does not belong to this pipeline worktree"
                    )
                fields = {
                    key: transaction.get(key)
                    for key in ("milestone", "branch", "integrate")
                }
                if not all(isinstance(value, str) for value in fields.values()):
                    raise PipelineStateError("promotion journal is missing request fields")
                landing = transaction.get("landing", fields["integrate"])
                base = transaction.get("base", fields["integrate"])
                if not isinstance(landing, str) or not isinstance(base, str):
                    raise PipelineStateError("promotion journal has invalid landing or base")
                result = _route_result(
                    state,
                    "resume-promotion",
                    reason="a journaled lookahead promotion is incomplete",
                )
                fields["landing"] = landing
                fields["base"] = base
                result["route"].update(fields)
                result["route"]["journal"] = str(promotion_journal)
                return result
            bind_recovery = _bind_next_recovery(resolved, state)
            if bind_recovery is not None:
                return bind_recovery

    if not lookahead and state.branch is None:
        result = _route_result(
            state,
            "bind-initial",
            reason="active state has no router-owned branch binding",
        )
        result["route"]["branch"] = _selected_initial_branch(project, state)
        takeover = repository_takeover(resolved)
        if takeover is not None:
            result["route"].update({key: takeover[key] for key in ("mode", "offer")})
        return result

    if state.branch is not None:
        current = _current_branch(resolved)
        if current != state.branch:
            isolated_build = (
                state.phase == "build"
                and authorized_task_worktree(resolved, state.branch)
            )
            if not isolated_build:
                return _route_result(
                    state,
                    "block",
                    reason=(
                        f"current branch {current or '<detached>'} != "
                        f"STATE.branch {state.branch}"
                    ),
                )

    if state.archive is not None:
        if state.phase == "build":
            return _route_result(
                state,
                "run-phase",
                phase="build",
                mode="abandon-recovery",
                reason="STATE.archive records an interrupted abandon transaction",
            )
        if state.phase in {"ship", "shipped"}:
            return _route_result(
                state,
                "run-phase",
                phase="ship",
                mode="archive-recovery" if state.phase == "ship" else "validate-integrated",
                reason="STATE.archive records a ship transaction",
            )

    phase, status = state.phase, state.status
    extension = _terminal_program_roadmap(resolved, state, lookahead) is not None
    if phase == "inspect":
        if status == "done" and extension:
            return _route_result(
                state,
                "run-phase",
                phase="define",
                mode="program-extension",
                reason="state is inspect/done on a terminal program",
            )
        return _route_result(
            state,
            "run-phase",
            phase="define" if status == "done" else "inspect",
            mode="brownfield" if status == "done" else "normal",
            reason=f"state is {phase}/{status}",
        )
    if phase == "define" and status != "done":
        return _route_result(
            state,
            "run-phase",
            phase="define",
            mode="program-extension" if extension else None,
            reason=(
                f"state is {phase}/{status} on a terminal program"
                if extension
                else f"state is {phase}/{status}"
            ),
        )
    if phase == "define":
        lane = _intent_lane(track)
        if lane == "quick":
            return _route_result(
                state,
                "run-phase",
                phase="plan",
                mode="quick",
                reason="INTENT lane is quick",
            )
        if lane == "milestone":
            questions = _active_roadmap_has_questions(
                project,
                state.milestone if lookahead else None,
            )
            entry = "lookahead" if lookahead else "active"
            return _route_result(
                state,
                "run-phase",
                phase="research" if questions else "plan",
                mode="milestone",
                reason=(
                    f"{entry} roadmap milestone has open questions"
                    if questions
                    else f"{entry} roadmap milestone has no open questions"
                ),
            )
        if lane is None:
            charter = _optional_real_file(project / "CHARTER.md", "CHARTER.md")
            if charter is None:
                return _route_result(
                    state,
                    "block",
                    reason="define/done has neither INTENT.md nor CHARTER.md",
                )
            mode = "program"
        else:
            mode = "standard"
        return _route_result(
            state,
            "run-phase",
            phase="research",
            mode=mode,
            reason="define is done",
        )
    if phase == "research":
        return _route_result(
            state,
            "run-phase",
            phase="decide" if status == "done" else "research",
            reason=f"state is {phase}/{status}",
        )
    if phase == "decide" and status != "done":
        return _route_result(
            state,
            "run-phase",
            phase="decide",
            reason=f"state is {phase}/{status}",
        )
    if phase == "decide":
        charter = project / "CHARTER.md"
        roadmap = project / "ROADMAP.md"
        next_phase = "roadmap" if charter.is_file() and not roadmap.exists() else "plan"
        return _route_result(state, "run-phase", phase=next_phase, reason="decide is done")
    if phase == "roadmap":
        return _route_result(
            state,
            "run-phase",
            phase="define" if status == "done" else "roadmap",
            mode="milestone" if status == "done" else ("extension" if extension else "normal"),
            reason=(
                f"state is {phase}/{status} on a terminal program"
                if status != "done" and extension
                else f"state is {phase}/{status}"
            ),
        )
    if phase == "plan" and status == "blocked":
        return _route_result(
            state,
            "block",
            reason="plan is blocked; resolve the correction or user decision named by the plan gate before resuming",
        )
    if phase == "plan" and status != "done":
        return _route_result(state, "run-phase", phase="plan", reason=f"state is {phase}/{status}")
    if phase == "plan":
        if lookahead:
            return _route_result(
                state,
                "wait",
                mode="lookahead-ready",
                reason="lookahead plan is approved and waits for milestone promotion",
            )
        return _route_result(
            state,
            "run-phase",
            phase="build",
            reason="approved plan and branch binding are ready",
        )
    if phase == "build":
        if status == "blocked" and not lookahead:
            stop = _build_recovery().repair_stop(resolved, state, state_text)
            if stop:
                return _route_result(state, "block", reason=stop)
        return _route_result(
            state,
            "run-phase",
            phase="build",
            mode="transition-recovery" if status == "done" else "recovery",
            reason=f"state is {phase}/{status}",
        )
    if phase == "ship":
        if status == "blocked":
            findings = project / "review" / "PATCH-FINDINGS.md"
            if (
                findings.is_file()
                and not findings.is_symlink()
                and _valid_patch_findings(resolved)
            ):
                return _route_result(
                    state,
                    "run-phase",
                    phase="plan",
                    mode="patch",
                    reason="validated patch findings exist",
                )
            return _route_result(
                state,
                "block",
                reason="ship is blocked without valid PATCH-FINDINGS.md",
            )
        return _route_result(
            state,
            "run-phase",
            phase="ship",
            mode="final",
            reason=f"state is {phase}/{status}",
        )
    return _route_result(state, "validate-integrated", reason="state is shipped/done")


def _set_frontmatter(text: str, changes: Mapping[str, str]) -> str:
    lines = text.splitlines(keepends=True)
    closing: Optional[int] = None
    seen: set[str] = set()
    for index, line in enumerate(lines[1:], start=1):
        if line.rstrip("\r\n") == "---":
            closing = index
            break
        match = re.match(r"^([a-z_]+):", line)
        if match and match.group(1) in changes:
            key = match.group(1)
            lines[index] = f"{key}: {changes[key]}\n"
            seen.add(key)
    if closing is None:
        raise PipelineStateError("STATE.md frontmatter is not closed")
    missing = set(changes) - seen
    integration_fields = (
        "integration_default",
        "integration",
        "integration_source",
    )
    unsupported_missing = missing - set(integration_fields)
    if unsupported_missing:
        raise PipelineStateError(f"STATE.md is missing fields: {', '.join(sorted(missing))}")
    for key in integration_fields:
        if key in missing:
            lines.insert(closing, f"{key}: {changes[key]}\n")
            closing += 1
    return "".join(lines)


def _append_event(
    text: str,
    phase: str,
    event: str,
    event_date: Optional[str] = None,
    *,
    verbatim: bool = False,
) -> str:
    cleaned = event if verbatim else " ".join(event.split())
    if not cleaned or "\n" in event or "\r" in event:
        raise PipelineStateError("state event must be one non-empty line")
    if "## Log" not in text:
        raise PipelineStateError("STATE.md is missing ## Log")
    suffix = "" if text.endswith("\n") else "\n"
    timestamp = event_date or date.today().isoformat()
    try:
        date.fromisoformat(timestamp)
    except ValueError as error:
        raise PipelineStateError(f"state event date is invalid: {timestamp}") from error
    return f"{text}{suffix}- {timestamp} — {phase} — {cleaned}\n"


@contextlib.contextmanager
def _state_lock(project: Path) -> Iterator[None]:
    if fcntl is None:
        # Windows cannot flock a directory.
        with _common.directory_mutex(project):
            yield
        return
    descriptor = os.open(project, os.O_RDONLY)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)


def _atomic_write(path: Path, content: str) -> None:
    temporary = path.parent / f".{path.name}.gsd-path-tmp"
    try:
        path_status = path.lstat()
        temporary_status = temporary.lstat()
    except FileNotFoundError:
        pass
    else:
        if (
            stat.S_ISREG(path_status.st_mode)
            and stat.S_ISREG(temporary_status.st_mode)
            and path_status.st_nlink == 2
            and temporary_status.st_nlink == 2
            and os.path.samestat(path_status, temporary_status)
        ):
            temporary.unlink()
            _common.fsync_directory(path.parent)
    if temporary.exists() or temporary.is_symlink():
        raise PipelineStateError(f"atomic-write temporary path already exists: {temporary}")
    descriptor: Optional[int] = None
    try:
        descriptor = os.open(
            temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _common.O_BINARY, 0o666
        )
        with os.fdopen(descriptor, "wb") as handle:
            descriptor = None
            handle.write(content.encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
        _common.replace(temporary, path)
        _common.fsync_directory(path.parent)
    finally:
        if descriptor is not None:
            os.close(descriptor)
        if temporary.exists() or temporary.is_symlink():
            temporary.unlink()


def _validate_transition(
    before: PipelineState,
    after: PipelineState,
    event: str,
    project_dir: str,
    approval_kind: Optional[str] = None,
    allow_integration_configuration: bool = False,
) -> None:
    before_position = (before.phase, before.status)
    after_position = (after.phase, after.status)
    approval_edge = (
        before.phase in CHECKPOINT_KINDS
        and before_position == (before.phase, "active")
        and after_position == (before.phase, "done")
    )
    if approval_edge and approval_kind != before.phase:
        raise PipelineStateError(
            f"{before.phase} approval requires pipeline_state.py approve "
            f"--kind {before.phase}"
        )
    if before.phase == after.phase:
        same_phase_statuses = {
            "active": {"active", "blocked", "done"},
            "blocked": {"blocked", "active"},
            "done": {"done"},
        }
        patch_reopen = (
            before_position == ("plan", "done")
            and after_position == ("plan", "active")
            and event == "patch plan reopened"
        )
        if after.status not in same_phase_statuses[before.status] and not patch_reopen:
            raise PipelineStateError(
                f"illegal state transition: {before_position} -> {after_position}"
            )
    elif (*before_position, *after_position) not in CROSS_PHASE_TRANSITIONS:
        raise PipelineStateError(
            f"illegal state transition: {before_position} -> {after_position}"
        )

    if before.pipeline != after.pipeline or before.project != after.project:
        raise PipelineStateError("pipeline and project are immutable")
    if (
        (*before_position, *after_position)
        == ("define", "active", "roadmap", "active")
        and PurePosixPath(project_dir) != PurePosixPath(".project")
    ):
        raise PipelineStateError("roadmap re-slice is legal only on the active track")

    branch_changed = before.branch != after.branch
    initial_binding = before.branch is None and after.branch is not None
    next_binding = (
        before.phase == "shipped"
        and before.status == "done"
        and after.phase in {"define", "inspect"}
        and after.status == "active"
        and before.branch is not None
        and after.branch is not None
    )
    abandon = (
        before.phase == "build"
        and after.phase == "roadmap"
        and after.status == "active"
        and before.archive is not None
        and after.archive is None
    )
    integration_changed = (
        before.integration_default != after.integration_default
        or before.integration != after.integration
        or before.integration_source != after.integration_source
    )
    if integration_changed and not (next_binding or abandon):
        if before.phase in {"build", "ship", "shipped"}:
            raise PipelineStateError("integration mode is locked when build starts")
        if not allow_integration_configuration:
            raise PipelineStateError(
                "integration mode changes require configure-integration"
            )
    if next_binding:
        before_number = _bound_branch_number(before.branch or "")
        after_number = _bound_branch_number(after.branch or "")
        if (
            before_number is None
            or after_number is None
            or after_number <= before_number
        ):
            raise PipelineStateError(
                "next milestone requires a higher router-bound branch"
            )
        if after.integration_default != before.integration_default:
            raise PipelineStateError("next milestone must preserve integration_default")
        if after.integration != before.integration_default:
            raise PipelineStateError("next milestone must reset its integration override")
        if after.integration_source != "default":
            raise PipelineStateError("next milestone integration must use the project default")
    if abandon:
        if after.integration_default != before.integration_default:
            raise PipelineStateError("milestone abandon must preserve integration_default")
        if after.integration != before.integration_default:
            raise PipelineStateError("milestone abandon must reset its integration override")
        if after.integration_source != "default":
            raise PipelineStateError("milestone abandon integration must use the project default")
    if branch_changed and not (initial_binding or next_binding):
        raise PipelineStateError("illegal STATE.branch transition")
    if initial_binding:
        if before_position != after_position:
            raise PipelineStateError("initial branch binding cannot change phase or status")
        if event != "router bound initial milestone":
            raise PipelineStateError(
                "initial branch binding requires event: router bound initial milestone"
            )

    archive_changed = before.archive != after.archive
    next_milestone = (
        before.phase == "shipped"
        and before.status == "done"
        and after.phase in {"define", "inspect"}
        and after.status == "active"
        and before.archive is not None
        and after.archive is None
    )
    integration_abandoned = (
        before.phase == "shipped"
        and before.status == "done"
        and after_position == ("ship", "blocked")
        and before.archive is not None
        and after.archive is None
    )
    if archive_changed and not (abandon or next_milestone or integration_abandoned):
        raise PipelineStateError("illegal STATE.archive transition")

    milestone_changed = before.milestone != after.milestone
    define_approval = (
        before_position == ("define", "active")
        and after_position == ("define", "done")
        and after.milestone is not None
        and event == "milestone intent approved"
    )
    roadmap_selection = (
        before_position == ("roadmap", "active")
        and after_position == ("roadmap", "done")
        and after.milestone is not None
        and event == "program roadmap approved"
    )
    post_abandon_selection = (
        before_position == ("roadmap", "active")
        and after_position == ("inspect", "active")
        and before.milestone is None
        and after.milestone is not None
    )
    if milestone_changed and not (
        define_approval
        or roadmap_selection
        or next_milestone
        or abandon
        or post_abandon_selection
    ):
        raise PipelineStateError("illegal STATE.milestone transition")
    if (
        before_position == ("plan", "blocked")
        and after_position == ("plan", "active")
        and event != "planning resumed"
    ):
        raise PipelineStateError("plan recovery requires event: planning resumed")
    if abandon:
        expected_event = (
            f"milestone abandoned: {before.milestone}; archive: {before.archive}; "
        )
        if (
            before.milestone is None
            or after.milestone is not None
            or not event.startswith(expected_event)
            or not event.removeprefix(expected_event).startswith("ruling: ")
            or event == f"{expected_event}ruling:"
        ):
            raise PipelineStateError(
                "milestone abandon event must name its milestone, archive, and ruling"
            )

    edge_events = {
        ("plan", "done", "build", "active"): {"build started"},
        ("build", "active", "ship", "active"): {
            "build done; final review pending"
        },
        ("build", "done", "ship", "active"): {
            "build done; final review pending"
        },
        ("decide", "done", "roadmap", "active"): {"roadmap started"},
        ("define", "active", "roadmap", "active"): {
            "roadmap re-slice started",
            "program extension roadmap started",
        },
        ("define", "done", "plan", "active"): {"planning started"},
        ("decide", "done", "plan", "active"): {"planning started"},
        ("plan", "active", "define", "active"): {"plan intent corrections requested"},
        ("plan", "blocked", "define", "active"): {"plan intent corrections requested"},
        ("ship", "blocked", "plan", "active"): {"patch plan reopened"},
        ("ship", "blocked", "define", "active"): {_build_recovery().SHIP_INTENT_EVENT},
        ("define", "active", "ship", "blocked"): {_build_recovery().SHIP_DECLINED_EVENT},
        ("ship", "active", "shipped", "done"): {
            "archive preflight passed; shipment recorded",
            "archive preflight passed; shipment recorded; program complete",
        },
        ("shipped", "done", "ship", "blocked"): {"published integration abandoned"},
    }.get((*before_position, *after_position))
    if edge_events is not None and event not in edge_events:
        expected = " or ".join(sorted(edge_events))
        raise PipelineStateError(f"state transition requires event: {expected}")


def transition_state(
    repo: Path,
    expected: Mapping[str, Optional[str]],
    changes: Mapping[str, Optional[str]],
    event: str,
    project_dir: str = ".project",
    *,
    renewal: Optional[tuple[str, str]] = None,
) -> dict[str, object]:
    """Atomically apply a state change only when expected fields still match."""
    if " ".join(event.split()).startswith((
            "owner renewed plan repair:", "build recovery:", "corrected intent approved:")):
        raise PipelineStateError("recovery records are written only by the recovery helper")
    resolved = _repo_root(repo)
    project = _track_root(resolved, project_dir)
    unsupported = (set(expected) | set(changes)) - set(STATE_FIELDS)
    if unsupported:
        raise PipelineStateError(f"unsupported state fields: {', '.join(sorted(unsupported))}")
    if not changes:
        raise PipelineStateError(
            "transition requires at least one changed field; "
            "to record only a Log event, pass --set-status with the current status"
        )
    required_expected = {"phase", "status", "branch", "archive"} | set(changes)
    missing_expected = sorted(required_expected - set(expected))
    if missing_expected:
        raise PipelineStateError(
            "transition is missing expected fields: " + ", ".join(missing_expected)
        )
    with _state_lock(project):
        state, text, path = load_state(resolved, project_dir)
        before, after, rendered = _render_transition(
            state,
            text,
            expected,
            changes,
            event,
            project_dir,
        )
        if (project_dir == ".project" and state.phase == "plan"
                and _run_git(resolved, "rev-parse", "--git-dir", check=False).returncode == 0):
            pending = _git_path(resolved, CHECKPOINT_JOURNAL_NAME)
            if pending.exists() and _read_json(pending).get("kind") == "plan-draft":
                raise PipelineStateError(
                    "finish the draft with pipeline_state.py resume-checkpoint --repo <root> before changing STATE")
        target = after.branch if state.phase == "shipped" and after.phase in {"inspect", "define"} else None
        recovery_context = _build_recovery().context(
            resolved, text, next_branch=target) if project_dir == ".project" else None
        if recovery_context and recovery_context["active"]:
            if (state.milestone, state.branch, state.archive) != (after.milestone, after.branch, after.archive):
                raise PipelineStateError("build recovery must preserve milestone identity")
        if after.status != "blocked":
            reason = _pending_discussion_block(
                resolved, after.phase if after.status == "active" else None
            )
            if reason:
                raise PipelineStateError(reason)
        leaving_define = (state.phase, after.phase, after.status) == ("define", "define", "done")
        approval = None
        if project_dir == ".project" and leaving_define and recovery_context and recovery_context["active"]:
            _build_recovery().require_correction(resolved, recovery_context)
            approval = _build_recovery().record_approval(resolved, recovery_context, text, after.branch)
        elif (project_dir == ".project" and state.phase in {"define", "research", "decide", "plan", "build"}
                and after.phase in {"research", "decide", "plan", "build", "ship"} and after.status != "blocked"):
            _build_recovery().require_approved_intent(resolved)
        if leaving_define or (state.phase in {"research", "decide"} and (
            after.phase != state.phase or after.status == "done"
        )):
            if __package__:
                from . import check_handoffs
            else:
                try:
                    import check_handoffs
                except ImportError:  # pragma: no cover - package imports used by tests
                    from scripts import check_handoffs
            validator = {
                # Approved intent carries its spec-reach probe tables complete.
                "define": check_handoffs.validate_intent_probes,
                "research": check_handoffs.validate_research_artifacts,
                "decide": check_handoffs.validate_decide_artifacts,
            }[state.phase]
            try:
                validator(resolved, project_dir)
            except check_handoffs.HandoffError as error:
                raise PipelineStateError(f"{state.phase} handoff failed: {error}") from error
        if (project_dir == ".project"
                and (state.phase, state.status, after.phase, after.status)
                == ("define", "active", "roadmap", "active")
                and (finished := _terminal_program_roadmap(resolved, state, False)) is not None):
            if __package__:
                from . import check_handoffs
            else:
                try:
                    import check_handoffs
                except ImportError:  # pragma: no cover - package imports used by tests
                    from scripts import check_handoffs
            if not _read_real_file(project / "CHARTER.md", "CHARTER.md").strip():
                raise PipelineStateError("program extension requires CHARTER.md")
            base_rev, original = finished
            current = _extension_roadmap(project / "ROADMAP.md")
            matched = roadmap.shipped_integrated_prefix(original, current)
            if matched is None:
                raise PipelineStateError("program extension must preserve the finished ROADMAP.md")
            if matched[1] is not None:
                _program()._require_landing(resolved, matched[1], base_rev)
            try:
                check_handoffs.validate_charter_correction(resolved, base_rev=base_rev)
            except check_handoffs.HandoffError as error:
                raise PipelineStateError(f"charter correction failed: {error}") from error
        if (project_dir == ".project" and (state.phase, state.status) == ("plan", "done")
                and (after.phase, after.status) == ("build", "active")):
            _program().gate(resolved, "build")
            _lock_build_members(resolved)
        if ((state.phase, state.status) == ("build", "blocked")
                and (after.phase, after.status) == ("build", "active")):
            stop = _build_recovery().repair_stop(resolved, state, text)
            if stop:
                raise PipelineStateError(stop)
        recovery = None
        if (state.phase == "build" and after.phase in {"define", "plan"}) or (
                state.phase in {"plan", "ship"} and after.phase == "define"):
            if state.phase != "build" and project_dir != ".project":
                raise PipelineStateError("intent correction requires the active track")
            recovery = _build_recovery().begin(resolved, state, after, event, renewal=renewal)
        elif (state.phase, after.phase) == ("define", "ship"):
            _build_recovery().decline(resolved, recovery_context)
        if approval:
            rendered = _append_event(rendered, "define", approval)
        if recovery:
            if renewal is not None:
                _, ruling = renewal
                rendered = _append_event(
                    rendered, "plan", f"{_build_recovery().RENEWAL}{recovery['base']}: {ruling}", verbatim=True)
            rendered = _append_event(
                rendered, after.phase,
                _build_recovery().MARKER + json.dumps(recovery, sort_keys=True),
            )
        _atomic_write(path, rendered)
        if recovery and renewal is not None:
            base = recovery["base"]
            try:
                isolation_checkpoint(resolved, base, "build: renew plan repair",
                                     "Why: owner authorized one more repair", [".project/STATE.md"])
            except IsolationError as error:
                # Entry required a clean tree. Roll back only our own failed write.
                if (_run_git(resolved, "rev-parse", "HEAD").stdout.strip() == base
                        and _read_real_file(path, "STATE.md") == rendered):
                    _run_git(resolved, "restore", "--staged", "--worktree", "--", ".project/STATE.md")
                raise PipelineStateError(f"renewal checkpoint failed: {error}") from error
    return {
        "schema": STATE_SCHEMA,
        "status": "transitioned",
        "path": str(path),
        "previous": before,
        "state": after.json(),
    }


def _lock_build_members(repo: Path) -> None:
    if __package__:
        from scripts import members
    else:
        import members
    try:
        members.lock_build_members(repo)
    except members.MembersError as error:
        raise PipelineStateError(f"build start: {error}") from error


def _build_recovery():
    if __package__:
        from scripts import build_recovery
    else:
        import build_recovery
    return build_recovery


def configure_integration(
    repo: Path,
    scope: str,
    mode: str,
    project_dir: str = ".project",
) -> dict[str, object]:
    """Set the project default or current milestone integration before build."""
    if scope not in {"default", "milestone"}:
        raise PipelineStateError(f"invalid integration scope: {scope}")
    if mode not in INTEGRATION_MODES:
        raise PipelineStateError(f"invalid integration mode: {mode}")
    if scope == "default" and _is_lookahead(project_dir):
        raise PipelineStateError(
            "project integration default must be configured on the active track"
        )
    resolved = _repo_root(repo)
    project = _track_root(resolved, project_dir)
    with _state_lock(project):
        state, text, path = load_state(resolved, project_dir)
        if state.phase in {"build", "ship", "shipped"} or (
            project_dir == ".project" and _build_recovery().context(resolved, text)
        ):
            raise PipelineStateError("integration mode is locked when build starts")
        if scope == "default":
            integration = (
                mode if state.integration_source == "default" else state.integration
            )
            changes = {
                "integration_default": mode,
                "integration": integration,
                "integration_source": state.integration_source,
            }
        else:
            changes = {
                "integration_default": state.integration_default,
                "integration": mode,
                "integration_source": "milestone",
            }
        rendered = _set_frontmatter(text, changes)
        rendered = _append_event(
            rendered,
            state.phase,
            f"integration {scope} set to {mode}",
        )
        after = _state_from_text(rendered)
        _validate_state_context(after, project_dir, "STATE.md")
        _validate_transition(
            state,
            after,
            f"integration {scope} set to {mode}",
            project_dir,
            allow_integration_configuration=True,
        )
        _atomic_write(path, rendered)
    return {
        "schema": STATE_SCHEMA,
        "status": "configured",
        "path": str(path),
        "previous": state.json(),
        "state": after.json(),
    }


def _log_events(text: str) -> list[str]:
    return [line.split(" — ", 2)[-1] for line in text.splitlines()
            if line.startswith("- ") and " — " in line]


def pre_approve(repo: Path, grant: Optional[str], use: Optional[str]) -> dict[str, object]:
    """Record an owner's pre-approval grant, or record one granted gate's use."""
    resolved = _repo_root(repo)
    project = _track_root(resolved, ".project")
    with _state_lock(project):
        state, text, path = load_state(resolved)
        if grant is not None:
            kinds = grant.split(",")
            if not kinds or len(set(kinds)) != len(kinds) or not set(kinds) <= set(PRE_APPROVAL_KINDS):
                raise PipelineStateError(
                    f"pre-approval kinds must be distinct values from: {', '.join(PRE_APPROVAL_KINDS)}"
                )
            if state.milestone is not None:
                raise PipelineStateError("pre-approval is granted only before milestone intent approval")
            event = PRE_APPROVAL_MARKER + json.dumps({"kinds": kinds}, sort_keys=True)
        else:
            events = _log_events(text)
            starts = [index for index, event in enumerate(events) if event.startswith(PRE_APPROVAL_MARKER)]
            if not starts:
                raise PipelineStateError("no pre-approval grant is recorded")
            try:
                recorded = json.loads(events[starts[-1]][len(PRE_APPROVAL_MARKER):])
                kinds = recorded["kinds"]
            except (ValueError, TypeError, KeyError) as error:
                raise PipelineStateError("invalid pre-approval record") from error
            if not isinstance(kinds, list):
                raise PipelineStateError("invalid pre-approval record")
            if (_build_recovery().context(resolved, text) or {}).get("active") or (project / "review/PATCH-FINDINGS.md").exists():
                raise PipelineStateError("pre-approval never covers build recovery or patch planning")
            if use not in kinds:
                raise PipelineStateError(f"pre-approval does not grant {use}")
            # The canonical approval event, not this record, consumes the grant.
            approvals = events[starts[-1] + 1:].count("milestone intent approved")
            expected = {"intent": ("define", "active", 0), "plan": ("plan", "active", 1)}[use]
            if (state.phase, state.status, approvals) != expected or (
                (state.milestone is None) != (use == "intent")
            ):
                raise PipelineStateError(f"pre-approval for {use} is used or out of scope")
            event = f"pre-authorized approval: {use}"
        rendered = _append_event(text, state.phase, event)
        _atomic_write(path, rendered)
    return {"schema": STATE_SCHEMA, "status": "recorded", "event": event, "state": state.json()}


def _shipment_roadmap(text: str, state: PipelineState, archive: str) -> str:
    if state.milestone is None or state.branch is None:
        raise PipelineStateError("shipment state must name milestone and branch")
    sections = _roadmap_sections(text)
    if state.milestone not in sections:
        raise PipelineStateError("ROADMAP.md is missing the shipped milestone")
    milestone_id, start, end = sections[state.milestone]
    number = _bound_branch_number(state.branch)
    match = ARCHIVE_RE.fullmatch(archive)
    if match is None or number != int(match.group(1)) or milestone_id != f"M{number:03d}":
        raise PipelineStateError("shipment branch, archive, and roadmap milestone differ")
    lines = text.splitlines(keepends=True)
    _replace_roadmap_field(lines, start, end, "Status", {"active", "shipped"}, "shipped")
    _replace_roadmap_field(lines, start, end, "Archive", {NULL, archive}, archive)
    return "".join(lines)


def record_shipment(repo: Path, archive: str, event: str) -> dict[str, object]:
    """Journal and atomically replace ROADMAP and STATE shipment metadata."""
    resolved = _repo_root(repo)
    project = _track_root(resolved, ".project")
    _program().gate(resolved, "ship")
    journal_path = _git_path(resolved, SHIPMENT_JOURNAL_NAME)
    with _state_lock(project):
        state, state_text, state_path = load_state(resolved)
        roadmap_path = project / "ROADMAP.md"
        charter_path = project / "CHARTER.md"
        if charter_path.is_symlink() or (
            charter_path.exists() and not charter_path.is_file()
        ):
            raise PipelineStateError("CHARTER.md must be a real file")
        if roadmap_path.is_symlink() or (
            roadmap_path.exists() and not roadmap_path.is_file()
        ):
            raise PipelineStateError("ROADMAP.md must be a real file")
        program = charter_path.is_file()
        if program and not roadmap_path.is_file():
            raise PipelineStateError("program shipment requires ROADMAP.md")
        if program or roadmap_path.is_file():
            roadmap_text: Optional[str] = _read_real_file(roadmap_path, "ROADMAP.md")
            target_roadmap: Optional[str] = _shipment_roadmap(roadmap_text, state, archive)
        else:
            roadmap_text = target_roadmap = None
        journal: Optional[dict[str, object]] = None
        event_date: Optional[str] = None
        if journal_path.exists() or journal_path.is_symlink():
            journal = _read_json(journal_path)
            # Reuse the journaled event date so a next-day resume still matches.
            recorded = re.match(
                r"- (\S+) — ",
                str(journal.get("state_after", "")).rstrip("\n").rsplit("\n", 1)[-1],
            )
            event_date = recorded.group(1) if recorded else None
        if (state.phase, state.status) == ("ship", "active"):
            _, after, target_state = _render_transition(
                state,
                state_text,
                {
                    "phase": "ship",
                    "status": "active",
                    "branch": state.branch,
                    "archive": archive,
                },
                {"phase": "shipped", "status": "done"},
                event,
                ".project",
                event_date,
            )
        elif (state.phase, state.status) == ("shipped", "done"):
            if " ".join(event.split()) not in {
                "archive preflight passed; shipment recorded",
                "archive preflight passed; shipment recorded; program complete",
            }:
                raise PipelineStateError("shipment recovery has an invalid event")
            after, target_state = state, state_text
        else:
            raise PipelineStateError("shipment requires ship/active or shipped/done")
        request = {
            "schema": SHIPMENT_SCHEMA,
            "repo": str(resolved),
            "archive": archive,
            "event": " ".join(event.split()),
        }
        if journal is not None:
            expected_keys = {
                *request,
                "roadmap_before",
                "roadmap_after",
                "state_before",
                "state_after",
            }
            if set(journal) != expected_keys or any(
                journal.get(key) != value for key, value in request.items()
            ):
                raise PipelineStateError("shipment journal does not match request")
            state_after = journal.get("state_after")
            roadmap_after = journal.get("roadmap_after")
            if (
                not isinstance(state_after, str)
                or state_after != target_state
                or roadmap_after != target_roadmap
            ):
                raise PipelineStateError("shipment journal target does not match derived metadata")
        else:
            journal = {
                **request,
                "roadmap_before": roadmap_text,
                "roadmap_after": target_roadmap,
                "state_before": state_text,
                "state_after": target_state,
            }
            _write_json(journal_path, journal)
        targets = [(state_path, "state_before", "state_after")]
        if target_roadmap is not None:
            targets.insert(0, (roadmap_path, "roadmap_before", "roadmap_after"))
        for path, before_key, after_key in targets:
            current = _read_real_file(path, path.name)
            desired = journal.get(after_key)
            if not isinstance(desired, str) or current not in {journal.get(before_key), desired}:
                raise PipelineStateError(f"shipment metadata drifted: {path.name}")
            if current != desired:
                _atomic_write(path, desired)
        journal_path.unlink()
    return {"schema": SHIPMENT_SCHEMA, "status": "recorded", "archive": archive, "state": after.json()}


def _render_transition(
    state: PipelineState,
    text: str,
    expected: Mapping[str, Optional[str]],
    changes: Mapping[str, Optional[str]],
    event: str,
    project_dir: str,
    event_date: Optional[str] = None,
    approval_kind: Optional[str] = None,
) -> tuple[dict[str, Optional[str]], PipelineState, str]:
    before = state.json()
    mismatches = {
        key: {"expected": value, "actual": before[key]}
        for key, value in expected.items()
        if before[key] != value
    }
    if mismatches:
        raise PipelineStateError(
            f"expected state does not match: {json.dumps(mismatches, sort_keys=True)}"
        )
    effective_changes = dict(changes)
    next_binding = (
        state.phase == "shipped"
        and state.status == "done"
        and effective_changes.get("phase", state.phase) in {"define", "inspect"}
        and effective_changes.get("status", state.status) == "active"
        and state.branch is not None
        and effective_changes.get("branch", state.branch) is not None
    )
    if next_binding:
        effective_changes["integration_default"] = state.integration_default
        effective_changes["integration"] = state.integration_default
        effective_changes["integration_source"] = "default"
    abandon = (
        state.phase == "build"
        and effective_changes.get("phase", state.phase) == "roadmap"
        and effective_changes.get("status", state.status) == "active"
        and state.archive is not None
        and effective_changes.get("archive", state.archive) is None
    )
    if abandon:
        effective_changes["integration_default"] = state.integration_default
        effective_changes["integration"] = state.integration_default
        effective_changes["integration_source"] = "default"
    rendered = _set_frontmatter(
        text,
        {
            key: NULL if value is None else value
            for key, value in effective_changes.items()
        },
    )
    next_phase = effective_changes.get("phase", state.phase)
    if not isinstance(next_phase, str):
        raise PipelineStateError("phase cannot be null")
    normalized_event = " ".join(event.split())
    rendered = _append_event(rendered, next_phase, normalized_event, event_date)
    after = _state_from_text(rendered)
    _validate_state_context(after, project_dir, "STATE.md")
    _validate_transition(
        state,
        after,
        normalized_event,
        project_dir,
        approval_kind,
    )
    return before, after, rendered


def _roadmap_sections(text: str) -> dict[str, tuple[str, int, int]]:
    try:
        return roadmap.strict_sections(text)
    except roadmap.RoadmapError as error:
        raise PipelineStateError(str(error)) from error

def _replace_roadmap_field(
    lines: list[str], start: int, end: int, field: str, expected: set[str], value: str,
) -> None:
    try:
        return roadmap.replace_field(lines, start, end, field, expected, value)
    except roadmap.RoadmapError as error:
        raise PipelineStateError(str(error)) from error

def _git_path(repo: Path, name: str) -> Path:
    # Git knows the private admin directory of a linked worktree. Never
    # resolve the journal itself: a later unlink must still address this name.
    directory = Path(_run_git(repo, "rev-parse", "--absolute-git-dir").stdout.strip())
    path = directory / name
    if any(os.path.lexists(p) and _is_link_like(p.lstat()) for p in (repo / ".git", directory, path)):
        raise PipelineStateError(f"transaction journal path must not use links or junctions: {path}")
    return path


def _plain_bytes(path: Path, label: str, limit: Optional[int] = None) -> bytes:
    try:
        initial = path.lstat()
        if not stat.S_ISREG(initial.st_mode) or _is_link_like(initial) or initial.st_nlink != 1:
            raise PipelineStateError(f"{label} must be a plain file: {path}")
        flags = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        with open(path, "rb", opener=lambda name, mode: os.open(name, mode | flags)) as stream:
            if not os.path.samestat(initial, os.fstat(stream.fileno())):
                raise PipelineStateError(f"{label} changed while opening: {path}")
            data = stream.read() if limit is None else stream.read(limit + 1)
    except OSError as error:
        raise PipelineStateError(f"cannot read {label}: {error}") from error
    if limit is not None and len(data) > limit:
        raise PipelineStateError(f"{label} exceeds {limit} bytes")
    return data


def _read_json(path: Path) -> dict[str, object]:
    try:
        value = json.loads(_plain_bytes(path, "transaction journal").decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as error:
        raise PipelineStateError(f"transaction journal is unreadable: {path}: {error}") from error
    if not isinstance(value, dict):
        raise PipelineStateError(f"transaction journal must contain an object: {path}")
    return value


def _write_json(path: Path, value: Mapping[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write(path, json.dumps(value, indent=2, sort_keys=True) + "\n")


def _commit_message(subject: str, body_fields: Mapping[str, str]) -> str:
    body = "\n".join(f"{key}: {value}" for key, value in body_fields.items())
    return f"{subject}\n\n{body}\n"


def _validate_next_layout(next_root: Path, state: PipelineState) -> None:
    phase_index = LOOKAHEAD_PHASES.index(state.phase)
    for path in next_root.rglob("*"):
        # POSIX form: a WindowsPath never equals the PurePosixPath layout below.
        relative = PurePosixPath(path.relative_to(next_root).as_posix())
        if path.is_symlink():
            raise PipelineStateError(f"lookahead artifacts must not be symlinks: {path}")
        if path.is_dir():
            if (
                relative.parent != PurePosixPath(".")
                or path.name not in PROMOTION_TRACKS
            ):
                raise PipelineStateError(f"lookahead has unowned directory: {path}")
            continue
        if not path.is_file():
            raise PipelineStateError(f"lookahead has unsafe artifact: {path}")
        if _common.is_ignored_junk(path):
            continue
        artifact = relative.as_posix()
        required_phase = LOOKAHEAD_FIXED_ARTIFACTS.get(artifact)
        if required_phase is None and LOOKAHEAD_EVIDENCE_RE.fullmatch(artifact):
            required_phase = "research"
        if (
            required_phase is None
            and relative.parent == PurePosixPath("tasks")
            and TASK_FILE_RE.fullmatch(path.name)
        ):
            required_phase = "plan"
        if (
            required_phase is None
            or LOOKAHEAD_PHASES.index(required_phase) > phase_index
        ):
            raise PipelineStateError(
                f"lookahead has artifact not owned by {state.phase}: {path}"
            )


def _worktree_changes(repo: Path) -> list[str]:
    commands = (
        ("diff", "--name-only", "-z"),
        ("diff", "--cached", "--name-only", "-z"),
        ("ls-files", "--others", "--exclude-standard", "-z"),
    )
    return sorted(
        {
            path
            for arguments in commands
            for path in _run_git(repo, *arguments).stdout.split("\0")
            if path
        }
    )


def _state_template() -> Path:
    here = Path(__file__).resolve()
    for candidate in (
        here.parents[2] / "gsd-path" / "templates" / "state.md",
        here.parents[1] / "skills" / "gsd-path" / "templates" / "state.md",
    ):
        if candidate.is_file() and not candidate.is_symlink():
            return candidate
    raise PipelineStateError("cannot find the state template")


def _detect_project():
    # Imported here so loading this module does not pin detect_project to the
    # process before a selected runtime reloads the scripts package.
    if __package__:
        from . import detect_project
    else:
        try:
            import detect_project
        except ModuleNotFoundError:  # pragma: no cover - package imports used by tests
            from scripts import detect_project
    return detect_project


def _require_owned(repo: Path) -> str:
    detect_project = _detect_project()
    try:
        payload = detect_project.classify(repo)
    except detect_project.DetectError as error:
        raise PipelineStateError(str(error)) from error
    verdict = str(payload.get("verdict"))
    if verdict != "owned":
        raise PipelineStateError(f"project classifier verdict is {verdict}, not owned")
    return verdict


def _lookahead_state_text(
    active_text: str,
    active: PipelineState,
    milestone: str,
    template: str,
) -> str:
    if "<slug>" not in template:
        raise PipelineStateError("state template missing slug placeholder")
    text = template.replace("<slug>", active.project)
    replacements = (
        (r"(?m)^milestone: null\b.*$", f"milestone: {milestone}"),
        (r"(?m)^phase: define\b", "phase: inspect"),
        (r"(?m)^integration_default: direct\b", f"integration_default: {active.integration_default}"),
        (r"(?m)^integration: direct\b", f"integration: {active.integration_default}"),
    )
    for pattern, replacement in replacements:
        text, count = re.subn(pattern, replacement, text, count=1)
        if count != 1:
            raise PipelineStateError("state template is missing a required line")
    active_fields = _parse_frontmatter(active_text, "STATE.md")
    if "default_branch" in active_fields:
        text, count = re.subn(
            r"(?m)^default_branch: main\b.*$",
            f"default_branch: {active.default_branch}",
            text,
            count=1,
        )
    else:
        text, count = re.subn(r"(?m)^default_branch: main\b.*\n", "", text, count=1)
    if count != 1:
        raise PipelineStateError("state template missing default_branch: main line")
    stamp = (
        f"{date.today().isoformat()} — inspect — "
        f"lookahead track accepted for {milestone}"
    )
    if "YYYY-MM-DD — <phase> — project initialized" not in text:
        raise PipelineStateError("state template missing the initial log line")
    text = text.replace("YYYY-MM-DD — <phase> — project initialized", stamp, 1)
    if "<slug>" in text or "YYYY-MM-DD" in text or "<phase>" in text:
        raise PipelineStateError("state template placeholder remains")
    opened = _state_from_text(text, "lookahead STATE.md")
    _validate_state_context(opened, ".project/next", "lookahead STATE.md")
    if (
        opened.project != active.project
        or opened.milestone != milestone
        or opened.phase != "inspect"
        or opened.status != "active"
        or opened.branch is not None
        or opened.archive is not None
        or opened.integration_default != active.integration_default
        or opened.integration != active.integration_default
        or opened.integration_source != "default"
    ):
        raise PipelineStateError("lookahead STATE.md does not match the accepted milestone")
    return text


def _program():
    if __package__:
        from . import program
    else:
        import program
    return program


def open_lookahead(
    repo: Path,
    milestone: str,
    template: Optional[Path] = None,
) -> dict[str, object]:
    """Create `.project/next/STATE.md` for the selected lookahead milestone."""
    if not SLUG_RE.fullmatch(milestone):
        raise PipelineStateError(f"lookahead milestone must be a slug: {milestone}")
    resolved = _repo_root(repo)
    _require_owned(resolved)
    _program().gate(resolved, "opening lookahead")
    active, active_text, _ = load_state(resolved)
    if (active.phase, active.status) != ("build", "active"):
        raise PipelineStateError("lookahead opens only while the active track is build/active")
    if active.milestone is None:
        raise PipelineStateError("active STATE.md does not name a milestone")
    roadmap_path = resolved / ".project" / "ROADMAP.md"
    roadmap_text = _read_real_file(roadmap_path, "ROADMAP.md")
    try:
        selected = roadmap.select_lookahead(roadmap_text, active.milestone)
    except roadmap.RoadmapError as error:
        raise PipelineStateError(f"lookahead selection failed: {error}") from error
    if selected.get("status") != "selected" or selected.get("milestone") != milestone:
        found = selected.get("milestone") or selected.get("status")
        raise PipelineStateError(
            f"lookahead milestone {milestone} is not the next eligible milestone {found}"
        )
    template_path = template if template is not None else _state_template()
    if template_path.is_symlink() or not template_path.is_file():
        raise PipelineStateError(f"state template must be a real file: {template_path}")
    try:
        raw = template_path.read_text(encoding="utf-8")
    except OSError as error:
        raise PipelineStateError(f"cannot read state template: {error}") from error
    rendered = _lookahead_state_text(active_text, active, milestone, raw)

    def reclassify() -> str:
        return _require_owned(resolved)

    detect_project = _detect_project()
    try:
        detect_project.publish_lookahead_state(resolved, rendered, reclassify)
    except detect_project.DetectError as error:
        raise PipelineStateError(str(error)) from error
    opened, _, path = load_state(resolved, ".project/next")
    if opened.milestone != milestone:
        raise PipelineStateError("lookahead STATE.md does not match the accepted milestone")
    return {
        "schema": STATE_SCHEMA,
        "status": "opened",
        "path": str(path),
        "state": opened.json(),
        "milestone": milestone,
    }


def _field_arguments(parser: argparse.ArgumentParser, prefix: str) -> None:
    for field in STATE_FIELDS:
        parser.add_argument(f"--{prefix}-{field}", dest=f"{prefix}_{field}")


def _specified_fields(arguments: argparse.Namespace, prefix: str) -> dict[str, Optional[str]]:
    values: dict[str, Optional[str]] = {}
    for field in STATE_FIELDS:
        value = getattr(arguments, f"{prefix}_{field}")
        if value is not None:
            values[field] = None if value == NULL else value
    return values


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    for command in ("validate", "route", "status", "prepare-build-recovery"):
        subparser = subparsers.add_parser(command)
        subparser.add_argument("--repo", required=True, type=Path)
        subparser.add_argument("--project-dir", default=".project")
    factory = subparsers.add_parser("factory-snapshot")
    factory.add_argument("--repo", required=True, type=Path)
    factory.add_argument("--project-dir", default=".project")
    extension = subparsers.add_parser("program-extension")
    extension.add_argument("--repo", required=True, type=Path)
    transition = subparsers.add_parser("transition")
    renewal = subparsers.add_parser("renew-repair", help="record the owner's ruling for one more plan repair")
    renewal.add_argument("--repo", required=True, type=Path)
    renewal.add_argument("--expected-head", required=True, help="full blocked commit shown to the owner")
    words = renewal.add_mutually_exclusive_group(required=True)
    words.add_argument("--ruling", help="owner's exact reply authorizing this repair")
    words.add_argument("--ruling-file", type=Path, help="UTF-8 file containing the owner's exact reply")
    transition.add_argument("--repo", required=True, type=Path)
    transition.add_argument("--project-dir", default=".project")
    transition.add_argument("--event", required=True)
    _field_arguments(transition, "expect")
    _field_arguments(transition, "set")
    approve = subparsers.add_parser("approve")
    approve.add_argument("--repo", required=True, type=Path)
    approve.add_argument("--kind", required=True, choices=CHECKPOINT_KINDS)
    approve.add_argument("--expected-head")
    approve.add_argument("--project-dir", default=".project")
    approve.add_argument("--milestone")
    approve.add_argument("--defer-checkpoint", action="store_true")
    approve.add_argument("--patch", action="store_true")
    resume = subparsers.add_parser("resume-checkpoint")
    resume.add_argument("--repo", required=True, type=Path)
    program = subparsers.add_parser("program")
    program.add_argument("operation", choices=("open", "list", "sync", "finish", "propose"))
    program.add_argument("--repo", type=Path, required=True)
    program.add_argument("--milestone")
    program.add_argument("--checkout", type=Path)
    program.add_argument("--brief", type=Path)
    program.add_argument("--landing")
    program.add_argument("--template", type=Path)
    lookahead = subparsers.add_parser("open-lookahead")
    lookahead.add_argument("--repo", required=True, type=Path)
    lookahead.add_argument("--milestone", required=True)
    lookahead.add_argument("--template", type=Path)
    promote = subparsers.add_parser("promote-next")
    promote.add_argument("--repo", required=True, type=Path)
    promote.add_argument("--milestone", required=True)
    promote.add_argument("--branch", required=True)
    promote.add_argument("--integrate")
    promote.add_argument("--base")
    promote.add_argument("--landing")
    configure = subparsers.add_parser("configure-integration")
    configure.add_argument("--repo", required=True, type=Path)
    configure.add_argument("--project-dir", default=".project")
    configure.add_argument("--scope", required=True, choices=("default", "milestone"))
    configure.add_argument("--mode", required=True, choices=INTEGRATION_MODES)
    pre = subparsers.add_parser("pre-approve")
    pre.add_argument("--repo", required=True, type=Path)
    pre_mode = pre.add_mutually_exclusive_group(required=True)
    pre_mode.add_argument("--grant")
    pre_mode.add_argument("--use", choices=PRE_APPROVAL_KINDS)
    shipment = subparsers.add_parser("record-shipment")
    shipment.add_argument("--repo", required=True, type=Path)
    shipment.add_argument("--archive", required=True)
    shipment.add_argument("--event", required=True)
    return parser.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)
    if args.command in {"approve", "resume-checkpoint"}:
        if __package__:
            from . import state_checkpoint
        else:
            import state_checkpoint
    elif args.command == "promote-next":
        if __package__:
            from . import state_promote
        else:
            import state_promote
    try:
        if args.command == "validate":
            result = validate_state(args.repo, args.project_dir)
        elif args.command == "route":
            result = route_state(args.repo, args.project_dir)
        elif args.command == "status":
            result = status_state(args.repo, args.project_dir)
        elif args.command == "factory-snapshot":
            if __package__:
                from . import factory_status
            else:
                import factory_status
            result = factory_status.snapshot(args.repo, args.project_dir)
        elif args.command == "program-extension":
            result = program_extension_status(args.repo)
        elif args.command == "prepare-build-recovery":
            if args.project_dir != ".project":
                raise PipelineStateError("build recovery requires the active track")
            result = _build_recovery().prepare(args.repo)
        elif args.command == "renew-repair":
            current, _, _ = load_state(args.repo)
            ruling = args.ruling
            if args.ruling_file is not None:
                try:
                    raw = _plain_bytes(args.ruling_file, "--ruling-file", 64 * 1024)
                    ruling = raw.decode("utf-8-sig").removesuffix("\n").removesuffix("\r")
                except UnicodeError as error:
                    raise PipelineStateError(f"cannot read --ruling-file: {error}") from error
            result = transition_state(
                args.repo, {"phase": "build", "status": "blocked", "branch": current.branch, "archive": None},
                {"phase": "plan", "status": "active"}, _build_recovery().EVENTS["plan"],
                renewal=(args.expected_head, ruling))
        elif args.command == "transition":
            result = transition_state(
                args.repo,
                _specified_fields(args, "expect"),
                _specified_fields(args, "set"),
                args.event,
                args.project_dir,
            )
        elif args.command == "approve" and (args.defer_checkpoint or args.patch):
            if args.defer_checkpoint and args.expected_head is not None:
                raise PipelineStateError(
                    "--expected-head is not accepted with --defer-checkpoint"
                )
            result = state_checkpoint.defer_approval(
                args.repo,
                args.kind,
                args.project_dir,
                args.milestone,
                args.patch,
            )
            if args.expected_head is not None:
                result["expected_head_accepted"] = args.expected_head
        elif args.command == "approve":
            if args.expected_head is None:
                raise PipelineStateError(
                    "approve requires --expected-head unless --defer-checkpoint or --patch"
                )
            result = state_checkpoint.checkpoint_approval(
                args.repo,
                args.kind,
                args.expected_head,
                args.project_dir,
                args.milestone,
            )
        elif args.command == "resume-checkpoint":
            result = state_checkpoint.resume_checkpoint(args.repo)
        elif args.command == "program":
            try:
                result = _program().run(args)
            except (OSError, ValueError, KeyError, roadmap.RoadmapError, _program().Error) as error:
                raise PipelineStateError(str(error)) from error
        elif args.command == "open-lookahead":
            result = open_lookahead(args.repo, args.milestone, args.template)
        elif args.command == "promote-next":
            if args.integrate is not None and (
                args.base is not None or args.landing is not None
            ):
                raise PipelineStateError(
                    "promote-next cannot combine --integrate with --base or --landing"
                )
            base = args.integrate if args.integrate is not None else args.base
            landing = (
                args.integrate
                if args.integrate is not None
                else args.landing or base
            )
            if base is None:
                raise PipelineStateError(
                    "promote-next requires --base or legacy --integrate"
                )
            result = state_promote.promote_next(
                args.repo,
                args.milestone,
                args.branch,
                base,
                landing,
            )
        elif args.command == "pre-approve":
            result = pre_approve(args.repo, args.grant, args.use)
        elif args.command == "record-shipment":
            result = record_shipment(args.repo, args.archive, args.event)
        elif args.command == "configure-integration":
            result = configure_integration(
                args.repo,
                args.scope,
                args.mode,
                args.project_dir,
            )
        else:  # pragma: no cover - argparse rejects unknown commands
            raise PipelineStateError(f"unknown command: {args.command}")
    except PipelineStateError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
