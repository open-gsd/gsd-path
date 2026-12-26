# gsd-path project runtime
"""Guard return to Define or Plan using a committed recovery base."""

from __future__ import annotations

import sys

# Runtime helpers must not modify their immutable installation.
sys.dont_write_bytecode = True

import json
import re
from pathlib import Path


EVENTS = {
    "define": "build intent corrections requested",
    "plan": "build plan repair requested",
}
PLAN_INTENT_EVENT = "plan intent corrections requested"
MARKER = "build recovery: "
RECOVERY_KEYS = frozenset({"base", "branch", "kind", "source"})


# Only the value of a cap line is exempt; a comment or a line separator after it stays in the compared text.
CAP_VALUE = re.compile(r"(?m)^(-[ \t]*(?:max_review_cycles|wave_budget):)[ \t\w.,$/:]*")


def runtime():
    if __package__:
        from scripts import pipeline_state
    else:
        import pipeline_state
    return pipeline_state


def checkpoint_runtime():
    if __package__:
        from scripts import state_checkpoint
    else:
        import state_checkpoint
    return state_checkpoint


def _parse_recovery_record(value: object) -> dict:
    if (
        not isinstance(value, dict)
        or not {"base", "branch", "kind"}.issubset(value)
        or not set(value).issubset(RECOVERY_KEYS)
        or not isinstance(value["base"], str)
        or not re.fullmatch(r"[0-9a-f]{40}", value["base"])
    ):
        raise runtime().PipelineStateError("invalid build recovery record")
    source = value.get("source", "build")
    if source not in {"build", "plan"}:
        raise runtime().PipelineStateError("invalid build recovery record")
    if source == "plan":
        if value["kind"] != "define":
            raise runtime().PipelineStateError("invalid build recovery record")
    elif value["kind"] not in EVENTS:
        raise runtime().PipelineStateError("invalid build recovery record")
    return {**value, "source": source}


def _recovery_base_proves_milestone(before, current, source: str, active: bool = True) -> bool:
    if before.branch != current.branch:
        return False
    if before.milestone != current.milestone and (
        # Issue #374: a legacy base records milestone null when define never
        # named it. The owner names it at ship, after the build resumed, so
        # only a closed build recovery accepts an unset base milestone; the
        # bound branch already encodes M00N. A milestone named by the base
        # must still equal the current one.
        active or source != "build" or before.milestone is not None
    ):
        return False
    if source == "plan":
        return (before.phase, before.status) in {("plan", "active"), ("plan", "blocked")}
    return (before.phase, before.status) == ("build", "blocked")


def _closed_recovery_belongs_to_abandoned_milestone(recovery, before, current, text: str) -> bool:
    """A closed recovery of a milestone this branch already abandoned is history.

    Abandon keeps the bound branch and the recovery marker (#576). That marker
    must not block routing of the post-abandon state, including the next
    milestone selected on the same branch. A rename that skips the abandon
    event still fails the milestone proof.
    """
    if recovery.get("active"):
        return False
    milestone = before.milestone
    if milestone is None or milestone == current.milestone:
        return False
    event = f"milestone abandoned: {milestone};"
    for line in text.splitlines():
        if " — " not in line:
            continue
        if line.split(" — ", 2)[-1].startswith(event):
            return True
    return False


