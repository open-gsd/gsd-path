# gsd-path project runtime
"""Local coordination for independent Path builds sharing one origin."""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

# Runtime helpers must not modify their immutable installation.
sys.dont_write_bytecode = True

if __package__:
    from . import _common, pipeline_state as ps, roadmap
else:
    import _common
    import pipeline_state as ps
    import roadmap

Error = ps.PipelineStateError
QUEUE = "gsd-path-program.json"
LINK = "gsd-path-program-owner.json"


def git(repo, *args):
    return ps._run_git(repo, *args).stdout.rstrip("\n")


def registry(repo):
    link = Path(git(repo, "rev-parse", "--absolute-git-dir")) / LINK
    if link.exists():
        owner = Path(ps._read_json(link)["owner"])
        if not owner.is_absolute() or owner.name != QUEUE or owner.is_symlink() or not owner.is_file():
            raise Error("missing program queue, restore the original checkout")
        return owner
    return link.with_name(QUEUE)


def current(repo, queue):
    state = ps.load_state(repo)[0]
    for row in queue["tracks"]:
        if row["root"] == str(repo):
            if (row["milestone"] != state.milestone or row["branch"] != state.branch
                    or state.branch != ps._current_branch(repo)):
                raise Error("program checkout no longer matches its milestone and branch")
            return row
    raise Error("checkout missing from program queue")


def turn(queue):
    return next((row for row in queue["tracks"] if not row.get("landing")), None)


def require_turn(queue, row):
    owner = turn(queue)
    if owner != row:
        raise Error("waiting for " + owner["milestone"] if owner else "program queue closed")


def files(repo, *, syncing=False):
    if __package__:
        from . import build_state
    else:
        import build_state
    try:
        tasks = build_state._load_tasks(repo, ".project", repo / ".project")
    except build_state.BuildStateError as error:
        raise Error(str(error)) from error
    if syncing and any(task.status == "in-progress" for task in tasks):
        raise Error("complete build before synchronizing a running dispatch")
    return sorted({path for task in tasks if task.status != "withdrawn" for path in task.files})


def gate(repo, action):
    """Called by the normal build and ship entry points, including retries."""
    path = registry(repo) if (repo / ".git").exists() else None
    if path is None or not path.exists():
        state = repo / ".project/STATE.md"
        if state.is_file():
            text = ps._read_real_file(state, "STATE.md")
            if " — inspect — parallel build opened for " in text:
                active = ps._state_from_text(text)
                marker = f" — inspect — parallel build opened for {active.milestone}"
                if active.phase != "shipped" and any(line.endswith(marker) for line in text.splitlines()):
                    raise Error("missing program queue, restore the original checkout")
        return
    with ps._state_lock(path.parent):
        queue = ps._read_json(path)
        if turn(queue) is None and queue["tracks"][-1]["root"] == str(repo):
            return
        row = current(repo, queue)
        if action == "build":
            claimed = files(repo)
            for other in queue["tracks"]:
                if other != row and not other.get("landing"):
                    overlap = _common.overlapping_paths(claimed, other["files"])
                    if overlap:
                        raise Error(f"file ownership conflict with {other['milestone']}: {overlap}")
            if claimed != row["files"]:
                row["files"] = claimed
                ps._write_json(path, queue)
        elif action == "ship":
            require_turn(queue, row)
            state = ps.load_state(repo)[0]
            remote = f"refs/remotes/origin/{state.default_branch}"
            if not row["synced"] or git(repo, "rev-parse", remote) != row["base"]:
                raise Error("run program sync before final verification")
        else:
            raise Error("finish the parallel program queue before " + action)


def clean(repo):
    if git(repo, "status", "--porcelain"):
        raise Error("program operation requires a clean checkout")


def fetch(repo, state):
    ref = f"refs/heads/{state.default_branch}"
    git(repo, "fetch", "origin", f"{ref}:refs/remotes/origin/{state.default_branch}")
    return git(repo, "rev-parse", f"refs/remotes/origin/{state.default_branch}")


