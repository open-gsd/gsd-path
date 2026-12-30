#!/usr/bin/env python3
# gsd-path project runtime
"""Checkpoint plan and roadmap approvals and classify plan drift for pipeline_state."""

from __future__ import annotations

import sys

# Runtime helpers must not modify their immutable installation.
sys.dont_write_bytecode = True

import hashlib
import json
import os
import re
from datetime import date
from pathlib import Path, PurePosixPath
from typing import Mapping, Optional, Sequence

if __package__:
    from . import isolation
    from .isolation import (IsolationError, checkpoint as isolation_checkpoint, PROJECT_ENTRIES,
                            uncommitted_paths, _is_link_like)
else:
    try:
        import isolation
        from isolation import (IsolationError, checkpoint as isolation_checkpoint, PROJECT_ENTRIES,
                               uncommitted_paths, _is_link_like)
    except ModuleNotFoundError as error:  # pragma: no cover - package imports used by tests
        if error.name != "isolation":
            raise
        from scripts import isolation
        from scripts.isolation import (IsolationError, checkpoint as isolation_checkpoint, PROJECT_ENTRIES,
                                       uncommitted_paths, _is_link_like)


if __package__:
    from . import roadmap
else:
    import roadmap

if __package__:
    from .archive_milestone import ArchiveError, require_plan_panel_evidence
else:
    try:
        from archive_milestone import ArchiveError, require_plan_panel_evidence
    except ImportError:  # pragma: no cover - package imports used by tests
        from scripts.archive_milestone import ArchiveError, require_plan_panel_evidence

if __package__:  # imported as scripts.state_checkpoint
    from . import pipeline_state
    from .pipeline_state import (
        CHECKPOINT_JOURNAL_NAME,
        CHECKPOINT_KINDS,
        CHECKPOINT_SCHEMA,
        PLAN_APPROVAL_SUBJECT,
        PROMOTION_TRACKS,
        SLUG_RE,
        TASK_FILE_RE,
        TASK_ID_RE,
        ApprovedTaskContract,
        PipelineState,
        PipelineStateError,
    )
else:  # standalone script or sibling import
    import pipeline_state
    from pipeline_state import (
        CHECKPOINT_JOURNAL_NAME,
        CHECKPOINT_KINDS,
        CHECKPOINT_SCHEMA,
        PLAN_APPROVAL_SUBJECT,
        PROMOTION_TRACKS,
        SLUG_RE,
        TASK_FILE_RE,
        TASK_ID_RE,
        ApprovedTaskContract,
        PipelineState,
        PipelineStateError,
    )