def context(repo: Path, text: str | None = None) -> dict | None:
    state = runtime()
    try:
        current, loaded, _ = state.load_state(repo)
    except state.PipelineStateError as error:
        if "STATE.md must be a real file" not in str(error):
            raise
        return None
    text = loaded if text is None else text
    recovery = None
    for line in text.splitlines():
        if " — " not in line:
            continue
        event = line.split(" — ", 2)[-1]
        if event.startswith(MARKER):
            try:
                value = _parse_recovery_record(json.loads(event[len(MARKER):]))
            except ValueError as error:
                raise state.PipelineStateError("invalid build recovery record") from error
            recovery = {**value, "active": True} if value["branch"] == current.branch else None
        elif recovery and recovery.get("active"):
            source = recovery.get("source", "build")
            if source == "build" and event == "build started":
                recovery["active"] = False
            elif source == "plan" and event == "plan approved":
                recovery["active"] = False
    if recovery:
        # An adopted landing never puts the bound branch's commits on HEAD, so
        # during the next-milestone handoff a finished record is proven there.
        if not state._is_ancestor(repo, recovery["base"], "HEAD") and (
            recovery["active"]
            or not state._is_ancestor(repo, recovery["base"], f"refs/heads/{current.branch}")
        ):
            raise state.PipelineStateError("build recovery base is not an ancestor of HEAD")
        base_text = checkpoint_runtime()._git_text_at(repo, recovery["base"], ".project/STATE.md")
        if base_text is None:
            raise state.PipelineStateError("build recovery base has no STATE.md")
        before = state._state_from_text(base_text)
        if _closed_recovery_belongs_to_abandoned_milestone(recovery, before, current, text):
            return None
        if not _recovery_base_proves_milestone(
            before, current, recovery.get("source", "build"), recovery["active"]
        ):
            raise state.PipelineStateError("build recovery base does not prove this blocked milestone")
    return recovery


def task_fields(text: str, label: str) -> dict:
    if __package__:
        from scripts.isolation import task_frontmatter
    else:
        from isolation import task_frontmatter
    fields, error = task_frontmatter(text)
    if fields is None:
        raise runtime().PipelineStateError(f"{label}: {error}")
    return fields


def settled_tasks(repo: Path) -> dict[str, tuple[str, dict]]:
    """Read task ownership without requiring the graph that Plan must repair."""
    state = runtime()
    directory = repo / ".project/tasks"
    if directory.is_symlink() or not directory.is_dir():
        raise state.PipelineStateError("build recovery requires real task artifacts")
    tasks = {}
    for path in sorted(directory.iterdir()):
        if state._common.is_ignored_junk(path):
            continue
        if not re.fullmatch(r"T[0-9]{3}-[a-z0-9][a-z0-9-]*\.md", path.name):
            raise state.PipelineStateError(f"invalid recovery task path: {path.name}")
        text = state._read_real_file(path, path.name)
        fields = task_fields(text, path.name)
        if fields.get("status") == "withdrawn":
            # A cited tombstone is settled inventory; recovery skips it (#483).
            if not state._common.withdrawn_citations(text):
                raise state.PipelineStateError(
                    f"withdrawn task lacks an owner citation: {path.name}"
                )
        elif fields.get("status") not in {"pending", "done"}:
            raise state.PipelineStateError(f"settle task ownership before recovery: {path.name}")
        if fields["status"] == "pending" and any(
            fields.get(key) != "null" for key in ("agent", "base", "worktree", "task_branch")
        ):
            raise state.PipelineStateError(f"pending task retains dispatch metadata: {path.name}")
        tasks[path.name] = (text, fields)
    if not tasks:
        raise state.PipelineStateError("build recovery requires task artifacts")
    return tasks


def _begin_common(repo: Path, before, event: str) -> str:
    state = runtime()
    if before.archive is not None or before.branch != state._current_branch(repo):
        raise state.PipelineStateError("build recovery requires the active bound branch")
    if state._worktree_changes(repo):
        raise state.PipelineStateError("checkpoint the blocked build before recovery")
    if any(state.transaction_journals(repo).values()):
        raise state.PipelineStateError("finish pending transactions before build recovery")
    state._read_real_file(repo / ".project/intent/INTENT.md", "INTENT.md")
    return state._run_git(repo, "rev-parse", "HEAD").stdout.strip()


def _settle_build_dispatch(repo: Path) -> None:
    state = runtime()
    records = records_root(repo)
    for directory in {path.parent.parent for path in records.rglob("attempt-*/state.json")}:
        latest = max(directory.glob("attempt-*/state.json"), key=lambda path: int(path.parent.name.split("-")[1]))
        record = state._read_json(latest)
        if (record.get("cleanup_pending")
                or (record.get("worktree") and record.get("branch") and not record.get("cleanup_complete"))
                or record.get("outcome") not in {"landed", "collected", "blocked", "resolved", "redispatched"}):
            raise state.PipelineStateError(f"settle dispatch records before recovery: {latest}")