def open_track(repo, queue, args):
    state, text, _ = ps.load_state(repo)
    project = repo / ".project"
    if state.phase not in ("inspect", "define", "research", "decide", "plan", "build") or not state.milestone:
        raise Error("open requires an active program milestone before ship")
    if not state.branch or state.branch != ps._current_branch(repo):
        raise Error("open requires the bound milestone branch")
    if any(os.path.lexists(project / name) for name in ("next", "MEMBERS.md", "build/members.json")):
        raise Error("parallel builds require a single repository without saved lookahead")
    if not args.checkout or not args.checkout.is_absolute() or not args.milestone:
        raise Error("open requires --milestone SLUG and --checkout ABSOLUTE-PATH")
    target = args.checkout.resolve()
    if os.path.lexists(args.checkout) or repo in target.parents:
        raise Error("use a new checkout outside the primary")
    clean(repo)
    ps._require_owned(repo)
    pending_answer = ps._pending_discussion_block(repo, state.phase)
    if pending_answer:
        raise Error(pending_answer)
    source = ps._read_real_file(project / "ROADMAP.md", "ROADMAP.md")
    active = roadmap.milestone_block(source, state.milestone)
    selected = roadmap.milestone_block(source, args.milestone)
    rows = queue["tracks"]
    if rows and (current(repo, queue) != rows[0] or rows[0].get("landing")):
        raise Error("open from the original active program checkout")
    if any(row["milestone"] == args.milestone for row in rows):
        raise Error("milestone already open")
    blocks = roadmap.roadmap_blocks(source)
    shipped = {b["id"] for b in blocks if b["fields"]["Status"][1] == "shipped"}
    missing = set(roadmap.dependency_ids(selected)) - shipped
    if missing:
        raise Error(f"unshipped dependencies: {sorted(missing)}")
    if (state.branch != f"gsd-path/{active['id']}" or selected["title"] != args.milestone
            or len({b["id"] for b in blocks}) != len(blocks)):
        raise Error("roadmap identity mismatch")
    pending = [b["title"] for b in blocks if b["fields"]["Status"][1] == "pending"]
    if pending[:len(rows[1:])+1] != [r["milestone"] for r in rows[1:]] + [args.milestone]:
        raise Error("open consecutive pending milestones in roadmap order")
    lines = source.splitlines(keepends=True)
    roadmap.replace_field(lines, active["start"], active["end"], "Status", {"active"}, "pending")
    board = roadmap.activate_milestone("".join(lines), args.milestone)
    branch = f"gsd-path/{selected['id']}"
    template = ps._read_real_file(args.template or ps._state_template(), "state template")
    fresh = ps._lookahead_state_text(text, state, args.milestone, template)
    fresh = ps._set_frontmatter(fresh, {"branch": branch}).replace("lookahead track accepted", "parallel build opened")
    ps._state_from_text(fresh)
    artifacts = {name: ps._read_real_file(project / name, name) for name in ("CHARTER.md", "SYNTHESIS.md")}
    artifacts.update({"STATE.md": fresh, "ROADMAP.md": board})
    base = fetch(repo, state)
    git(repo, "merge-base", "--is-ancestor", base, "HEAD")
    prior = ps._run_git(repo, "show", f"{base}:.project/STATE.md", check=False)
    if prior.returncode == 0:
        old = ps._state_from_text(prior.stdout)
        if old.phase != "shipped" or old.project != state.project:
            raise Error("default branch already has an active pipeline or different project")
    if git(repo, "ls-remote", "--heads", "origin", f"refs/heads/{branch}"):
        raise Error(f"remote milestone branch already exists: {branch}")
    if git(repo, "diff", "--name-only", base, "HEAD", "--", ".gsd-path"):
        raise Error("commit the same Path runtime to the default branch before parallel builds")
    if not rows:
        rows.append(dict(root=str(repo), branch=state.branch, milestone=state.milestone,
                         base=base, synced=False, files=files(repo) if state.phase == "build" else []))
    # Independent object stores also isolate task branches and authorization refs.
    cloned = _common.run_git(repo, "clone", "--no-local", "--branch", state.default_branch,
                             "--", git(repo, "remote", "get-url", "origin"), str(target))
    if cloned.returncode:
        raise Error(f"could not clone origin into {target}, check access and the checkout path")
    if git(target, "rev-parse", "HEAD") != base:
        raise Error("default branch moved during clone, inspect the retained checkout")
    for key in ("user.name", "user.email"):
        value = ps._run_git(repo, "config", "--get", key, check=False).stdout.strip()
        if value:
            git(target, "config", key, value)
    git(target, "switch", "-c", branch)
    ps._write_json(ps._git_path(target, LINK), {"owner": str(registry(repo))})
    folder = target / ".project"
    folder.mkdir(exist_ok=True)
    ps._track_root(target, ".project")
    for name, body in artifacts.items():
        ps._atomic_write(folder / name, body)
    git(target, "add", "--", ".project")
    git(target, "commit", "-m", f"router: open parallel milestone {args.milestone}")
    rows.append(dict(root=str(target), branch=branch, milestone=args.milestone,
                     base=base, synced=False, files=[]))
    return {"status": "opened", "checkout": str(target), "branch": branch, "phase": "inspect"}


