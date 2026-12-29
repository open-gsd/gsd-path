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
SHIP_INTENT_EVENT = "ship intent corrections requested"
SHIP_DECLINED_EVENT = "ship intent corrections declined"
SHIP_OFFER = (
    "The owner can correct the intent instead: put a criterion off or accept a finding with a reason; "
    "finished tasks stay finished and a fresh final review follows."
)
MARKER = "build recovery: "
RENEWAL = "owner renewed plan repair: "
APPROVED = "corrected intent approved: "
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
    if source not in {"build", "plan", "ship"}:
        raise runtime().PipelineStateError("invalid build recovery record")
    if source in {"plan", "ship"}:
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
        active or source == "plan" or before.milestone is not None
    ):
        return False
    if source == "plan":
        return (before.phase, before.status) in {("plan", "active"), ("plan", "blocked")}
    return (before.phase, before.status) == (source, "blocked")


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
    if before.branch != current.branch:
        return False
    event = f"milestone abandoned: {milestone};" if milestone else "milestone abandoned: "
    for phase, entry in reversed(list(_events(text))):
        if entry.startswith(MARKER):
            return False
        if phase == "roadmap" and entry.startswith(event):
            return True
    return False


def _rebased_handoff(repo: Path, current, text: str, base: str, target: str) -> bool:
    """Only the bind-next switch may replace HEAD ancestry with the published replay."""
    state = runtime()
    if (current.phase, current.status, current.integration) != ("shipped", "done", "pull-request"):
        return False
    handoff = state._bind_next_recovery(repo, current)
    if not handoff:
        return False
    route = handoff["route"]
    ship, landing = route["ship"], route["landing"]
    if (route["branch"] != target or state._current_branch(repo) != target
            or route["stage"] != "retired"
            or not state._is_ancestor(repo, route["base"], f"refs/remotes/{route['remote_default']}")
            or not state._is_ancestor(repo, base, ship)
            or checkpoint_runtime()._git_text_at(repo, ship, ".project/STATE.md") != text):
        return False
    # The journal validator proved the ordered replay and the checked-out
    # base. Bind those SHAs to the same published PR tag that allowed retirement.
    if __package__:
        from . import pipeline_git
    else:
        import pipeline_git
    try:
        return pipeline_git._require_tag_integration_proof(
            repo, ship, route["base"], current.branch) == landing
    except pipeline_git.PipelineGitError as error:
        raise state.PipelineStateError(str(error)) from error


def _events(text: str):
    for line in text.splitlines():
        parts = line.split(" — ", 2)
        if len(parts) == 3:
            yield parts[1], parts[2]
        elif len(parts) == 2:
            # The original reader also validated records with no phase field.
            yield "", parts[1]


def check_draft_log(repo: Path, text: str) -> None:
    """A genuine renewal is already committed when Plan starts."""
    def renewals(contents):
        return [line for line in contents.splitlines()
                if line.split(" — ", 2)[-1].strip().startswith(RENEWAL)]

    committed = checkpoint_runtime()._git_text_at(repo, "HEAD", ".project/STATE.md") or ""
    if renewals(text) != renewals(committed):
        raise runtime().PipelineStateError(
            f"Undo the uncommitted '{RENEWAL.rstrip()}' line change in STATE.md "
            "and use pipeline_state.py renew-repair with the owner's ruling.")


def _record(event: str) -> dict:
    try:
        return _parse_recovery_record(json.loads(event[len(MARKER):]))
    except ValueError as error:
        raise runtime().PipelineStateError("invalid build recovery record") from error