def _verify_done_tasks(repo: Path, tasks: dict[str, tuple[str, dict]], base: str) -> None:
    state = runtime()
    done = [repo / ".project/tasks" / name for name, (_, fields) in tasks.items()
            if fields["status"] == "done"]
    if not done:
        return
    if __package__:
        from scripts.isolation import verify_landed_task_files
    else:
        from isolation import verify_landed_task_files
    verify_landed_task_files(repo, done, ".project/tasks", base)


def begin(repo: Path, before, after, event: str) -> dict:
    state = runtime()
    if (before.phase, before.status) == ("build", "blocked") and after.phase in EVENTS:
        if event != EVENTS[after.phase]:
            raise state.PipelineStateError(f"state transition requires event: {EVENTS[after.phase]}")
        _settle_build_dispatch(repo)
        tasks = settled_tasks(repo)
        state._read_real_file(repo / ".project/plan/PLAN.md", "PLAN.md")
        base = _begin_common(repo, before, event)
        _verify_done_tasks(repo, tasks, base)
        return {"kind": after.phase, "base": base, "branch": before.branch, "source": "build"}
    if (
        before.phase == "plan"
        and before.status in {"active", "blocked"}
        and (after.phase, after.status) == ("define", "active")
    ):
        if event != PLAN_INTENT_EVENT:
            raise state.PipelineStateError(f"state transition requires event: {PLAN_INTENT_EVENT}")
        state._read_real_file(repo / ".project/plan/PLAN.md", "PLAN.md")
        tasks_dir = repo / ".project/tasks"
        tasks = settled_tasks(repo) if tasks_dir.is_dir() and any(
            path.is_file() and not state._common.is_ignored_junk(path)
            for path in tasks_dir.iterdir()
        ) else {}
        base = _begin_common(repo, before, event)
        _verify_done_tasks(repo, tasks, base)
        return {"kind": "define", "base": base, "branch": before.branch, "source": "plan"}
    raise state.PipelineStateError("build recovery requires build/blocked")


def records_root(repo: Path) -> Path:
    if __package__:
        from scripts import isolation
    else:
        import isolation
    root = isolation.common_git_dir(repo) / "gsd-path/dispatch" / isolation.require_bound(repo).replace("/", "-")
    recovery = context(repo)
    return root / recovery["base"] if recovery else root


def review_backup(repo: Path, recovery: dict) -> Path:
    return repo / ".project/plan" / f"build-recovery-{recovery['base']}" / "review"


def validate_review_backup(repo: Path, recovery: dict, directory: Path) -> None:
    state = runtime()
    if directory.exists():
        checkpoint_runtime()._tree_digest(directory)  # Reject symlinks and special files before reading.
    expected = {}
    for path in state._run_git(repo, "ls-tree", "-r", "--name-only", "-z",
                               recovery["base"], "--", ".project/review").stdout.split("\0"):
        if path:
            expected[str(Path(path).relative_to(".project/review"))] = checkpoint_runtime()._git_text_at(repo, recovery["base"], path)
    actual = {str(path.relative_to(directory)): path.read_text(encoding="utf-8")
              for path in directory.rglob("*")
              if path.is_file() and not state._common.is_ignored_junk(path)} if directory.exists() else {}
    if actual != expected:
        extra = sorted(set(actual) - set(expected))
        changed = sorted(
            name for name in set(actual) & set(expected) if actual[name] != expected[name]
        )
        missing = sorted(set(expected) - set(actual))
        detail = ""
        if extra:
            detail += f" files in the review backup that the recovery base does not have: {', '.join(extra)}."
        if changed:
            detail += f" files differing from the recovery base: {', '.join(changed)}."
        if missing:
            detail += f" files at the recovery base missing from the review backup: {', '.join(missing)}."
        raise state.PipelineStateError(
            "review backup differs from the recovery base." + detail
            + " prepare-build-recovery must run before re-planning touches any recovery"
            " artifact; remove the extra files and restore the missing or changed ones"
            " to the recovery base's content, then rerun prepare"
        )