def run(args):
    repo = ps._repo_root(args.repo)
    if args.operation == "propose":
        gate(repo, "proposing a roadmap")
        return propose(repo, args.brief, landing=getattr(args, "landing", None))
    path = registry(repo)
    with ps._state_lock(path.parent):
        queue = ps._read_json(path) if path.exists() else {"tracks": []}
        if args.operation == "list":
            owner = turn(queue)
            tracks = []
            for row in queue["tracks"]:
                if row.get("landing"):
                    tracks.append({**row, "phase": "shipped", "status": "done", "waiting_for": None})
                    continue
                state = ps.load_state(Path(row["root"]))[0]
                tracks.append({**row, "phase": state.phase, "status": state.status,
                               "waiting_for": owner["milestone"] if owner and owner != row else None})
            return {"ship_turn": owner and owner["milestone"], "tracks": tracks}
        if args.operation == "open":
            if queue["tracks"] and not turn(queue) and queue["tracks"][-1]["root"] == str(repo):
                queue = {"tracks": []}
            result = open_track(repo, queue, args)
        else:
            row = current(repo, queue)
            require_turn(queue, row)
            state = ps.load_state(repo)[0]
            if args.operation == "finish":
                if state.phase != "shipped":
                    raise Error("finish requires verified integration")
                proof = ps._completion_status(repo, state.json(), ".project")
                if proof["status"] != "verified":
                    raise Error("finish requires verified integration: " + proof["reason"])
                row["landing"] = proof["proof"]["landing"]
                owner = turn(queue)
                result = {"status": "integrated", "next": owner and owner["root"]}
            else:
                result = synchronize(repo, queue, row, state)
        ps._write_json(path, queue)
        if not turn(queue) and path != ps._git_path(repo, QUEUE):
            ps._write_json(ps._git_path(repo, QUEUE), queue)
            ps._git_path(repo, LINK).unlink()
        return result