def approved_intent(text: str, branch: str | None) -> str | None:
    """The Git blob of INTENT.md that the owner approved in the last correction of this milestone, or None."""
    approved = earlier = None
    correcting = False
    for phase, event in _events(text):
        if event.startswith(MARKER):
            earlier = approved
            correcting = _record(event)["source"] == "ship"
        elif event.startswith(APPROVED):
            try:
                record = json.loads(event[len(APPROVED):])
                blob = record["blob"]
                if not re.fullmatch(r"[0-9a-f]{40,64}", blob):
                    raise ValueError
            except (ValueError, KeyError, TypeError) as error:
                raise runtime().PipelineStateError("invalid record of the approved intent") from error
            approved = blob if record.get("branch") == branch else None
            correcting = False
        elif correcting and (phase, event) == ("ship", SHIP_DECLINED_EVENT):
            approved, correcting = earlier, False
        elif phase == "roadmap" and event.startswith("milestone abandoned: "):
            approved = None
    return approved


def _same_text(repo: Path, blob: str, path: Path) -> bool:
    """Whether a file still holds the approved text; only the numbering of old Corrections may differ (#551)."""
    state = runtime()
    git = state._run_git
    if git(repo, "hash-object", "--no-filters", "--", str(path)).stdout.strip() == blob:
        return True
    kept = git(repo, "cat-file", "blob", blob, check=False)
    return kept.returncode == 0 and state._common.intent_unchanged(
        kept.stdout, state._read_real_file(path, "INTENT.md"))


def record_approval(repo: Path, recovery: dict, text: str, branch: str) -> str | None:
    """Keep the words that the owner approves now: the Log event for a changed intent, or None."""
    state = runtime()
    path = repo / ".project/intent/INTENT.md"
    current = state._read_real_file(path, "INTENT.md")
    approved = approved_intent(text, branch)
    if approved:
        unchanged = _same_text(repo, approved, path)
    else:
        before = checkpoint_runtime()._git_text_at(repo, recovery["base"], ".project/intent/INTENT.md")
        unchanged = before is not None and _intent_matches(repo, recovery, before, current)
    if unchanged:
        return None
    blob = state._run_git(repo, "hash-object", "-w", "--no-filters", "--", str(path)).stdout.strip()
    return APPROVED + json.dumps({"blob": blob, "branch": branch}, sort_keys=True)


def require_approved_intent(repo: Path, path: Path | None = None) -> str | None:
    """INTENT.md must hold the words that the owner approved; returns their record, None without a correction."""
    state = runtime()
    current, text, _ = state.load_state(repo)
    approved = approved_intent(text, current.branch)
    path = path or repo / ".project/intent/INTENT.md"
    if approved and not _same_text(repo, approved, path):
        raise state.PipelineStateError(
            "INTENT.md differs from the text that the owner approved. Put that text back from "
            f"`git cat-file blob {approved}`, or return to Define and ask the owner to approve the new text")
    return approved


def _cause(text: str) -> str:
    """Keep the first blocker of this build. Later notes cannot relabel it."""
    cause = fallback = ""
    for phase, event in reversed(list(_events(text))):
        if event.startswith(MARKER) or (phase == "roadmap" and event.startswith("milestone abandoned: ")):
            break
        if phase != "build" or event == "build started":
            continue
        if event.casefold().startswith("build blocked:"):
            reason = " ".join(event.partition(":")[2].casefold().split())
            if reason:
                cause = reason
        fallback = event.casefold()
    return cause or fallback or "unspecified build blocker"


def _repair_key(cause: str) -> str:
    # Modern dispatches prepend the wave. Legacy blockers are already bare.
    return re.sub(r"^wave \d+:\s*", "", cause)


def _tried(repo: Path, base: str, end: str) -> str:
    paths = runtime()._run_git(
        repo, "diff", "--name-only", "--no-renames", base, end, "--",
        ".project/plan/PLAN.md", ".project/tasks").stdout.splitlines()
    names = [Path(path).name for path in paths]
    detail = ", ".join(names[:4]) or "plan and tasks unchanged"
    if len(names) > 4:
        detail += f" and {len(names) - 4} more"
    return f"{base[:12]} ({detail})"