def prepare(repo: Path) -> dict:
    """Move old reviews once; the durable STATE record owns interruption recovery."""
    state = runtime()
    repo = state._repo_root(repo)
    with state._state_lock(repo / ".project"):
        recovery = context(repo)
        if not recovery or not recovery["active"]:
            raise state.PipelineStateError("no active build recovery")
        target = review_backup(repo, recovery)
        if (repo / ".project/plan").is_symlink() or target.parent.is_symlink() or target.is_symlink():
            raise state.PipelineStateError("unsafe recovery review backup")
        source = repo / ".project/review"
        if source.is_symlink():
            raise state.PipelineStateError("unsafe recovery review directory")
        if not target.exists():
            validate_review_backup(repo, recovery, source)
            target.parent.mkdir(exist_ok=True)
            if source.exists():
                source.rename(target)
            else:
                target.mkdir()
        validate_review_backup(repo, recovery, target)
        source.mkdir(exist_ok=True)
    return {"status": "prepared", "recovery": recovery, "path": str(target)}


def _intent_matches(repo: Path, recovery: dict, approved: str, current: str) -> bool:
    """The approved INTENT, its migrate-corrections form, or a recorded migration (#551).

    The primary proof is recomputed from bytes: intent_unchanged re-runs the
    migration. A migrate-corrections Log line naming the recovery base and
    the migrated content's digest is accepted when it also recomputes —
    the record is audit, not authority.
    """
    if __package__:
        from scripts import _common
    else:
        import _common
    import hashlib
    if _common.intent_unchanged(approved, current):
        return True
    try:
        digest = hashlib.sha256((repo / ".project/intent/INTENT.md").read_bytes()).hexdigest()
    except OSError:
        digest = hashlib.sha256(current.encode("utf-8")).hexdigest()
    try:
        state_text = (repo / ".project/STATE.md").read_text(encoding="utf-8")
    except OSError:
        state_text = ""
    recorded = _common.migrate_corrections_records(state_text)
    return (any(base == recovery["base"] and content == digest for base, content in recorded)
            and _common.migrate_corrections(approved) == current)


def validate_plan(repo: Path) -> None:
    state = runtime()
    recovery = context(repo)
    if not recovery or not recovery["active"]:
        return
    if not review_backup(repo, recovery).is_dir():
        raise state.PipelineStateError("run prepare-build-recovery before planning")
    validate_review_backup(repo, recovery, review_backup(repo, recovery))
    source = checkpoint_runtime()._task_contracts_at(repo, recovery["base"], ".project/tasks")
    current = settled_tasks(repo)
    done = set()
    for _, (path, text) in source.items():
        fields = task_fields(text, path)
        if fields.get("status") == "done":
            name = Path(path).name
            done.add(name)
            if name not in current or current[name][0] != text:
                raise state.PipelineStateError(f"build recovery must preserve landed task: {name}")
    if any(fields["status"] == "done" and name not in done
           for name, (_, fields) in current.items()):
        raise state.PipelineStateError("build recovery cannot manufacture landed tasks")
    if recovery["kind"] == "plan":
        intent = checkpoint_runtime()._git_text_at(repo, recovery["base"], ".project/intent/INTENT.md")
        current_intent = state._read_real_file(repo / ".project/intent/INTENT.md", "INTENT.md")
        if not _intent_matches(repo, recovery, intent, current_intent):
            raise state.PipelineStateError(
                "plan repair cannot change approved intent; only the "
                "migrate-corrections renumbering is accepted — number "
                "`- <date>:` entries under ## Corrections as "
                "`- C<n> <date>: <ruling>` in file order (#551)")
    if stale_review_reasons(repo, recovery, _review_waves(repo / ".project/review")):
        raise state.PipelineStateError("changed wave must be reviewed after build resumes")


def _review_waves(directory: Path) -> set[int]:
    return {int(match[1]) for path in directory.iterdir()
            if (match := re.match(r"wave-([1-9]\d*)[.]", path.name))}