def synchronize(repo, queue, row, state):
    """Bring in only upstream product paths and immutable archives before final Verify."""
    clean(repo)
    if state.phase not in {"build", "ship"} or state.archive:
        raise Error("sync requires build or ship before archive preparation")
    head = git(repo, "rev-parse", "HEAD")
    pending = row.pop("pending_sync", None)
    if pending and head != pending["head"]:
        if (head != pending["merge"] or
                git(repo, "rev-list", "--parents", "-1", head).split() != [head, pending["head"], pending["base"]]):
            raise Error("milestone moved during sync")
        row.update(base=pending["base"], synced=True)
    latest = fetch(repo, state)
    if latest == row["base"]:
        git(repo, "merge-base", "--is-ancestor", latest, head)
        if not row["synced"] and any(item.get("landing") for item in queue["tracks"]):
            raise Error("missing the previous milestone landing on the default branch")
        row["synced"] = True
        return {"status": "current", "head": head}
    owned = files(repo, syncing=True)
    previous = [r for r in queue["tracks"] if r.get("landing")]
    for item in previous:
        git(repo, "merge-base", "--is-ancestor", item["landing"], latest)
    git(repo, "merge-base", "--is-ancestor", row["base"], latest)
    git(repo, "merge-base", "--is-ancestor", row["base"], head)

    def changed(tip):
        return set(git(repo, "diff", "--name-only", "--no-renames", "-z",
                       row["base"], tip).split("\0")) - {""}

    # Only a proven predecessor can supply new pipeline history.
    trusted = previous[-1]["landing"] if previous else row["base"]
    if git(repo, "diff", "--name-only", trusted, latest, "--", ".project"):
        raise Error("program files changed outside the verified landing, review the default branch")
    incoming = changed(latest)
    product = {p for p in incoming if not p.startswith(".project/") or p == ".project/LESSONS.md"}
    archives = {p for p in incoming if p.startswith(".project/archive/")}
    overlap = _common.overlapping_paths(sorted(product | archives), sorted(changed(head) | set(owned)))
    if overlap:
        raise Error(f"default branch changed owned paths, replan before sync: {overlap}")
    if any(p.startswith(".gsd-path/") for p in product):
        raise Error("runtime changed, review the runtime pin before sync")
    if archives.intersection(git(repo, "ls-tree", "-r", "--name-only", "-z", head, "--",
                                 ".project/archive").split("\0")):
        raise Error("upstream changed an existing archive")
    local = ps._read_real_file(repo / ".project/ROADMAP.md", "ROADMAP.md")
    board = local
    if previous:
        for name in ("CHARTER.md", "SYNTHESIS.md"):
            if git(repo, "show", f"{latest}:.project/{name}") != git(repo, "show", f"{head}:.project/{name}"):
                raise Error(f"upstream changed {name}, replan before sync")
        board = ps._run_git(repo, "show", f"{latest}:.project/ROADMAP.md").stdout
        if roadmap.roadmap_contract(board, state.milestone) != roadmap.roadmap_contract(local, state.milestone):
            raise Error("milestone scope changed upstream, replan before sync")
        lines = board.splitlines(keepends=True)
        for item in previous:
            block = roadmap.milestone_block(board, item["milestone"])
            if block["fields"]["Status"][1] != "shipped" or "gsd-path/" + block["id"] != item["branch"]:
                raise Error("landing lacks the expected shipped roadmap entry")
            if "Integrated" in block["fields"]:
                roadmap.replace_field(lines, block["start"], block["end"], "Integrated",
                                      {"null", item["landing"]}, item["landing"])
        board = roadmap.activate_milestone("".join(lines), state.milestone)
    # Build the merge in a disposable index. Neither a failed check nor a
    # checkout collision can leave a half-applied merge in the live index.
    with tempfile.TemporaryDirectory() as tmp:
        env = dict(_common.git_environment(), GIT_INDEX_FILE=str(Path(tmp) / "index"),
                   GIT_LITERAL_PATHSPECS="1")

        def staged(*args, data=None):
            result = _common.run_git(repo, *args, input=data, env=env)
            if result.returncode:
                raise Error(result.stderr or "program merge failed")
            return result.stdout.strip()

        staged("read-tree", head)
        if product or archives:
            staged("restore", "--staged", "--source=" + latest, "--pathspec-from-file=-",
                   "--pathspec-file-nul", data="\0".join(sorted(product | archives)) + "\0")
        blob = staged("hash-object", "-w", "--stdin", data=board)
        staged("update-index", "--add", "--cacheinfo", "100644", blob, ".project/ROADMAP.md")
        tree = staged("write-tree")
        merge = staged("commit-tree", tree, "-p", head, "-p", latest,
                       "-m", "router: synchronize parallel milestone " + state.milestone)
    if git(repo, "rev-parse", "HEAD") != head:
        raise Error("milestone moved during sync")
    # The queue and Git ref cannot move atomically. Record the exact merge
    # before advancing the branch so a retry can recognize either endpoint.
    row.update(synced=False, pending_sync=dict(head=head, merge=merge, base=latest))
    ps._write_json(registry(repo), queue)
    git(repo, "merge", "--ff-only", "--no-overwrite-ignore", merge)
    del row["pending_sync"]
    row.update(base=latest, synced=True)
    return {"status": "synchronized", "head": merge, "base": latest}