def repair_stop(repo: Path, current, text: str) -> str | None:
    """Count committed recoveries through Plan and Define, never retry notes."""
    state = runtime()
    committed = checkpoint_runtime()._git_text_at(repo, "HEAD", ".project/STATE.md") or ""
    records = []
    previous = ""
    since_answer = 0
    for phase, event in _events(committed):
        if phase == "roadmap" and event.startswith("milestone abandoned: "):
            records.clear()
            since_answer = 0
        if event.startswith(MARKER):
            record = _record(event)
            if record["branch"] == current.branch and record["source"] == "build":
                # The ruling is committed immediately before the matching
                # marker. This repair is the first in the new window of four.
                if previous.startswith(f"{RENEWAL}{record['base']}: "):
                    since_answer = 0
                records.append(record)
                since_answer += 1
        previous = event
    if len(records) < 2:
        return None
    head = state._state_from_text(committed)
    cause = _cause(committed if (head.phase, head.status) == ("build", "blocked") else text)
    attempts = []
    bases = [record["base"] for record in records]
    for index, (base, record) in enumerate(zip(bases, records)):
        blocked = checkpoint_runtime()._git_text_at(repo, base, ".project/STATE.md")
        if (not blocked or not state._is_ancestor(repo, base, "HEAD")
                or not _recovery_base_proves_milestone(
                    state._state_from_text(blocked), current, record["source"], active=False)):
            raise state.PipelineStateError("invalid build repair history")
        if record["kind"] == "plan" and _repair_key(_cause(blocked)) == _repair_key(cause):
            attempts.append(index)
    limits = []
    if len(attempts) >= 2:
        limits.append("two repairs for the same fault in this milestone")
    if since_answer >= 4:
        limits.append("four repairs through Plan or Define without a fresh owner ruling")
    if not limits:
        return None
    ends = bases[1:] + ["HEAD"]
    recent = attempts[-2:] if len(attempts) >= 2 else range(len(records) - 2, len(records))
    tried = [_tried(repo, bases[i], ends[i]) for i in recent]
    return (f"Repair limit reached: {' and '.join(limits)}. Blocked by {cause}. "
            f"Changes since the last two blocked bases: {', '.join(tried)}. "
            "Will you authorize one more repair? Stop until the owner replies in this conversation. "
            "Only on approval, use renew-repair with the reviewed HEAD and their exact words.")


def _renew(repo: Path, base: str, branch: str, expected_head: str, ruling: str) -> None:
    state = runtime()
    word = ruling.strip().strip("`'\"[]().!?-_ ").casefold()
    if (word in {"", "none", "n/a", "na", "null", "tbd", "todo", "placeholder", "reason",
                 "ruling", "owner ruling", "owner ruling verbatim"}
            or not any(char.isalnum() for char in ruling)
            or re.search(r"<[A-Za-z][^<>]*>", ruling)
            or re.fullmatch(r"\[.*\]|\{.*\}|<.*>|\(.*\)", ruling.strip())
            or re.search(r"[\x00-\x1f\x7f-\x9f]", ruling)
            or ruling.splitlines() != [ruling]):
        raise state.PipelineStateError("--ruling requires the owner's words on one line, without placeholders")
    if (expected_head != base or state._current_branch(repo) != branch
            or state._run_git(repo, "rev-parse", "HEAD").stdout.strip() != base
            or state._worktree_changes(repo)):
        raise state.PipelineStateError("blocked commit changed, show the new evidence and ask the owner again")