def _sha256(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def _is_junk_file(path: Path) -> bool:
    # Drift digests skip OS junk by name: Finder rewrites it whatever its ignore status.
    return path.name in pipeline_state._common.OS_JUNK_NAMES and path.is_file() and not path.is_symlink()


def _tree_digest(path: Path, excluded: Sequence[str] = ()) -> str:
    if path.is_symlink() or not path.is_dir():
        raise PipelineStateError(f"promotion path must be a real directory: {path}")
    digest = hashlib.sha256()
    for child in sorted(path.rglob("*")):
        if child.is_symlink():
            raise PipelineStateError(f"promotion path contains a symlink: {child}")
        relative = child.relative_to(path).as_posix()
        if PurePosixPath(relative).parts[0] in excluded or _is_junk_file(child):
            continue
        if child.is_dir():
            digest.update(f"d\0{relative}\0".encode())
        elif child.is_file():
            digest.update(f"f\0{relative}\0".encode())
            digest.update(child.read_bytes())
        else:
            raise PipelineStateError(f"promotion path is not a file or directory: {child}")
    return digest.hexdigest()


def _checkpoint_artifact_digest(project: Path, mutable_paths: set[str]) -> str:
    """Hash approval artifacts except helper-owned metadata and OS junk."""
    digest = hashlib.sha256()
    for child in sorted(project.rglob("*")):
        if child.is_symlink():
            raise PipelineStateError(f"checkpoint path contains a symlink: {child}")
        relative = child.relative_to(project).as_posix()
        # Finder can rewrite OS junk during approval; it must not cause artifact drift.
        if (relative in mutable_paths or relative.split("/", 1)[0] not in PROJECT_ENTRIES
                or _is_junk_file(child)):
            continue
        if child.is_dir():
            digest.update(f"d\0{relative}\0".encode())
        elif child.is_file():
            digest.update(f"f\0{relative}\0".encode())
            digest.update(child.read_bytes())
        else:
            raise PipelineStateError(f"checkpoint path is not a file or directory: {child}")
    return digest.hexdigest()


def _activate_roadmap_milestone(text: str, milestone: str) -> str:
    try:
        return roadmap.activate_milestone(text, milestone)
    except roadmap.RoadmapError as error:
        raise PipelineStateError(str(error)) from error

def _check_extension(repo, state_text, candidate, selected, kind):
    try:
        pipeline_state._program().validate_proposal(
            repo, pipeline_state._state_from_text(state_text), state_text=state_text,
            candidate=candidate, selected=selected, reslice=kind == "roadmap-reslice",
        )
    except roadmap.RoadmapError as error:
        raise PipelineStateError(str(error)) from error


def _approval_details(
    kind: str,
    state: PipelineState,
    selected_milestone: Optional[str],
) -> tuple[dict[str, Optional[str]], str, str, str]:
    if kind == "roadmap-reslice":
        if state.status != "active" or state.archive is not None:
            raise PipelineStateError("roadmap re-slice requires active, unarchived state")
        if state.phase in {"inspect", "define"} and selected_milestone == state.milestone and state.milestone:
            changes = {}
            event = "program roadmap re-slice approved"
        elif state.phase == "roadmap" and state.milestone is None and selected_milestone and SLUG_RE.fullmatch(selected_milestone):
            changes = {"phase": "inspect", "milestone": selected_milestone}
            event = "roadmap approved after abandoned milestone"
        else:
            raise PipelineStateError("roadmap re-slice must preserve the active milestone or select after abandon")
        return changes, event, "roadmap: program roadmap approved", "Why: approved roadmap checkpoint"
    if kind == "plan":
        if selected_milestone is not None:
            raise PipelineStateError("plan approval does not accept a selected milestone")
        if (state.phase, state.status) != ("plan", "active"):
            raise PipelineStateError("plan approval requires STATE plan/active")
        return (
            {"status": "done"},
            "plan approved",
            "plan: build plan approved",
            "Why: approved plan checkpoint\n"
            f"Milestone: {state.milestone or 'none'}",
        )
    if kind == "roadmap":
        if (state.phase, state.status) != ("roadmap", "active"):
            raise PipelineStateError("roadmap approval requires STATE roadmap/active")
        if selected_milestone is None or not SLUG_RE.fullmatch(selected_milestone):
            raise PipelineStateError("roadmap approval requires a selected milestone slug")
        return (
            {"status": "done", "milestone": selected_milestone},
            "program roadmap approved",
            "roadmap: program roadmap approved",
            "Why: approved roadmap checkpoint",
        )
    raise PipelineStateError(f"unsupported approval kind: {kind}")


def _reslice_roadmap(
    repo: Path, before: str, candidate: str, state: PipelineState, state_text: str, selected: str,
) -> str:
    # Define may amend its active entry until intent approval. A return to
    # define after that approval always leaves an active recovery record.
    amend_active = state.phase == "define" and not (
        pipeline_state._build_recovery().context(repo, state_text) or {}
    ).get("active")
    try:
        return roadmap.reslice(before, candidate, state.phase, selected, amend_active)
    except roadmap.RoadmapError as error:
        raise PipelineStateError(str(error)) from error

def _checkpoint_request_fields(
    kind: str,
    project_dir: str,
    selected_milestone: Optional[str],
    expected_head: str,
) -> dict[str, object]:
    return {
        "kind": kind,
        "project_dir": project_dir,
        "selected_milestone": selected_milestone,
        "expected_head": expected_head,
    }


def _checkpoint_file(repo: Path, relative: str, label: str) -> Path:
    path_value = PurePosixPath(relative)
    if (
        path_value.is_absolute()
        or ".." in path_value.parts
        or not path_value.parts
        or path_value.parts[0] != ".project"
    ):
        raise PipelineStateError(f"checkpoint {label} path is invalid: {relative}")
    path = repo.joinpath(*path_value.parts)
    if path.is_symlink() or not path.is_file():
        raise PipelineStateError(f"checkpoint {label} must be a real file: {path}")
    return path


_DRAFT_PATHS = (
    ".project/STATE.md", ".project/intent", ".project/research",
    ".project/plan/PLAN.md", ".project/tasks", ".project/review/PLAN-PANEL.md",
    ".project/review/PLAN-PANEL.skipped.json",
)
_RESUME_HINT = ". Restore the original artifacts and run pipeline_state.py resume-checkpoint --repo <root>"


_DRAFT_SUBJECT = "build: checkpoint planning draft"
_DRAFT_BODY = "Why: preserve the unapproved plan before intent correction"


def check_draft_links(repo: Path) -> None:
    """Check each component before descending, including Windows junctions."""
    stack = [repo / ".project"]
    while stack:
        path = stack.pop()
        if _is_link_like(path.lstat()):
            raise PipelineStateError(f"planning draft contains a link or junction: {path.relative_to(repo)}")
        if path.is_dir():
            stack.extend(path.iterdir())


def _draft_path(path: str) -> bool:
    return any(path == allowed or path.startswith(allowed + "/") for allowed in _DRAFT_PATHS)


def _commit_draft(repo: Path, head: str, paths: set[str], subject: str = _DRAFT_SUBJECT,
                  body: str = _DRAFT_BODY) -> str:
    """Check the staged Git modes, including replacements made during add."""
    git = pipeline_state._run_git
    isolation.require_bound(repo)
    if subject == _DRAFT_SUBJECT and isolation._committed_ship_active(repo):
        raise PipelineStateError("cannot checkpoint a draft during ship")
    git(repo, "read-tree", head)
    isolation._stage_paths(repo, "-A", paths)
    raw = git(repo, "diff", "--cached", "--raw", "--no-renames", "-z", head).stdout.split("\0")
    if any(entry.split()[1] not in {"100644", "100755", "000000"} for entry in raw[:-1:2]):
        raise PipelineStateError("draft index contains a link or submodule")
    if set(raw[1::2]) != paths or isolation.current_sha(repo) != head:
        raise PipelineStateError("draft paths or HEAD changed during staging")
    pipeline_state._build_recovery().check_draft_log(repo, git(repo, "show", ":.project/STATE.md").stdout)
    git(repo, "commit", "-q", "-m", subject, "-m", body)
    return isolation.current_sha(repo)


def checkpoint_draft(repo: Path, head: str) -> str:
    """Git commits the draft atomically. STATE remains at Plan until entry succeeds."""
    try:
        paths = uncommitted_paths(repo)
    except IsolationError as error:
        raise PipelineStateError(str(error)) from error
    # A second correction may still have the exact reviews moved by prepare.
    moved = set()
    helper = pipeline_state._build_recovery()
    recovery = helper.context(repo)
    if recovery and recovery["active"]:
        backup = helper.review_backup(repo, recovery)
        for name in helper.validate_review_backup(repo, recovery, backup):
            moved.add((backup / name).relative_to(repo).as_posix())
            original = Path(".project/review") / name
            if not (repo / original).exists():
                moved.add(original.as_posix())
    for path in sorted(paths):
        if path in moved:
            continue
        if not _draft_path(path):
            if path.startswith(".project/discuss/") or path in {
                ".project/REPOSITORY.md", ".project/MEMBERS.md", ".project/config.json", ".project/LESSONS.md"
            }:
                raise PipelineStateError(
                    f"unexpected path in planning draft: {path}. Use isolation.py checkpoint "
                    "for project bookkeeping before retrying the correction")
            raise PipelineStateError(f"unexpected path in planning draft: {path}")
        if not (repo / path).is_file():
            raise PipelineStateError(f"planning draft cannot remove a tracked file: {path}")
    return _checkpoint_paths(repo, head, paths, _DRAFT_SUBJECT, _DRAFT_BODY)


# What a blocked final review leaves uncommitted, and the drafts of corrections that the owner declined.
_BLOCKED_SHIP_PATH = re.compile(
    r"\.project/(?:STATE\.md|review/(?:FINAL|PATCH-FINDINGS|final-gap-[1-9]\d*)\.md"
    r"|build/(?:verify-ledger\.jsonl|rebase-adoption\.json)|discuss/.+"
    r"|plan/build-recovery-[0-9a-f]{40}/declined-intent-\d+\.md)")


def checkpoint_blocked_ship(repo: Path, head: str) -> str:
    """Commit the blocked final review before its intent is corrected, so that no evidence is lost."""
    try:
        paths = uncommitted_paths(repo)
    except IsolationError as error:
        raise PipelineStateError(str(error)) from error
    unexpected = sorted(path for path in paths if not _BLOCKED_SHIP_PATH.fullmatch(path))
    if unexpected:
        raise PipelineStateError("unexpected path beside the blocked final review: " + ", ".join(unexpected))
    return _checkpoint_paths(repo, head, paths, "build: checkpoint blocked final review",
                             "Why: preserve the blocked review before intent correction")


def require_plain_index(repo: Path) -> None:
    """Refuse staged content that is neither committed nor in the file on disk: a checkpoint would lose it."""
    git = pipeline_state._run_git
    staged = set(git(repo, "diff", "--cached", "--no-renames", "--name-only", "-z").stdout.split("\0")) - {""}
    index: dict[str, str] = {}
    for entry in filter(None, git(repo, "ls-files", "-s", "-z").stdout.split("\0")):
        fields, path = entry.split("\t", 1)
        index[path] = fields.split()[1] if fields.split()[2] == "0" else ""
    differs = []
    for path in sorted(staged):
        file = repo / path
        disk = git(repo, "hash-object", "--", path).stdout.strip() if file.is_file() and not file.is_symlink() else None
        if index.get(path) != disk:
            differs.append(path)
    if differs:
        raise PipelineStateError(
            "the staged version differs from the file on disk, so stage or unstage it first: " + ", ".join(differs))


def _checkpoint_paths(repo: Path, head: str, paths: set[str], subject: str, body: str) -> str:
    require_plain_index(repo)
    index = pipeline_state._run_git(repo, "write-tree").stdout.strip()
    try:
        commit = _commit_draft(repo, head, paths, subject, body)
    except (IsolationError, PipelineStateError) as error:
        if pipeline_state._run_git(repo, "rev-parse", "HEAD").stdout.strip() == head:
            pipeline_state._run_git(repo, "read-tree", index)
        raise PipelineStateError(f"draft checkpoint failed: {error}. Retry the transition") from error
    if pipeline_state._worktree_changes(repo) or commit != pipeline_state._run_git(repo, "rev-parse", "HEAD").stdout.strip():
        raise PipelineStateError("draft changed during checkpoint. Retry the transition")
    return commit


def _approval_journal(repo: Path, journal: Mapping[str, object]) -> dict[str, object]:
    if journal.get("kind") == "plan-draft":
        # Older helpers saved the pre-hook digest. A formatter or a later
        # edit can legitimately change it, so verify ownership, not old bytes.
        state, _, _ = pipeline_state.load_state(repo)
        if (journal.get("schema") != CHECKPOINT_SCHEMA or journal.get("repo") != str(repo)
                or journal.get("project_dir") != ".project" or state.phase != "plan"
                or journal.get("branch") != state.branch or state.branch != pipeline_state._current_branch(repo)
                or not re.fullmatch("[0-9a-f]{40}", str(journal.get("expected_head")))):
            raise PipelineStateError("invalid legacy planning draft journal")
        return dict(journal)
    expected_keys = {
        "schema",
        "repo",
        "kind",
        "project_dir",
        "selected_milestone",
        "expected_head",
        "event",
        "event_date",
        "subject",
        "body",
        "artifact_digest",
        "state_path",
        "state_before",
        "state_after",
        "roadmap_path",
        "roadmap_before",
        "roadmap_after",
    }
    if journal.get("kind") == "roadmap-reslice":
        expected_keys.add("baseline_before")
        if not isinstance(journal.get("baseline_before"), str):
            raise PipelineStateError("checkpoint journal has an invalid re-slice baseline")
    if "recovery_reviews" in journal:
        expected_keys.add("recovery_reviews")
        if journal.get("kind") != "plan" or not isinstance(journal["recovery_reviews"], dict):
            raise PipelineStateError("checkpoint journal has an invalid recovery review report")
    if set(journal) != expected_keys:
        raise PipelineStateError("checkpoint journal has invalid fields")
    if journal.get("schema") != CHECKPOINT_SCHEMA or journal.get("repo") != str(repo):
        raise PipelineStateError("checkpoint journal does not belong to this worktree")
    string_fields = (
        "kind",
        "project_dir",
        "expected_head",
        "event",
        "event_date",
        "subject",
        "body",
        "artifact_digest",
        "state_path",
        "state_before",
        "state_after",
    )
    if any(not isinstance(journal.get(field), str) for field in string_fields):
        raise PipelineStateError("checkpoint journal has invalid string fields")
    if journal["kind"] not in CHECKPOINT_KINDS:
        raise PipelineStateError("checkpoint journal has invalid approval kind")
    if journal["project_dir"] not in {".project", ".project/next"}:
        raise PipelineStateError("checkpoint journal has invalid project directory")
    selected = journal["selected_milestone"]
    if selected is not None and not isinstance(selected, str):
        raise PipelineStateError("checkpoint journal has invalid selected milestone")
    roadmap_values = (
        journal["roadmap_path"],
        journal["roadmap_before"],
        journal["roadmap_after"],
    )
    if any(value is not None and not isinstance(value, str) for value in roadmap_values):
        raise PipelineStateError("checkpoint journal has invalid roadmap fields")

    expected_head = str(journal["expected_head"])
    resolved_head = pipeline_state._run_git(
        repo,
        "rev-parse",
        "--verify",
        f"{expected_head}^{{commit}}",
    ).stdout.strip()
    if resolved_head != expected_head:
        raise PipelineStateError("checkpoint journal expected-head is not an exact commit SHA")

    project_dir = str(journal["project_dir"])
    expected_state_path = f"{project_dir}/STATE.md"
    if journal["state_path"] != expected_state_path:
        raise PipelineStateError("checkpoint journal has an invalid STATE path")
    before = pipeline_state._state_from_text(str(journal["state_before"]), "checkpoint before STATE.md")
    changes, event, subject, body = _approval_details(
        str(journal["kind"]),
        before,
        selected if isinstance(selected, str) else None,
    )
    expected = {
        "phase": before.phase,
        "status": before.status,
        "milestone": before.milestone,
        "branch": before.branch,
        "archive": before.archive,
    }
    _, after, rendered = pipeline_state._render_transition(
        before,
        str(journal["state_before"]),
        expected,
        changes,
        event,
        project_dir,
        str(journal["event_date"]),
        str(journal["kind"]),
    )
    if (
        journal["event"] != event
        or journal["subject"] != subject
        or journal["body"] != body
        or journal["state_after"] != rendered
    ):
        raise PipelineStateError("checkpoint journal approval contract is invalid")
    if journal["kind"] in {"roadmap", "roadmap-reslice"}:
        if project_dir != ".project":
            raise PipelineStateError("roadmap approval is legal only on the active track")
        if journal["roadmap_path"] != ".project/ROADMAP.md":
            raise PipelineStateError("checkpoint journal has an invalid ROADMAP path")
        expected_roadmap = _reslice_roadmap(
            repo, str(journal["baseline_before"]), str(journal["roadmap_before"]), before,
            str(journal["state_before"]), str(selected),
        ) if journal["kind"] == "roadmap-reslice" else _activate_roadmap_milestone(
            str(journal["roadmap_before"]),
            str(selected),
        )
        if journal["roadmap_after"] != expected_roadmap:
            raise PipelineStateError("checkpoint journal has an invalid ROADMAP result")
    elif any(value is not None for value in roadmap_values):
        raise PipelineStateError("plan checkpoint journal unexpectedly owns ROADMAP.md")
    pipeline_state._validate_state_context(after, project_dir, "checkpoint after STATE.md")
    return dict(journal)


def _remove_checkpoint_temporary(path: Path) -> None:
    temporary = path.parent / f".{path.name}.gsd-path-tmp"
    if temporary.is_symlink():
        raise PipelineStateError(f"checkpoint temporary path is a symlink: {temporary}")
    if temporary.exists():
        if not temporary.is_file():
            raise PipelineStateError(f"checkpoint temporary path is invalid: {temporary}")
        temporary.unlink()


def _converge_checkpoint_file(path: Path, before: str, after: str, label: str) -> None:
    _remove_checkpoint_temporary(path)
    current = pipeline_state._extension_roadmap(path) if label == "ROADMAP.md" else pipeline_state._read_real_file(path, label)
    if current not in {before, after}:
        raise PipelineStateError(f"{label} drifted during checkpoint recovery" + _RESUME_HINT)
    if current != after:
        pipeline_state._atomic_write(path, after)


def _unlink_checkpoint_journal(path: Path) -> None:
    path.unlink()
    pipeline_state._common.fsync_directory(path.parent)


def _resume_checkpoint_locked(
    repo: Path,
    project: Path,
    journal_path: Path,
    journal: Mapping[str, object],
) -> dict[str, object]:
    transaction = _approval_journal(repo, journal)
    if transaction["kind"] == "plan-draft":
        # Only retire a legacy journal. Never stage the user's newer edits.
        parent = str(transaction["expected_head"])
        head = pipeline_state._run_git(repo, "rev-parse", "HEAD").stdout.strip()
        if head != parent:
            message = pipeline_state._run_git(repo, "show", "-s", "--format=%P%n%s%n%b", head).stdout.strip()
            paths = pipeline_state._run_git(
                repo, "diff", "--no-renames", "--name-only", "-z", parent, head).stdout.split("\0")[:-1]
            if (message != f"{parent}\n{_DRAFT_SUBJECT}\n{_DRAFT_BODY}"
                    or not paths or not all(map(_draft_path, paths))):
                raise PipelineStateError("primary HEAD differs from the expected draft checkpoint")
        _unlink_checkpoint_journal(journal_path)
        return {"schema": CHECKPOINT_SCHEMA, "kind": "plan-draft",
                "status": "retry" if head == parent else "checkpointed", "commit": head}
    state_path = _checkpoint_file(repo, str(transaction["state_path"]), "STATE.md")
    mutable = {state_path.relative_to(project).as_posix()}
    baseline = project / "ROADMAP.before-reslice.md" if transaction["kind"] == "roadmap-reslice" else None
    if baseline is not None:
        mutable.add(baseline.name)
        if baseline.exists() or baseline.is_symlink():
            if pipeline_state._read_real_file(baseline, "re-slice baseline") != transaction["baseline_before"]:
                raise PipelineStateError("re-slice baseline drifted during checkpoint recovery" + _RESUME_HINT)
    roadmap_path: Optional[Path] = None
    if transaction["roadmap_path"] is not None:
        roadmap_path = _checkpoint_file(
            repo,
            str(transaction["roadmap_path"]),
            "ROADMAP.md",
        )
        mutable.add(roadmap_path.relative_to(project).as_posix())
    _remove_checkpoint_temporary(state_path)
    if roadmap_path is not None:
        _remove_checkpoint_temporary(roadmap_path)
    if _checkpoint_artifact_digest(project, mutable) != transaction["artifact_digest"]:
        raise PipelineStateError("approval artifacts drifted after checkpoint preparation" + _RESUME_HINT)
    outside = [path for path in pipeline_state._worktree_changes(repo) if not path.startswith(".project/")]
    if outside:
        raise PipelineStateError(
            "checkpoint found changes outside .project: " + ", ".join(outside)
        )

    head = pipeline_state._run_git(repo, "rev-parse", "HEAD").stdout.strip()
    expected_head = str(transaction["expected_head"])
    if head == expected_head:
        if roadmap_path is not None:
            _check_extension(
                repo, str(transaction["state_before"]), str(transaction["roadmap_before"]),
                str(transaction["selected_milestone"]),
                str(transaction["kind"]),
            )
        _converge_checkpoint_file(
            state_path,
            str(transaction["state_before"]),
            str(transaction["state_after"]),
            "STATE.md",
        )
        if roadmap_path is not None:
            _converge_checkpoint_file(
                roadmap_path,
                str(transaction["roadmap_before"]),
                str(transaction["roadmap_after"]),
                "ROADMAP.md",
            )
    else:
        if pipeline_state._worktree_changes(repo):
            raise PipelineStateError("completed checkpoint has worktree drift")
        if pipeline_state._read_real_file(state_path, "STATE.md") != transaction["state_after"]:
            raise PipelineStateError("completed checkpoint has the wrong STATE.md")
        if roadmap_path is not None and (
            pipeline_state._extension_roadmap(roadmap_path)
            != transaction["roadmap_after"]
        ):
            raise PipelineStateError("completed checkpoint has the wrong ROADMAP.md")

    try:
        if baseline is not None and baseline.exists():
            baseline.unlink()
        committed = isolation_checkpoint(
            repo,
            expected_head,
            str(transaction["subject"]),
            str(transaction["body"]),
            [".project"],
        )
    except IsolationError as error:
        if baseline is not None and pipeline_state._run_git(repo, "rev-parse", "HEAD").stdout.strip() == expected_head:
            pipeline_state._atomic_write(baseline, str(transaction["baseline_before"]))
        raise PipelineStateError(f"approval checkpoint failed: {error}") from error
    if committed.get("commit") != pipeline_state._run_git(repo, "rev-parse", "HEAD").stdout.strip():
        raise PipelineStateError("approval checkpoint returned the wrong commit")
    _unlink_checkpoint_journal(journal_path)
    state = pipeline_state._state_from_text(str(transaction["state_after"]))
    approved: dict[str, object] = {
        "schema": CHECKPOINT_SCHEMA,
        "status": "approved",
        "kind": transaction["kind"],
        "project_dir": transaction["project_dir"],
        "commit": committed["commit"],
        "paths": committed.get("paths"),
        "state": state.json(),
    }
    if "recovery_reviews" in transaction:
        approved["recovery_reviews"] = transaction["recovery_reviews"]
    return approved


def _require_plan_panel(repo: Path, project_dir: str) -> None:
    """The archive panel rule, run at plan approval (#565).

    A plan approval that has no PLAN.md yet (pre-Git deferral) has no
    review_panel line to enforce. A symlink is still rejected.
    """
    track = pipeline_state._track_root(repo, project_dir)
    plan_path = track / "plan" / "PLAN.md"
    if not plan_path.exists() and not plan_path.is_symlink():
        return
    plan_text = pipeline_state._read_real_file(plan_path, "PLAN.md")
    try:
        require_plan_panel_evidence(
            plan_text,
            track / "review" / "PLAN-PANEL.md",
            track / "review" / "PLAN-PANEL.skipped.json",
        )
    except ArchiveError as error:
        raise PipelineStateError(str(error)) from error


def _validate_plan_briefs(repo: Path, kind: str, project_dir: str) -> None:
    if kind != "plan":
        return
    if project_dir == ".project":
        pipeline_state._build_recovery().validate_plan(repo)
    head = pipeline_state._run_git(repo, "rev-parse", "--verify", "HEAD", check=False)
    if head.returncode != 0:
        # Pre-Git approval defers base-dependent checks to build.
        return
    if project_dir == ".project":
        # Unsupported .project entries must surface at approval, before build,
        # where removing them is cheapest (#466). Like the checkpoint, judge
        # each git-visible entry by whether it still exists in the worktree.
        project = repo / ".project"
        unsupported = sorted(
            name
            for name in pipeline_state._common.git_visible_entries(project) - PROJECT_ENTRIES
            if (project / name).exists() or (project / name).is_symlink()
        )
        if unsupported:
            raise PipelineStateError(
                "unsupported .project artifacts: " + ", ".join(unsupported)
                + "; remove or relocate them before approving the plan"
            )
    if __package__:
        from .check_task_briefs import BriefError, _member_bases, plan_validation_bases, validate_task_briefs
    else:
        try:
            from check_task_briefs import BriefError, _member_bases, plan_validation_bases, validate_task_briefs
        except ModuleNotFoundError as error:  # pragma: no cover - package imports
            if error.name != "check_task_briefs":
                raise
            from scripts.check_task_briefs import BriefError, _member_bases, plan_validation_bases, validate_task_briefs
    if __package__:
        from . import check_handoffs
    else:
        try:
            import check_handoffs
        except ModuleNotFoundError as error:
            if error.name != "check_handoffs":
                raise
            from scripts import check_handoffs
    try:
        member_base = _member_bases(repo)
        tasks, dependency_files, landed_bases = plan_validation_bases(
            repo, project_dir, member_base, initial=True
        )
        validate_task_briefs(
            repo, head.stdout.strip(), f"{project_dir}/tasks",
            dependency_files=dependency_files, landed_bases=landed_bases,
            member_base=member_base,
        )
        if project_dir == ".project/next":
            # Promotion checks lookahead member tasks from the bases their briefs were checked at.
            named = {
                str(check_handoffs._strict_frontmatter(text, task_id).get("repo"))
                for task_id, text in tasks.items()
                if check_handoffs._strict_frontmatter(text, task_id).get("repo")
                and check_handoffs._task_scalar(text, task_id, "status") != "done"
            }
            if named:
                bases = {name: member_base(name)[1] for name in sorted(named)}
                milestone = pipeline_state.load_state(repo, project_dir)[0].milestone
                path = _lookahead_member_bases_path(repo, str(milestone))
                path.parent.mkdir(parents=True, exist_ok=True)
                pipeline_state._common.atomic_write(path, json.dumps(
                    {"schema": LOOKAHEAD_MEMBER_BASES_SCHEMA, "milestone": milestone, "bases": bases},
                    indent=2, sort_keys=True) + "\n")
    except (BriefError, check_handoffs.HandoffError) as error:
        raise PipelineStateError(f"task brief validation failed: {error}") from error


LOOKAHEAD_MEMBER_BASES_SCHEMA = "gsd-path/lookahead-member-bases/v1"


def _lookahead_member_bases_path(repo: Path, milestone: str) -> Path:
    common = pipeline_state._run_git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir").stdout.strip()
    return Path(common) / "gsd-path" / "lookahead-member-bases" / f"{milestone}.json"


def _lookahead_member_bases(repo: Path, milestone: str) -> Optional[dict]:
    path = _lookahead_member_bases_path(repo, milestone)
    if not path.is_file():
        return None
    value = json.loads(path.read_text(encoding="utf-8"))
    if value.get("schema") != LOOKAHEAD_MEMBER_BASES_SCHEMA or value.get("milestone") != milestone:
        return None
    return value.get("bases")


def _shipped_member_merges(repo: Path, landing: str) -> dict:
    """Member merges named by the ship commit the integration landing merged."""
    if __package__:
        from .pipeline_git import ship_member_rows
    else:
        from pipeline_git import ship_member_rows
    ship = pipeline_state._run_git(repo, "rev-parse", "--verify", "--quiet", f"{landing}^2", check=False)
    if ship.returncode != 0:
        return {}
    message = pipeline_state._run_git(repo, "show", "-s", "--format=%B", ship.stdout.strip()).stdout
    return {row["name"]: row["merge"] for row in ship_member_rows(message)}


def checkpoint_approval(
    repo: Path,
    kind: str,
    expected_head: str,
    project_dir: str = ".project",
    selected_milestone: Optional[str] = None,
) -> dict[str, object]:
    """Approve plan or roadmap metadata and commit it as one resumable transaction."""
    resolved = pipeline_state._repo_root(repo)
    if project_dir not in {".project", ".project/next"}:
        raise PipelineStateError("approval project-dir must be .project or .project/next")
    project = pipeline_state._track_root(resolved, ".project")
    journal_path = pipeline_state._git_path(resolved, CHECKPOINT_JOURNAL_NAME)
    request = _checkpoint_request_fields(
        kind,
        project_dir,
        selected_milestone,
        expected_head,
    )
    with pipeline_state._state_lock(project):
        if journal_path.exists() or journal_path.is_symlink():
            transaction = _approval_journal(resolved, pipeline_state._read_json(journal_path))
            mismatches = {
                key: {"expected": value, "actual": transaction.get(key)}
                for key, value in request.items()
                if transaction.get(key) != value
            }
            if mismatches:
                raise PipelineStateError(
                    "checkpoint journal does not match request: "
                    + json.dumps(mismatches, sort_keys=True)
                )
            return _resume_checkpoint_locked(resolved, project, journal_path, transaction)

        resolved_head = pipeline_state._run_git(
            resolved,
            "rev-parse",
            "--verify",
            f"{expected_head}^{{commit}}",
        ).stdout.strip()
        if resolved_head != expected_head:
            raise PipelineStateError(
                "expected-head must be an exact full commit SHA; "
                "resolve a ref or a short SHA with git rev-parse first"
            )
        if pipeline_state._run_git(resolved, "rev-parse", "HEAD").stdout.strip() != expected_head:
            raise PipelineStateError("approval must start at expected-head")
        active_state, _, _ = pipeline_state.load_state(resolved)
        if active_state.branch is None or pipeline_state._current_branch(resolved) != active_state.branch:
            raise PipelineStateError("approval requires the active bound branch")
        outside = [path for path in pipeline_state._worktree_changes(resolved) if not path.startswith(".project/")]
        if outside:
            raise PipelineStateError(
                "checkpoint found changes outside .project: " + ", ".join(outside)
            )

        state, state_before, state_path = pipeline_state.load_state(resolved, project_dir)
        changes, event, subject, body = _approval_details(kind, state, selected_milestone)
        _validate_plan_briefs(resolved, kind, project_dir)
        recovery_reviews = None
        if kind == "plan" and project_dir == ".project":
            recovery_reviews = pipeline_state._build_recovery().restore_unchanged_reviews(resolved)
        if kind == "plan":
            _require_plan_panel(resolved, project_dir)
        expected = {
            "phase": state.phase,
            "status": state.status,
            "milestone": state.milestone,
            "branch": state.branch,
            "archive": state.archive,
        }
        event_date = date.today().isoformat()
        _, _, state_after = pipeline_state._render_transition(
            state,
            state_before,
            expected,
            changes,
            event,
            project_dir,
            event_date,
            kind,
        )
        roadmap_path: Optional[Path] = None
        roadmap_before: Optional[str] = None
        roadmap_after: Optional[str] = None
        baseline_before = None
        if kind in {"roadmap", "roadmap-reslice"}:
            if project_dir != ".project":
                raise PipelineStateError("roadmap approval is legal only on the active track")
            assert selected_milestone is not None
            roadmap_path = project / "ROADMAP.md"
            roadmap_before = pipeline_state._extension_roadmap(roadmap_path)
            if kind == "roadmap-reslice":
                baseline_before = pipeline_state._read_real_file(project / "ROADMAP.before-reslice.md", "re-slice baseline")
            roadmap_after = _reslice_roadmap(
                resolved, baseline_before, roadmap_before, state, state_before, selected_milestone,
            ) if kind == "roadmap-reslice" else _activate_roadmap_milestone(
                roadmap_before,
                selected_milestone,
            )
            _check_extension(resolved, state_before, roadmap_before, selected_milestone, kind)

        state_relative = state_path.relative_to(project).as_posix()
        mutable = {state_relative}
        if roadmap_path is not None:
            mutable.add(roadmap_path.relative_to(project).as_posix())
        if baseline_before is not None:
            mutable.add("ROADMAP.before-reslice.md")
        journal: dict[str, object] = {
            "schema": CHECKPOINT_SCHEMA,
            "repo": str(resolved),
            **request,
            "event": event,
            "event_date": event_date,
            "subject": subject,
            "body": body,
            "artifact_digest": _checkpoint_artifact_digest(project, mutable),
            "state_path": f".project/{state_relative}",
            "state_before": state_before,
            "state_after": state_after,
            "roadmap_path": ".project/ROADMAP.md" if roadmap_path is not None else None,
            "roadmap_before": roadmap_before,
            "roadmap_after": roadmap_after,
        }
        if baseline_before is not None:
            journal["baseline_before"] = baseline_before
        if recovery_reviews is not None:
            journal["recovery_reviews"] = recovery_reviews
        pipeline_state._write_json(journal_path, journal)
        return _resume_checkpoint_locked(resolved, project, journal_path, journal)


def _checkpoint_deferral_error(repo: Path, kind: str, patch: bool) -> Optional[str]:
    """Return why a deferred approval is illegal, or None when it is allowed."""
    if patch:
        return None if kind == "plan" else "--patch applies only to --kind plan"
    if pipeline_state._run_git(repo, "rev-parse", "--verify", "HEAD", check=False).returncode != 0:
        return None
    binding = repo / ".project" / "REPOSITORY.md"
    if binding.is_file() and not binding.is_symlink():
        kinds = [
            line.removeprefix("Kind:").strip()
            for line in binding.read_text(encoding="utf-8").splitlines()
            if line.startswith("Kind:")
        ]
        if kinds == ["new-github"]:
            return None
    return (
        "checkpoint deferral requires no Git HEAD, a Kind: new-github "
        "REPOSITORY.md, or --patch; run: pipeline_state.py approve "
        f"--kind {kind} --expected-head <full HEAD>"
    )


def defer_approval(
    repo: Path,
    kind: str,
    project_dir: str = ".project",
    selected_milestone: Optional[str] = None,
    patch: bool = False,
) -> dict[str, object]:
    """Approve plan or roadmap metadata without a checkpoint commit.

    Legal only before Git exists, during a new-repository transaction, or for
    a patch plan; the next build transition commit owns the artifacts.
    """
    resolved = pipeline_state._repo_root(repo)
    if project_dir not in {".project", ".project/next"}:
        raise PipelineStateError("approval project-dir must be .project or .project/next")
    error = _checkpoint_deferral_error(resolved, kind, patch)
    if error:
        raise PipelineStateError(error)
    project = pipeline_state._track_root(resolved, ".project")
    with pipeline_state._state_lock(project):
        state, state_before, state_path = pipeline_state.load_state(resolved, project_dir)
        changes, event, _, _ = _approval_details(kind, state, selected_milestone)
        if project_dir == ".project":
            recovery = pipeline_state._build_recovery().context(resolved, state_before)
            if recovery and recovery["active"]:
                raise PipelineStateError("build recovery requires a plan checkpoint")
        _validate_plan_briefs(resolved, kind, project_dir)
        if kind == "plan":
            _require_plan_panel(resolved, project_dir)
        if patch:
            event = "patch plan approved"
        expected = {
            "phase": state.phase,
            "status": state.status,
            "milestone": state.milestone,
            "branch": state.branch,
            "archive": state.archive,
        }
        _, after, state_after = pipeline_state._render_transition(
            state,
            state_before,
            expected,
            changes,
            event,
            project_dir,
            approval_kind=kind,
        )
        baseline = None
        if kind in {"roadmap", "roadmap-reslice"}:
            if project_dir != ".project":
                raise PipelineStateError("roadmap approval is legal only on the active track")
            assert selected_milestone is not None
            roadmap_path = project / "ROADMAP.md"
            roadmap_before = pipeline_state._extension_roadmap(roadmap_path)
            if kind == "roadmap-reslice":
                baseline = project / "ROADMAP.before-reslice.md"
                roadmap_after = _reslice_roadmap(
                    resolved, pipeline_state._read_real_file(baseline, "re-slice baseline"),
                    roadmap_before, state, state_before, selected_milestone,
                )
            else:
                roadmap_after = _activate_roadmap_milestone(roadmap_before, selected_milestone)
            _check_extension(resolved, state_before, roadmap_before, selected_milestone, kind)
            pipeline_state._atomic_write(roadmap_path, roadmap_after)
        pipeline_state._atomic_write(state_path, state_after)
        if baseline is not None:
            baseline.unlink()
    return {
        "schema": CHECKPOINT_SCHEMA,
        "status": "approved",
        "kind": kind,
        "project_dir": project_dir,
        "commit": None,
        "deferred": True,
        "state": after.json(),
    }


def resume_checkpoint(repo: Path) -> dict[str, object]:
    """Resume the single journaled plan or roadmap approval transaction."""
    resolved = pipeline_state._repo_root(repo)
    project = pipeline_state._track_root(resolved, ".project")
    journal_path = pipeline_state._git_path(resolved, CHECKPOINT_JOURNAL_NAME)
    with pipeline_state._state_lock(project):
        if not journal_path.exists() and not journal_path.is_symlink():
            raise PipelineStateError("no approval checkpoint journal exists")
        return _resume_checkpoint_locked(
            resolved,
            project,
            journal_path,
            pipeline_state._read_json(journal_path),
        )


def _task_files(text: str, label: str) -> tuple[str, list[str]]:
    lines = text.splitlines()
    if not lines or lines[0] != "---":
        raise PipelineStateError(f"{label} is missing YAML frontmatter")
    task_id = ""
    files: list[str] = []
    closing: Optional[int] = None
    for index, line in enumerate(lines[1:], start=1):
        if line == "---":
            closing = index
            break
        id_match = re.fullmatch(r"id:\s*([^#\s]+)(?:\s+#.*)?", line)
        if id_match:
            if task_id:
                raise PipelineStateError(f"{label} repeats task id")
            task_id = id_match.group(1).strip("\"'")
        files_match = re.fullmatch(r"files:\s*(.*?)(?:\s+#.*)?", line)
        if files_match is None:
            continue
        inline = re.fullmatch(r"\[(.*)\]", files_match.group(1).strip())
        if inline:
            files = [
                value.strip().strip("\"'")
                for value in inline.group(1).split(",")
                if value.strip()
            ]
            continue
        cursor = index + 1
        while cursor < len(lines):
            item = re.match(r"^\s+-\s+(.+?)(?:\s+#.*)?$", lines[cursor])
            if item is None:
                break
            files.append(item.group(1).strip().strip("\"'"))
            cursor += 1
    if closing is None:
        raise PipelineStateError(f"{label} frontmatter is not closed")
    if not TASK_ID_RE.fullmatch(task_id):
        raise PipelineStateError(f"{label} has invalid task id: {task_id}")
    if not files:
        raise PipelineStateError(f"{label} has no declared files")
    return task_id, files


def _approval_checkpoint(
    repo: Path,
    state: PipelineState,
    revision: str = "HEAD",
) -> Optional[str]:
    parents = pipeline_state._run_git(repo, "show", "-s", "--format=%P", revision).stdout.split()
    if len(parents) != 2:
        return None
    base, ship = parents
    if pipeline_state._run_git(
        repo,
        "merge-base",
        "--is-ancestor",
        base,
        ship,
        check=False,
    ).returncode != 0:
        return None
    commits = pipeline_state._run_git(
        repo,
        "rev-list",
        "--first-parent",
        ship,
        f"^{base}",
    ).stdout.splitlines()
    candidates = []
    for commit in commits:
        raw = pipeline_state._run_git(repo, "cat-file", "commit", commit).stdout
        if "\n\n" not in raw:
            continue
        message = raw.split("\n\n", 1)[1]
        expected_message = pipeline_state._commit_message(
            PLAN_APPROVAL_SUBJECT,
            {
                "Why": "approved plan checkpoint",
                "Milestone": state.milestone or "none",
            },
        )
        if message != expected_message:
            continue
        shown = pipeline_state._run_git(
            repo,
            "show",
            f"{commit}:.project/next/STATE.md",
            check=False,
        )
        if shown.returncode != 0:
            continue
        try:
            candidate = pipeline_state._state_from_text(shown.stdout, "checkpoint next/STATE.md")
        except PipelineStateError:
            continue
        if (
            candidate.project == state.project
            and candidate.milestone == state.milestone
            and candidate.phase == "plan"
            and candidate.status == "done"
            and candidate.branch is None
            and candidate.archive is None
        ):
            pipeline_state._validate_state_context(
                candidate,
                ".project/next",
                "checkpoint next/STATE.md",
            )
            _validate_approval_track(repo, commit)
            candidates.append(commit)
    if len(candidates) > 1:
        raise PipelineStateError(
            "current milestone attempt has multiple matching plan approval checkpoints"
        )
    return candidates[0] if candidates else None


def _validate_approval_track(repo: Path, checkpoint: str) -> None:
    prefix = ".project/next"
    entries = [
        line
        for line in pipeline_state._run_git(
            repo,
            "ls-tree",
            "-r",
            checkpoint,
            "--",
            prefix,
        ).stdout.splitlines()
        if line
    ]
    paths = []
    for entry in entries:
        metadata, path = entry.split("\t", 1)
        mode, object_type, _ = metadata.split()
        if object_type != "blob" or mode not in {"100644", "100755"}:
            raise PipelineStateError(
                f"approval checkpoint has unsafe lookahead artifact: {path}"
            )
        relative = PurePosixPath(path).relative_to(prefix)
        if not relative.parts or (
            relative.as_posix() != "STATE.md"
            and relative.parts[0] not in PROMOTION_TRACKS
        ):
            raise PipelineStateError(
                f"approval checkpoint has unowned lookahead artifact: {path}"
            )
        paths.append(path)
    required = {
        ".project/next/STATE.md",
        ".project/next/plan/PLAN.md",
    }
    if not required.issubset(paths):
        raise PipelineStateError("approval checkpoint has an incomplete lookahead track")
    tasks = _approved_task_contracts(repo, checkpoint)
    changed = {
        value
        for value in pipeline_state._run_git(
            repo,
            "diff-tree",
            "--no-commit-id",
            "--name-only",
            "-r",
            checkpoint,
        ).stdout.splitlines()
        if value
    }
    required_changes = required | {contract.path for contract in tasks.values()}
    if not required_changes.issubset(changed):
        raise PipelineStateError(
            "plan approval commit did not checkpoint its complete plan and task set"
        )


def _safe_declared_paths(task_id: str, paths: Sequence[str]) -> tuple[str, ...]:
    safe: list[str] = []
    for value in paths:
        relative = PurePosixPath(value)
        if relative.is_absolute() or not relative.parts or ".." in relative.parts:
            raise PipelineStateError(f"{task_id} declares unsafe path: {value}")
        safe.append(relative.as_posix())
    return tuple(safe)


def _git_text_at(repo: Path, commit: str, path: str) -> Optional[str]:
    shown = pipeline_state._run_git(repo, "show", f"{commit}:{path}", check=False)
    return shown.stdout if shown.returncode == 0 else None


def _approved_task_contracts(
    repo: Path,
    checkpoint: str,
) -> dict[str, ApprovedTaskContract]:
    prefix = PurePosixPath(".project/next/tasks")
    paths = [
        value
        for value in pipeline_state._run_git(
            repo,
            "ls-tree",
            "-r",
            "--name-only",
            "-z",
            checkpoint,
            "--",
            prefix.as_posix(),
        ).stdout.split("\0")
        if value
    ]
    contracts: dict[str, ApprovedTaskContract] = {}
    for value in paths:
        relative = PurePosixPath(value)
        match = TASK_FILE_RE.fullmatch(relative.name)
        if relative.parent != prefix or match is None:
            raise PipelineStateError(
                f"approval checkpoint has noncanonical task artifact: {value}"
            )
        text = _git_text_at(repo, checkpoint, value)
        if text is None:
            raise PipelineStateError(f"approval checkpoint lost task artifact: {value}")
        task_id, declared = _task_files(text, value)
        if task_id != match.group(1):
            raise PipelineStateError(f"approval checkpoint task id does not match {value}")
        if task_id in contracts:
            raise PipelineStateError(f"approval checkpoint repeats task id: {task_id}")
        contracts[task_id] = ApprovedTaskContract(
            value,
            text,
            _safe_declared_paths(task_id, declared),
        )
    if not contracts:
        raise PipelineStateError("approval checkpoint has no task contracts")
    return contracts


def _task_contracts_at(
    repo: Path,
    revision: str,
    prefix: str = ".project/next/tasks",
) -> dict[str, tuple[str, str]]:
    root = PurePosixPath(prefix)
    paths = [
        value
        for value in pipeline_state._run_git(
            repo,
            "ls-tree",
            "-r",
            "--name-only",
            "-z",
            revision,
            "--",
            prefix,
        ).stdout.split("\0")
        if value
    ]
    contracts: dict[str, tuple[str, str]] = {}
    for value in paths:
        path = PurePosixPath(value)
        match = TASK_FILE_RE.fullmatch(path.name)
        if path.parent != root or match is None:
            raise PipelineStateError(f"lookahead has noncanonical task artifact: {value}")
        task_id = match.group(1)
        if task_id in contracts:
            raise PipelineStateError(f"lookahead tasks repeat id: {task_id}")
        text = _git_text_at(repo, revision, value)
        if text is None:
            raise PipelineStateError(f"lookahead lost task artifact: {value}")
        contracts[task_id] = (
            value,
            text,
        )
    return contracts


def _classify_plan_drift(
    repo: Path,
    state: PipelineState,
    revision: str,
    landing: Optional[str] = None,
) -> dict[str, object]:
    """Compare the approved plan at the landing's checkpoint with ``revision``."""
    if state.phase != "plan" or state.status != "done":
        return {"class": "not-applicable", "reason": "lookahead track is not plan/done"}
    assert state.milestone is not None
    checkpoint = _approval_checkpoint(repo, state, landing or revision)
    if checkpoint is None:
        return {
            "class": "unverifiable",
            "checkpoint": None,
            "task_ids": [],
            "changed_paths": [],
            "reason": "matching plan approval checkpoint was not found",
        }
    changed = [
        item
        for item in pipeline_state._run_git(
            repo,
            "diff",
            "--name-only",
            "-z",
            checkpoint,
            revision,
        ).stdout.split("\0")
        if item
    ]
    approved_plan_path = ".project/next/plan/PLAN.md"
    approved_plan = _git_text_at(repo, checkpoint, approved_plan_path)
    if approved_plan is None:
        return {
            "class": "unverifiable",
            "checkpoint": checkpoint,
            "task_ids": [],
            "changed_paths": [],
            "contract_paths": [],
            "reason": "plan approval checkpoint has no PLAN.md",
        }
    approved = _approved_task_contracts(repo, checkpoint)
    current = _task_contracts_at(repo, revision)
    if __package__:
        from . import check_handoffs
    else:
        import check_handoffs
    # Member task paths live in member repos: compare each member from the base its brief
    # was checked at to the member merge the shipped milestone made (both fixed commits).
    task_repos = {
        task_id: str(check_handoffs._strict_frontmatter(contract.text, contract.path).get("repo") or "")
        for task_id, contract in approved.items()
    }
    active_member_tasks = {
        task_id for task_id, name in task_repos.items()
        if name and check_handoffs._task_scalar(approved[task_id].text, task_id, "status") != "done"
    }
    active_members = {task_repos[task_id] for task_id in active_member_tasks}
    member_changes: dict[str, list] = {}
    if active_members:
        bases = _lookahead_member_bases(repo, str(state.milestone)) or {}
        if any(name not in bases for name in active_members):
            return {
                "class": "unverifiable",
                "checkpoint": checkpoint,
                "task_ids": [],
                "changed_paths": [],
                "contract_paths": [],
                "member_tasks": True,
                "reason": "member bases were not recorded at plan approval",
            }
        if __package__:
            from . import members
        else:
            import members
        checkouts = {item["name"]: Path(item["checkout"]) for item in members.read_members(repo)}
        merges = _shipped_member_merges(repo, landing or revision)
        for name in active_members:
            member_changes[name] = [
                item for item in pipeline_state._run_git(
                    checkouts[name], "diff", "--no-renames", "--name-only", "-z", bases[name], merges[name]
                ).stdout.split("\0") if item
            ] if name in merges else []

    contract_paths: set[str] = set()
    flagged_ids: set[str] = set()
    current_plan = _git_text_at(repo, revision, approved_plan_path)
    if current_plan != approved_plan:
        contract_paths.add(approved_plan_path)
    for task_id in set(approved) | set(current):
        approved_contract = approved.get(task_id)
        current_contract = current.get(task_id)
        if (
            approved_contract is None
            or current_contract is None
            or approved_contract.path != current_contract[0]
            or approved_contract.text != current_contract[1]
        ):
            flagged_ids.add(task_id)
            if approved_contract is not None:
                contract_paths.add(approved_contract.path)
            if current_contract is not None:
                contract_paths.add(current_contract[0])

    product_paths: set[str] = set()
    for task_id, contract in approved.items():
        member = task_repos.get(task_id)
        if member and task_id not in active_member_tasks:
            continue
        matches = sorted(
            (f"{member}:{changed_path}" if member else changed_path)
            for changed_path in (member_changes[member] if member else changed)
            if any(
                changed_path == path
                or changed_path.startswith(f"{path.rstrip('/')}/")
                for path in contract.files
            )
        )
        if matches:
            flagged_ids.add(task_id)
            product_paths.update(matches)

    changed_paths = sorted(contract_paths | product_paths)
    changed_contract = bool(contract_paths)
    changed_product = bool(product_paths)
    reasons = []
    if changed_contract:
        reasons.append("plan or task contracts changed after approval")
    if changed_product:
        reasons.append("approved declared task paths changed after approval")
    return {
        "class": "changed" if changed_paths else "clean",
        "checkpoint": checkpoint,
        "task_ids": sorted(flagged_ids),
        "changed_paths": changed_paths,
        "contract_paths": sorted(contract_paths),
        "reason": "; ".join(reasons) if reasons else "approval contracts and declared paths are unchanged",
    }