def _require_landing(repo, sha, ref):
    if ps._optional_rev(repo, f"{sha}^{{commit}}") != sha or not ps._is_ancestor(repo, sha, ref):
        raise Error("a finished program only grows: landing SHA is not an ancestor of the fetched default branch")


def landed_history(repo, baseline, candidate, *, reslice=False):
    if __package__:
        from . import check_handoffs
    else:
        import check_handoffs
    ref, landed_roadmap = baseline
    kept = [".project/" + name for name in ("SYNTHESIS.md", "MEMBERS.md", "archive")]
    changed = set()
    for comparison in ((ref, "HEAD"), ("--cached", ref), (ref,)):
        changed.update(git(repo, "diff", "--name-only", "--no-renames", "-z", *comparison,
                           "--", *kept).split("\0")[:-1])
    matched = roadmap.shipped_integrated_prefix(landed_roadmap, candidate)
    if matched is None:
        raise Error("restore the ROADMAP.md history that the default branch has landed")
    filled_prefix, filled_sha = matched
    if filled_sha is not None:
        _require_landing(repo, filled_sha, ref)
    appendix = candidate[len(filled_prefix):]
    added = appendix.splitlines()
    entry = next(filter(None, added), None)
    lessons = ps._optional_real_file(repo / ".project/LESSONS.md", "LESSONS.md") or ""
    settled = ps._run_git(repo, "show", f"{ref}:.project/LESSONS.md", check=False).stdout
    try:
        correction = check_handoffs.validate_charter_correction(repo, base_rev=ref)
    except check_handoffs.HandoffError as error:
        raise Error(
            f"a finished program only grows: restore the history that the default branch has landed (charter correction: {error})"
        ) from error
    rows = roadmap.roadmap_blocks(appendix)
    if reslice:
        for row in rows:
            if row["fields"].get("Status", (0, ""))[1] != "abandoned":
                continue
            archive = row["fields"].get("Archive", (0, ""))[1]
            slug = roadmap.normalized_slug(row["title"])
            if archive != f".project/archive/{row['id'][1:]}-{slug}":
                raise Error("restore the landed archive and the abandonment checkpoint")
            checkpoint = git(repo, "log", "-1", "--format=%H", "--", archive)
            if not checkpoint:
                raise Error("restore the landed archive and the abandonment checkpoint")
            parent = check_handoffs._commit_file(repo, f"{checkpoint}^", ".project/ROADMAP.md") or ""
            record = git(repo, "show", f"{checkpoint}:.project/STATE.md")
            if (not any(event.startswith(f"milestone abandoned: {slug}; archive: {archive};")
                        for phase, event in ps._build_recovery()._events(record) if phase == "roadmap")
                    or ps._optional_rev(repo, f"{ref}:{archive}")
                    or ps._optional_rev(repo, f"{checkpoint}^:{archive}")
                    or not ps._optional_rev(repo, f"{checkpoint}:{archive}")
                    or git(repo, "log", "-1", "--format=%s", checkpoint) != f"build: abandon milestone {slug}"
                    or not any(old["id"] == row["id"] and old["fields"].get("Status", (0, ""))[1] == "active"
                               for old in roadmap.roadmap_blocks(parent))
                    or git(repo, "diff", "--name-only", checkpoint, "--", archive)
                    or git(repo, "diff", "--cached", "--name-only", checkpoint, "--", archive)):
                raise Error("restore the landed archive and the abandonment checkpoint")
            changed = {path for path in changed if not path.startswith(archive + "/")}
    allowed = {"pending", "active", "abandoned"} if reslice else {"pending"}
    if (appendix and not filled_prefix.endswith("\n") and not appendix.startswith(("\n", "\r\n"))
            or entry and not roadmap.ROADMAP_HEADING_RE.fullmatch(entry)
            or "## Milestones" in map(str.rstrip, added)
            or any(row["fields"].get("Status", (0, ""))[1] not in allowed for row in rows)
            or not reslice and any(row["fields"].get(key, (0, ""))[1] != "null"
                                   for row in rows for key in ("Archive", "Integrated"))
            or lessons != settled and (not lessons.startswith(base := settled.rstrip())  # Abandon strips the end.
                                       or base and not lessons[len(base):lessons.find("\n", len(base)) + 1].isspace()
                                       or lessons and b"\r" in (repo / ".project/LESSONS.md").read_bytes().replace(b"\r\n", b""))
            or "=> 100755" in git(repo, "diff", "--summary", ref, "--", ".project/LESSONS.md", ".project/ROADMAP.md")
            or changed
            or git(repo, "ls-files", "--others", "--", *kept)):
        raise Error("a finished program only grows: restore the history that the default branch has landed")
    if rows and not reslice:
        last = max(int(row["id"][1:]) for row in roadmap.roadmap_blocks(landed_roadmap))
        first = ps.next_program_number(repo, last)
        if any(row["id"] != f"M{first + index:03d}" for index, row in enumerate(rows)):
            raise Error("program extension milestone ids must be contiguous from the next available id")
    return appendix, correction