def context(repo: Path, text: str | None = None, *, next_branch: str | None = None,
            records: bool = False) -> dict | None:
    state = runtime()
    try:
        current, loaded, _ = state.load_state(repo)
    except state.PipelineStateError as error:
        if "STATE.md must be a real file" not in str(error):
            raise
        return None
    text = loaded if text is None else text
    # A historical inventory checkpoint can predate a later ruling.
    if text == loaded and RENEWAL in text:
        check_draft_log(repo, text)
    if next_branch:
        committed = checkpoint_runtime()._git_text_at(repo, "HEAD", ".project/STATE.md") or ""
        if [e for _, e in _events(text) if e.startswith(MARKER)] != [
            e for _, e in _events(committed) if e.startswith(MARKER)
        ]:
            raise state.PipelineStateError("build recovery records differ from the committed handoff")
    recovery = None
    earlier = None
    previous = ""
    for phase, event in _events(text):
        if event.startswith(MARKER):
            value = _record(event)
            earlier = recovery
            recovery = {**value, "active": True} if value["branch"] == current.branch else None
            prefix = f"{RENEWAL}{value['base']}: "
            if recovery and value["kind"] == "plan" and previous.startswith(prefix):
                recovery["ruling"] = previous[len(prefix):]
        elif recovery and recovery.get("active"):
            source = recovery.get("source", "build")
            if source == "build" and event == "build started":
                recovery["active"] = False
            elif source == "plan" and event == "plan approved":
                recovery["active"] = False
            elif source == "ship" and (phase, event) == ("build", "build started"):
                recovery["active"] = False
            elif source == "ship" and (phase, event) == ("ship", SHIP_DECLINED_EVENT):
                # Nothing was corrected, so the records of the reviewed build stay the current ones.
                recovery = earlier
        previous = event
    if recovery:
        if not state._is_ancestor(repo, recovery["base"], "HEAD") and (
            recovery["active"] or not next_branch
            or not _rebased_handoff(repo, current, text, recovery["base"], next_branch)
        ):
            raise state.PipelineStateError("build recovery base is not an ancestor of HEAD")
        base_text = checkpoint_runtime()._git_text_at(repo, recovery["base"], ".project/STATE.md")
        if base_text is None:
            raise state.PipelineStateError("build recovery base has no STATE.md")
        before = state._state_from_text(base_text)
        if _closed_recovery_belongs_to_abandoned_milestone(recovery, before, current, text):
            # Keep the recovery directory so attempts in its parent do not count.
            return recovery if records and before.milestone in (None, current.milestone) else None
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
    if any(state.transaction_journals(repo).values()):
        raise state.PipelineStateError("finish pending transactions before build recovery")
    state._read_real_file(repo / ".project/intent/INTENT.md", "INTENT.md")
    head = state._run_git(repo, "rev-parse", "HEAD").stdout.strip()
    if state._worktree_changes(repo):
        if before.phase == "plan" and event == PLAN_INTENT_EVENT:
            return checkpoint_runtime().checkpoint_draft(repo, head)
        if before.phase == "ship" and event == SHIP_INTENT_EVENT:
            return checkpoint_runtime().checkpoint_blocked_ship(repo, head)
        raise state.PipelineStateError("checkpoint the blocked build before recovery")
    return head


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