def stale_review_reasons(repo: Path, recovery: dict, waves: set[int]) -> dict[int, str]:
    """Say why a wave's preserved review is stale; a wave not returned has matching intent, plan, and task bytes."""
    state = runtime()
    project = repo / ".project"
    old_intent = checkpoint_runtime()._git_text_at(repo, recovery["base"], ".project/intent/INTENT.md")
    current_intent = state._read_real_file(project / "intent/INTENT.md", "INTENT.md")
    if not _intent_matches(repo, recovery, old_intent, current_intent):
        return dict.fromkeys(waves, "INTENT.md changed")
    old_plan = checkpoint_runtime()._git_text_at(repo, recovery["base"], ".project/plan/PLAN.md") or ""
    new_plan = state._read_real_file(project / "plan/PLAN.md", "PLAN.md")
    panel_lines = r"(?m)^-[ \t]*review_panel:.*$"
    if re.findall(panel_lines, old_plan) != re.findall(panel_lines, new_plan):
        return dict.fromkeys(waves, "PLAN.md `review_panel` setting changed")

    def sections(text):
        return {match[1]: match[2] for match in re.finditer(
            r"(?ms)^## ([^\n]+)\n(.*?)(?=^## |\Z)", text,
        )}

    def governing(plan):
        # Non-wave settings govern every wave, including coverage and surfaces. Caps only bound
        # later work and Dependency notes are prose, so neither changes what a passed review judged.
        return {title: CAP_VALUE.sub(r"\1", body) if title == "Config" else body
                for title, body in plan.items()
                if not title.startswith("Wave ") and title != "Dependency notes"}

    old_sections, new_sections = sections(old_plan), sections(new_plan)
    old_governing, new_governing = governing(old_sections), governing(new_sections)
    for title in sorted(old_governing.keys() | new_governing.keys()):
        if old_governing.get(title) != new_governing.get(title):
            return dict.fromkeys(waves, f"PLAN.md section `{title}` changed")
    old_tasks = checkpoint_runtime()._task_contracts_at(repo, recovery["base"], ".project/tasks")
    current = settled_tasks(repo)
    reasons = {}
    for wave in waves:
        section = {title: body for title, body in new_sections.items() if re.match(rf"Wave {wave}\b", title)}
        if not section or any(old_sections.get(title) != body for title, body in section.items()):
            reasons[wave] = f"PLAN.md section `Wave {wave}` changed"
            continue
        before = {Path(path).name: text for path, text in old_tasks.values()
                  if task_fields(text, path).get("wave") == str(wave)}
        after = {name: text for name, (text, fields) in current.items() if fields.get("wave") == str(wave)}
        if not before or before != after:
            reasons[wave] = f"wave {wave} task contracts changed"
    return reasons


def restore_unchanged_reviews(repo: Path) -> dict | None:
    """Restore reusable wave reviews and report every preserved wave, so a dropped review is visible at approval."""
    recovery = context(repo)
    if not recovery or not recovery["active"]:
        return None
    backup = review_backup(repo, recovery)
    waves = _review_waves(backup)
    reasons = stale_review_reasons(repo, recovery, waves)
    for path in backup.iterdir():
        match = re.match(r"wave-([1-9]\d*)[.]", path.name)
        if match and int(match[1]) not in reasons:
            destination = repo / ".project/review" / path.name
            content = path.read_text(encoding="utf-8")
            if not destination.exists() or runtime()._read_real_file(destination, destination.name) != content:
                runtime()._atomic_write(destination, content)
    return {"restored": sorted(waves - reasons.keys()),
            "review_again": [{"wave": wave, "reason": reasons[wave]} for wave in sorted(reasons)]}


def inventory_checkpoint(repo: Path, head: str) -> bool:
    state = runtime()
    if state._run_git(repo, "show", "-s", "--format=%s", head).stdout.strip() != state.PLAN_APPROVAL_SUBJECT:
        return False
    text = checkpoint_runtime()._git_text_at(repo, head, ".project/STATE.md")
    if text is None:
        return False
    approved = state._state_from_text(text)
    if (approved.phase, approved.status) != ("plan", "done"):
        return False
    recovery = context(repo, text)
    return bool(recovery and recovery["active"])