def validate_proposal(repo, state, *, brief=None, candidate=None, selected=None, reslice=False, landing=None, state_text=None):
    if __package__:
        from . import check_handoffs
    else:
        import check_handoffs
    if candidate is None and (not brief or not brief.is_absolute()):
        raise Error("propose requires --brief ABSOLUTE-PATH")
    project = repo / ".project"
    target = project / "ROADMAP.md"
    candidate_text = candidate
    if candidate_text is None:
        candidate_text = ps._extension_roadmap(target) if target.exists() else ""
    finished = ps._program_baseline(repo, state, reslice=reslice)
    if reslice:
        committed_map = check_handoffs._head_file(repo, ".project/ROADMAP.md") or ""
        if state.milestone and roadmap.program_terminal(committed_map):
            raise Error("extend a finished program with program propose")
    if reslice and state.milestone is None:
        committed = git(repo, "show", "HEAD:.project/STATE.md")
        prior = ps._state_from_text(committed)
        block = next((row for row in roadmap.roadmap_blocks(committed_map) if "gsd-path/" + row["id"] == state.branch), None)

        def abandonment(text):
            for phase, event in reversed(list(ps._build_recovery()._events(text))):
                if phase != "roadmap" or event in {"roadmap re-slice started", "roadmap started"}:
                    return None
                if event.startswith("milestone abandoned: "):
                    return event

        event = abandonment(committed)
        if (state.phase != "roadmap" or prior.phase != "roadmap" or prior.branch != state.branch
                or state.branch != ps._current_branch(repo) or not block or block["fields"]["Status"][1] != "abandoned"
                or not event or event != abandonment(state_text)
                or not event.startswith(f"milestone abandoned: {roadmap.normalized_slug(block['title'])}; archive: ")):
            raise Error("restore landed history and extend a finished program with program propose")
        if not finished:
            return
        abandoned = block["fields"]["Archive"][1]
        if (git(repo, "log", "-1", "--format=%s") != f"build: abandon milestone {roadmap.normalized_slug(block['title'])}"
                or not event.startswith(f"milestone abandoned: {roadmap.normalized_slug(block['title'])}; archive: {abandoned};")):
            raise Error("extend a finished program with program propose")
    if finished:
        baseline, original = finished
        appendix, _ = landed_history(repo, finished, candidate_text, reslice=reslice)
        if reslice:
            return
    elif candidate is not None:
        return
    else:
        original = None
    if (state.phase not in {"define", "roadmap"} or state.status != "active"
            or state.milestone or state.archive or not state.branch
            or state.branch != ps._current_branch(repo)):
        raise Error("proposal requires an unassigned program boundary on its bound branch")
    if (project / "intent/INTENT.md").exists() or (project / "next").exists():
        raise Error("proposal cannot replace approved intent or lookahead")
    for name in ("CHARTER.md", "SYNTHESIS.md"):
        if not ps._read_real_file(project / name, name).strip():
            raise Error(f"missing program input: {name}")
    if not original and state.phase != "roadmap":
        raise Error("approve a charter, research and decisions before a first roadmap")
    base_prefix = original
    if landing is not None:
        if not finished:
            raise Error("landing SHA requires a finished roadmap on the fetched default branch")
        base_prefix = roadmap.fill_shipped_integrated(original, landing)
        _require_landing(repo, landing, baseline)
    if candidate is None:
        appendix = ps._read_real_file(brief, "brief").strip() + "\n"
        prefix = base_prefix or "# Roadmap\n\n## Milestones\n\n"
        candidate = prefix + ("" if prefix.endswith("\n") else "\n") + appendix
    else:
        appendix = appendix.lstrip("\r\n")
    entries = roadmap.roadmap_blocks(appendix)
    if not entries or entries[0]["start"] or "gsd-path/" + entries[0]["id"] != state.branch:
        raise Error("first brief heading must match the next bound milestone ID")
    if selected and entries[0]["title"] != selected:
        raise Error("approve the first pending milestone on the bound branch")
    for entry in entries:
        if any(entry["fields"].get(key, (None, None))[1] != value for key, value in
               (("Status", "pending"), ("Archive", "null"), ("Integrated", "null"))):
            raise Error("only pending entries with null archive and integration may be proposed")
    roadmap.strict_sections(candidate)
    try:
        validated = check_handoffs.validate_roadmap(
            repo, candidate=candidate, extension_base=original, approval_state=state if selected else None,
        )["milestones"]
    except check_handoffs.HandoffError as error:
        raise Error(str(error)) from error
    if validated != [block["id"] for block in roadmap.roadmap_blocks(candidate)]:
        raise Error("all milestones must be validated in one Milestones section")
    if roadmap.select_lookahead(candidate).get("branch") != state.branch:
        raise Error("first pending milestone must be dependency-ready")
    return original, base_prefix, candidate, entries


def propose(repo, brief, *, landing=None):
    state = ps.load_state(repo)[0]
    target = repo / ".project/ROADMAP.md"
    original, base_prefix, candidate, entries = validate_proposal(repo, state, brief=brief, landing=landing)
    if target.exists() and ps._extension_roadmap(target) not in (original, base_prefix, candidate):
        raise Error("preserve the existing roadmap draft before proposing another")
    if state.phase == "define":
        ps.transition_state(repo, state.json(), {"phase": "roadmap"}, "program extension roadmap started")
    ps._atomic_write(target, candidate)
    return {"status": "awaiting-approval", "path": str(target),
            "milestones": [block["id"] for block in entries]}