def begin(repo: Path, before, after, event: str, *, renewal: tuple[str, str] | None = None) -> dict:
    state = runtime()
    if (before.phase, before.status) == ("build", "blocked") and after.phase in EVENTS:
        if event != EVENTS[after.phase]:
            raise state.PipelineStateError(f"state transition requires event: {EVENTS[after.phase]}")
        _settle_build_dispatch(repo)
        tasks = settled_tasks(repo)
        state._read_real_file(repo / ".project/plan/PLAN.md", "PLAN.md")
        base = _begin_common(repo, before, event)
        _verify_done_tasks(repo, tasks, base)
        stop = repair_stop(repo, before, state.load_state(repo)[1])
        if stop and renewal is None:
            raise state.PipelineStateError(stop)
        if renewal is not None:
            if not stop or after.phase != "plan":
                raise state.PipelineStateError("no repair requires renewed approval")
            _renew(repo, base, before.branch, *renewal)
        return {"kind": after.phase, "base": base, "branch": before.branch, "source": "build"}
    if (
        before.phase == "plan"
        and before.status in {"active", "blocked"}
        and (after.phase, after.status) == ("define", "active")
    ):
        if event != PLAN_INTENT_EVENT:
            raise state.PipelineStateError(f"state transition requires event: {PLAN_INTENT_EVENT}")
        checkpoint_runtime().check_draft_links(repo)
        state._read_real_file(repo / ".project/plan/PLAN.md", "PLAN.md")
        tasks_dir = repo / ".project/tasks"
        tasks = settled_tasks(repo) if tasks_dir.is_dir() and any(
            path.is_file() and not state._common.is_ignored_junk(path)
            for path in tasks_dir.iterdir()
        ) else {}
        # Reject invalid landing evidence before a draft can become history.
        if any(fields["status"] == "done" for _, fields in tasks.values()):
            _verify_done_tasks(repo, tasks, state._run_git(repo, "rev-parse", "HEAD").stdout.strip())
        base = _begin_common(repo, before, event)
        return {"kind": "define", "base": base, "branch": before.branch, "source": "plan"}
    if ((before.phase, before.status) == ("ship", "blocked")
            and (after.phase, after.status) == ("define", "active")):
        if event != SHIP_INTENT_EVENT:
            raise state.PipelineStateError(f"state transition requires event: {SHIP_INTENT_EVENT}")
        if not ship_correction_open(repo, before):
            raise state.PipelineStateError(
                "only a single milestone with a blocked final review can correct its intent from ship; "
                "a program keeps its patch plan, and an abandoned integration its patch findings")
        _settle_build_dispatch(repo)
        tasks = settled_tasks(repo)
        state._read_real_file(repo / ".project/plan/PLAN.md", "PLAN.md")
        # Reject invalid landing evidence before the blocked review can become history.
        _verify_done_tasks(repo, tasks, state._run_git(repo, "rev-parse", "HEAD").stdout.strip())
        base = _begin_common(repo, before, event)
        return {"kind": "define", "base": base, "branch": before.branch, "source": "ship"}
    raise state.PipelineStateError("build recovery requires build/blocked")


def ship_correction_open(repo: Path, current) -> bool:
    """Whether the owner can correct the intent of this blocked ship. The router offers it only then."""
    if (current.phase, current.status, current.archive) != ("ship", "blocked", None):
        return False
    project = repo / ".project"
    if any((project / name).exists() or (project / name).is_symlink() for name in ("CHARTER.md", "ROADMAP.md")):
        return False
    state = runtime()
    # An abandoned integration already passed its final review; only a patch plan repairs that one.
    abandoned = False
    for phase, event in _events(state.load_state(repo)[1]):
        abandoned = event == "published integration abandoned" or (abandoned and phase == "ship")
    committed = checkpoint_runtime()._git_text_at(repo, "HEAD", ".project/STATE.md")
    if abandoned or committed is None or not (project / "intent/INTENT.md").is_file():
        return False
    try:
        return state._state_from_text(committed).phase == "ship"
    except state.PipelineStateError:
        return False  # without a readable base there is nothing to return to


def require_correction(repo: Path, recovery: dict) -> None:
    """A blocked ship moves on only with a new recorded decision of the owner."""
    if recovery["source"] != "ship":
        return
    if __package__:
        from scripts import _common, check_handoffs
    else:
        import _common
        import check_handoffs
    state = runtime()
    before = checkpoint_runtime()._git_text_at(repo, recovery["base"], ".project/intent/INTENT.md") or ""
    now = state._read_real_file(repo / ".project/intent/INTENT.md", "INTENT.md")
    try:
        old = list(check_handoffs._corrections(_common.migrate_corrections(before)).items())
        new = list(check_handoffs._corrections(now).items())
    except check_handoffs.HandoffError as error:
        raise state.PipelineStateError(str(error)) from error
    if new[:len(old)] != old:
        raise state.PipelineStateError("INTENT.md Corrections are append-only; restore the earlier entries")
    if len(new) == len(old):
        raise state.PipelineStateError(
            f"nothing is corrected: append the owner's words to INTENT.md Corrections as "
            f"`- C{len(old) + 1} <YYYY-MM-DD>: <words>`, or return to the blocked ship with event: "
            f"{SHIP_DECLINED_EVENT}")


def decline(repo: Path, recovery: dict | None) -> None:
    """Return to the blocked ship as it was. Each step can run again after an interruption."""
    state = runtime()
    if not recovery or not recovery["active"] or recovery["source"] != "ship":
        raise state.PipelineStateError("only an open intent correction of a blocked ship can be declined")
    base = recovery["base"]
    intent = ".project/intent/INTENT.md"
    backup = review_backup(repo, recovery)
    reviews = repo / ".project/review"
    if any(path.is_symlink() for path in (repo / ".project/plan", backup.parent, backup, reviews)):
        raise state.PipelineStateError("unsafe recovery review backup")
    kept = backup.parent.relative_to(repo).as_posix() + "/"
    unexpected = [path for path in state._worktree_changes(repo)
                  if path not in {".project/STATE.md", intent}
                  and not path.startswith((".project/review/", ".project/discuss/", kept))]
    if unexpected:
        raise state.PipelineStateError(
            "undo or move these changes before declining the correction: " + ", ".join(unexpected))
    checkpoint_runtime().require_plain_index(repo)
    # The draft is kept first; then the index and the files go back to the blocked ship.
    if state._run_git(repo, "diff", "--name-only", base, "--", intent).stdout:
        draft = state._read_real_file(repo / intent, "INTENT.md")
        copies = (backup.parent / f"declined-intent-{number}.md" for number in range(1, 1000))
        copy = next(path for path in copies if not path.exists() or path.read_text(encoding="utf-8") == draft)
        backup.parent.mkdir(exist_ok=True)
        state._atomic_write(copy, draft)
    state._run_git(repo, "read-tree", "HEAD")
    if backup.exists():
        validate_review_backup(repo, recovery, backup)
        if reviews.exists():
            # Only prepare made this directory, so a file in it belongs to someone.
            if any(reviews.iterdir()):
                raise state.PipelineStateError("move the new files out of .project/review before declining")
            reviews.rmdir()
        backup.rename(reviews)
    validate_review_backup(repo, recovery, reviews)
    state._run_git(repo, "restore", f"--source={base}", "--worktree", "--", intent)


def records_root(repo: Path) -> Path:
    if __package__:
        from scripts import isolation
    else:
        import isolation
    root = isolation.common_git_dir(repo) / "gsd-path/dispatch" / isolation.require_bound(repo).replace("/", "-")
    recovery = context(repo, records=True)
    return root / recovery["base"] if recovery else root


def review_backup(repo: Path, recovery: dict) -> Path:
    return repo / ".project/plan" / f"build-recovery-{recovery['base']}" / "review"


def validate_review_backup(repo: Path, recovery: dict, directory: Path) -> set[str]:
    state = runtime()
    if directory.exists():
        checkpoint_runtime()._tree_digest(directory)  # Reject symlinks and special files before reading.
    expected = {}
    for path in state._run_git(repo, "ls-tree", "-r", "--name-only", "-z",
                               recovery["base"], "--", ".project/review").stdout.split("\0"):
        if path:
            text = checkpoint_runtime()._git_text_at(repo, recovery["base"], path)
            # The backup is read with translated line ends, so the recorded text needs the same.
            expected[str(Path(path).relative_to(".project/review"))] = text.replace("\r\n", "\n").replace("\r", "\n")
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
    return set(expected)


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
    require_approved_intent(repo)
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
    approved = require_approved_intent(repo)
    return {"restored": sorted(waves - reasons.keys()),
            "review_again": [{"wave": wave, "reason": reasons[wave]} for wave in sorted(reasons)],
            **({"approved_intent": approved} if approved else {})}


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
