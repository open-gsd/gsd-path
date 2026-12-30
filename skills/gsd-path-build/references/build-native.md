# Native dispatch and build recovery

Read only when no owner-supplied child command exists, a driver receipt requires
manual recovery, or the wave uses verify-only review. Entry and bookkeeping
preconditions remain in the build skill. Do not repeat a proven driver step.

## Wave loop

For each `## Wave N` in PLAN.md order (a wave's tasks are the task files whose
`wave` equals N):

**Dispatch driver.** Steps 1–5 below are deterministic, and the bundled
`scripts/dispatch_driver.py` runs them: recover, settle exited coders, the
bookkeeping checkpoint, `ready`, brief lint, `prepare-task`, `activate-task`,
one child per ready task, then Verify in a reproduced sidecar of the task's
work (the serial sidecar, or for a parallel isolate a sidecar of its working
tree, so an index-reading Verify sees the task's changes whatever the round
size — member Verifies keep the member sidecar), Log append, `land`,
`verify-record`, and `retire` in task-id order. Prefer it whenever the owner
supplies a child command (a headless CLI that reads the brief on stdin, for
example `claude -p --output-format json ...` or `codex exec --json ...`; the
owner's flags own the child's permissions):

```text
python3 <absolute dispatch_driver.py> round --repo <absolute primary> --wave <N> \
  --child-command '<owner command>' [--wait <owner seconds>] \
  [--child-timeout <owner seconds>]
```

Use the absolute `dispatch_driver.py` from the active installed
`gsd-path-build` skill when orchestrating a consuming project's build; that
copy resolves role briefs and templates from its own skill bundle. The
repository or npm package also supports the top-level `scripts/dispatch_driver.py`:
when a default is not beside that script, it resolves from the shipped
`skills/gsd-path` bundle. Explicit `--role-brief`, `--task-template`, and
`--template` paths override those defaults and must name existing files.

`round` owns the entry transition described in Preconditions and branch
binding, checkpointed as `build: start milestone`, and sets `build/blocked`
on a dependency deadlock or a blocked
recovery. Every other stop stays with the parent.

### When the host refuses worktrees

Before build entry, `round` tests the placements needed by the ready tasks.
Parallel tasks need both task and Verify directories. Member tasks need
their task directory and a bound directory when creating a bound checkout.
Project Verify places member copies beside the coordinator's Verify copy. Task preparation,
`verify`, `finish`, inspection preparation and collection, and
`prepare-final` check the repositories they need before changing state.
Ship checks direct integration before a merge or interrupted checkout cleanup.
It also checks each member before its direct merge or bound checkout removal.
Bootstrap checks before creating the GitHub repository, using a scratch
repository beside the requested checkout until a clone exists.
Each probe adds and removes a temporary Git worktree without checking
out files. Run `python3 <absolute isolation.py> probe-worktree --repo
<absolute checkout>` in the same host to check one repository. The default
placement is `verify`. Use `--placement task` or `--placement bound` to check
the other directories.

On `worktree-refused`, show the reason once and stop. The check leaves the
build unchanged and spends no task attempt. Never run an isolated check in
the user's checkout. If the disk is full, free space and retry. Otherwise
check both places Git needs to write. Git records each checkout under
`.git/worktrees` in the shared repository. Path puts the checkout files in a
separate folder. If that folder is blocked, set `GSD_PATH_WORKTREE_ROOT` to
a writable directory outside the repository before Path chooses the workspace.
Moving the checkout folder does not move Git's records.

The [Claude Code sandbox](https://code.claude.com/docs/en/sandbox-reference)
was reported to protect `.git/worktrees` from version 2.1.325 even with
`sandbox.filesystem.allowWrite`. Check the denied writes in `/sandbox`.
[Host-created worktrees](https://code.claude.com/docs/en/worktrees) use
their own branch and lifetime. They cannot substitute for Path's named
branches, recorded bases and retirement checks. Have the owner permit the
specific command where policy allows, or run that same command in an approved
terminal with access to both locations. Version 2.1.322 worked for the
reporter. If policy allows pinning a known working version, keep it fixed
during the milestone. Use the probe to confirm access on any version.

After restoring access, repeat the same command. Git may have removed a
temporary check folder but left its record or branch. Path cleans up its
own abandoned empty checks when possible. It leaves live checks, folders
with files and uncertain cases alone and tests access under a fresh name.
If the new check fails, the message lists what remains. Keep task and Verify
checkouts for normal recovery.

### Round results

Act only on the receipt.
`done` means every wave task landed — run
`review --wave <N> --cycle <C> --child-command '<owner command>' [--wait
<owner seconds>]` for step 6 at `full` or `deep` depth: it commits the start
record `wave-N.cycleC.started.json`, records the clean review base, creates one verify sidecar per lens, briefs one reviewer child
per lens with every task's base and landing commit, validates each file in
its sidecar, copies it to the canonical path, retires the sidecar, and only
after every lens settles concludes: a passing cycle with no panel is
checkpointed; with a panel configured (`panel_required: true`) run `panel
--wave <N> --cycle <C> --advertised <slugs> [--parent-slug <slug>]
--child-command '<owner command>'`, using the
[model-policy CLI contract](model-policy.md#cli-lifecycle). The panel command
resolves membership,
persists a skipped receipt or runs one panelist per family in its own
sidecar, merges the family files, and makes the single on-pass checkpoint;
`blocked` returns the `review_findings.py collect` grouping; when its
`skeptic_groups` is non-empty, `skeptics --wave <N> --cycle <C>
--child-command '<owner command>'` runs one read-only skeptic per locator in
its own sidecar at the review base, validates and collects each file, and
reruns the helper; then `fix-tasks --wave <N> --cycle <C>` writes one
lint-clean fix task per batch carrying the failed criteria and observations
verbatim, or returns `escalate` for structural blockers, skeptic groups, the
cycle cap, or an all-refuted ruling, which stay with step 7 and the user.
The driver never writes a `verify-only` file (`status: not-applicable`);
`in-flight` means call `round` again; `question` means answer from the
approved artifacts or the user, record it with `answer --task-id <id>
--answer '<answer> — <citation>'`, and call `round` again, which redispatches
the retained isolate; `blocked` names the task, reason, and output and leaves
an existing isolate in place. A model-selection rejection before launch creates
no isolate; follow the [model-policy contract](model-policy.md). For other
blocks, apply the recovery, retry, or plan-defect procedure in
steps 1–2 by hand, then call `round` again. The driver counts dispatches per
task per milestone and stops at `--max-attempts` (default 2: the first
dispatch plus this contract's one logged redispatch); owner token limits, when
supplied, gate every dispatch through the milestone's budget ledger. Do not repeat a step the receipt
already proves. Without a child command, dispatch through the runtime
dispatch contract and perform steps 1–5 by hand.

1. **Recover before dispatch.** Run `python3 <absolute isolation.py> recover
   --repo <absolute primary>`. It is read-only and proves every `done` task's
   landing commit from its exact stamped base (first-parent scan for
   `<task-id>: <task title>`, body `Task:`/`Base:`/`Files:`, the base task's
   declared path allow-list from the task file at that base, exact landing
   metadata, append-only task-file body, and
   patch equality with a retained task branch). Pending and `in-progress`
   tasks bypass landing-history proof and report retained resume state or
   `none`; failed and blocked tasks with retained isolation report
   `reconcile`. Act only on its verdicts;
   do not re-derive them in prose, rerun Verify on a proven commit, use an
   unanchored log grep, infer a SHA from `done`, or reset unknown work.
   - `attested`: an owner ruling stands in for the landing commit (see the
     block escalation below); treat it as landed and never redispatch.
   - `recovered`: the task is landed (`land` already stamped `status: done`
     and `base`). Retire a still-present task worktree with `isolation.py
     retire` only when the report shows it present, clean, and on the task
     branch. If the checkout directory is absent and `task_branch` remains,
     finish its proven interrupted retirement with `retire --branch
     <task_branch> --force --landed-commit <commit>`. This also clears a stale
     registration at that task's sidecar path after the landing proof passes;
     a locked registration fails without deleting the branch. Both absent is
     valid.
   - `resume`: continue from the returned `base`, `task_branch`, and worktree
     (the primary itself when no task branch exists); when the report shows
     the worktree absent, return the task to `pending` only when ownership is
     clear. When `dispatch_retry` is true, reuse the returned clean isolate,
     write fresh dispatch metadata and agent there, then dispatch; do not
     recreate it. When `landing_retry` is true, do not resume implementation
     or redispatch; rerun `land` against the returned isolate and base.
   - `reconcile`: do not resume implementation. Preserve the returned isolate
     evidence and follow the failed/blocked reconciliation in step 2.
   - `block` on a `done` task with reason `done but no landing commit proves
     it` or `done task has invalid base`: the work was committed outside
     `land`. Never repair history or task frontmatter by hand. Set
     `build/blocked`, present **Outcome** naming every such task, and ask the
     user for a ruling per task; put any suggested ruling text in its own
     fenced code block so it pastes cleanly. On an explicit ruling, run that task's Verify
     at HEAD, record it with `python3 <absolute build_state.py> verify-record
     --repo <absolute primary> --command <task Verify> --commit <HEAD>
     --result pass`, then run `python3 <absolute isolation.py> attest --repo
     <absolute primary> --task-file <task file> --ruling <ruling verbatim>`
     (add `--base <SHA>` only to repair an abbreviated or invalid recorded
     base). The helper stamps the task and creates the attestation commit
     itself; each one moves HEAD, so attest tasks one at a time and rerun
     `recover` afterwards.
     - Rewritten lineage: when every `done` task is rejected with `commit does
       not descend from its Base:` after a rebase or replay, the owner may run
       `python3 <absolute isolation.py> adopt-rebase --repo <absolute primary>
       --original-head <preserved original tip> --head <HEAD> --ruling
       "<ruling verbatim>"`, commit the receipt
       `.project/build/rebase-adoption.json` as `.project/` bookkeeping, and
       rerun `recover`. The original lineage must stay reachable: keep a local
       branch on the old tip until the milestone ships. Adopted tasks report
       `attested` with `provenance: owner-authorized-rebase`.
   - `block` with a `leftover` path: the task is landed, and that path is what
     a failed removal left of its isolate; it holds nothing that Git does not
     have. Do not set `build/blocked`. Stop with the returned reason; after
     the path is removed, rerun `recover`.
   - `block` for any other reason: set `build/blocked` with the returned
     reason and stop.
   - `none`: take no recovery action for that task.

2. **Prepare the ready set.** Run `python3 <absolute build_state.py> ready
   --repo <absolute primary>`. It is read-only: it validates every task's
   frontmatter against its dispatch metadata and the recovery report, then
   returns `ready` — the current wave's `pending` tasks whose dependencies are
   all `done`, each with `id`, `title`, `deps`, `files`, `task_file`, and
   `verify_heavy` — after proving that ready and `in-progress` tasks have
   disjoint `files`. Dispatch exactly the tasks it returns; do not select,
   order, or overlap-check tasks in prose. Readiness is continuous, not
   layered: a task becomes selectable the moment its last dependency lands,
   even while unrelated tasks still run, so rerun `ready` after each landing.
   Two tasks that each share a file with the same `done` task of an earlier
   wave never run together: `ready` returns one and holds the other until the
   first is `done`. The second then starts from a base that has the first
   landing, and the step 5 rerun of the earlier Verify checks both edits. A
   task with a retained isolate keeps its turn. A task that a `supersedes`
   field retires still counts: the superseding task never runs together
   with a task that shares a file with the superseded task.
   A `NEEDS-ORCHESTRATOR` block stays unselectable until its `Orchestrator
   answer` is recorded in the task Log and the task is back to `pending`.
   An all-done wave whose latest canonical review cycle has any blocked lens
   gates later waves: `ready` selects unfinished later tasks with a `## Review
   findings` section that depend on it, sets `current_wave` to the earliest
   repair wave, and adds `repair_for_wave` with the source wave. When no such
   repair remains, `ready` returns no tasks and adds `blocked_review` (`wave`,
   `cycle`, `waiting_waves`); a later passing canonical review cycle releases
   the waiting waves.
   `unreviewed_waves`, when present, lists earlier waves whose tasks are all
   `done` and that have no canonical review file. A repair wave is not
   listed: the next review cycle of its source wave judges it. `ready` reports
   the listed waves and does not hold the returned tasks: run step 6 for each
   listed wave before you dispatch.
   Its typed errors are the recovery rule:
   - `task-recovery-required`: for each listed failed or blocked task run
     `python3 <absolute build_state.py> reconcile --repo <absolute primary>
     --task-id <id>` and act on its `classification`. `proven-landed`: the
     task already landed at `landed_commit` and its frontmatter is stale —
     reconcile the task file to that landed state and checkpoint it.
     `resumable` or `reconcile`: apply the retry procedure below with the
     returned `history.candidates` as the rejected evidence. `blocked`: set
     `build/blocked` with the returned `reasons` and stop.
   - `dependency-deadlock`: set `build/blocked` with its `tasks` list and stop.
   - `ready-file-overlap` or `invalid-task-state`: a documented plan defect or
     drifted bookkeeping; repair it before a new clean base.
   A documented plan
   defect may be repaired against INTENT.md and SYNTHESIS.md and logged before
   a new clean base. A repair edits only the fields the lint or ruling named
   in the tasks it named — `files`, Verify, Interface contract text, Intent
   coverage rows, an ambiguous AC. It never adds, removes, splits, merges, or
   renames tasks, moves a task between waves, or rewrites another task's
   acceptance criteria; a defect that needs any of those sets `build/blocked`
   with the lint output and follows [build recovery](build-recovery.md) to
   plan, which owns the task inventory.
   A user ruling that changes a success criterion,
   constraint, or veto is not a plan defect: set `build/blocked`, do not
   rewrite the AC, and follow [build recovery](build-recovery.md) to
   `$gsd-path-define` to append INTENT.md
   `## Corrections` before plan re-gates. A task Log is not that record. One failed implementation gets one logged redispatch when
   its contract remains valid. Repeated failure, ambiguous ownership, a user
   ruling, or a dependency deadlock sets build state to `blocked` and stops.
   Concurrent tasks must have disjoint `files`; serialize overlapping fix
   tasks. A retry never reuses a rejected dirty worktree: first copy its
   validated append-only task Log delta into the primary task file, record the
   rejected diff's exact path set and hash, and checkpoint the block bookkeeping.
   After confirming every old change is task-owned, retire that exact worktree
   with `python3 <absolute isolation.py> retire --repo <absolute primary>
   --worktree <path> --branch <task_branch> --force --task-file <task path>`,
   then create the retry. If retirement was interrupted after removing the
   worktree, rerun the same command; the recorded failed or blocked task and
   its exact base prove the remaining branch before deletion. Create the retry
   from the new clean primary HEAD. A member task (`repo: <member>`) stays
   `pending` in the coordinator; its rejected attempt lives in the member
   sidecar. When the failure was environmental — the isolate could not build
   a Verify for reasons outside the product, and the coder fixed the
   environment inside the retained sidecar — do not re-isolate: rerun
   `python3 <absolute isolation.py> activate-member-task --repo <absolute
   primary> --member <member> --task-id <id> --reauthorize` after checking
   that the live copy's Log stayed append-only and the member base is
   unchanged; it re-arms the authorization the failed finish cleared, and the
   next `finish` runs the full Verify set once and lands (#461). A
   coordinator parallel task that the host dispatched has its own
   environmental path. When its Verify or a regression Verify fails, `finish`
   saves `verify.json`, clears the authorization, and keeps the isolate. It
   then saves `outcome: blocked` and a `failed_finish` marker in the attempt's
   `state.json`; the marker names the attempt, its base, and the hash of
   `verify.json`. Choose reauthorize or rejection before step 5's
   `deactivate-task`. When the cause was outside the product, fix the
   environment without a product edit, then run, with `isolation.py` from the
   installed build skill (a pinned runtime does not ship the driver that this
   command needs), `python3 <absolute isolation.py> activate-task
   --repo <absolute primary> --task-id <id> --reauthorize --reason
   "<the environmental cause>"`. The reason is required; a blank or placeholder
   reason is refused before any change. It is saved in the attempt's
   `state.json` before the authorization is created. The reason does not prove
   the cause, and no helper detects the cause: the operator is responsible for
   this decision. The command takes the agent, base, task file, branch, and
   worktree from the dispatch ledger, and requires the contract at that base
   with an append-only Log and the task branch still at that base. The next
   `finish` runs the full Verify set again and still refuses undeclared files.
   After an interruption, run the same command again; if it says that the task
   already has an authorization, run `finish`. A failed finish never calls it.
   From the failed `finish` until reauthorization, the coder's `verify` is
   unavailable, also when the environment is fixed, so do not tell the coder
   to run it. After reauthorization it works again; after `deactivate-task` it
   stays unavailable for that attempt. A coder never reauthorizes a task or
   decides the cause, and a `verify` result does not decide the cause.
   The full retry is required after a product failure, after
   `deactivate-task`, for a failure from before this marker existed (also one
   from an older pinned runtime), for a failure without a saved Verify
   failure, and for a task that `round` dispatched. Plain `activate-task`
   refuses a parallel task whose newest attempt at the same base is blocked,
   deactivated, or has a saved failed Verify; the full retry uses a new base. A serial task has no
   authorization ref; rerun `finish` after the environment is fixed. A
   product-failure rejection of that parallel task follows the full retry
   above: copy its Log, checkpoint it, and retire the isolate. A
   product-failure rejection of the member task follows its own full retry:
   copy the live copy's Log delta into the coordinator task file,
   checkpoint it, then retire the sidecar with `python3 <absolute isolation.py>
   retire-member-task --repo <absolute primary> --member <member> --task-id
   <id> --task-file <task path> --force`. It refuses until the committed task
   file holds that delta, and a rerun finishes an interrupted retirement. A
   copy that fails the append-only check holds no trusted delta: record your
   own rejection evidence in the coordinator task Log and checkpoint it, as for
   a coordinator diff rejection; retirement then reports `copy_rejected`. The
   next `prepare-task` creates the retry sidecar at the member bound tip. After
   resolving a recoverable `build/blocked` condition, use
   `pipeline_state.py transition` with the blocked state and bound branch as
   expected fields to set `build/active` and log the resolution. Checkpoint it
   through the bookkeeping rule before recording that new dispatch-round base.

3. **Isolate every task.** Checkpoint pending bookkeeping through the rule
   above, then record clean `HEAD` as
   this dispatch round's base — tasks dispatched in the same round share it;
   a later round unlocked by fresh landings records the later HEAD — and
   lint every ready task's brief with the bundled
   `scripts/check_task_briefs.py --repo <absolute repo root> --base <recorded
   base> --project-dir <routed project dir>` and re-check Intent coverage with
   `python3 <absolute check_handoffs.py> plan --repo <absolute repo root>`
   before creating any worktree; a lint or coverage failure is a documented plan
   defect — repair it against INTENT.md and SYNTHESIS.md, then re-establish
   the base. The brief lint is read-only and idempotent; it reports progress
   on stderr (one line every 20 tasks) and its stdout is exactly the result
   JSON. A host timeout that cut it off with no failure output is not a
   contract verdict — rerun it with a larger timeout and judge only the
   completed run. Then isolate each ready task with
   `python3 <absolute workflow_run.py> prepare-task --repo <absolute primary>
   --expected-head <recorded base> --task-id <id> --round-size <N>` where N is the
   number of tasks in this dispatch round. For a coordinator task, serial
   (`N=1`) returns the primary worktree and `task_branch: null` — the coder
   works on the bound branch.
   The runner also creates a named verification sidecar at this clean base
   before dispatch. Retain both helper results in the dispatch evidence.
   For a coordinator task, parallel (`N>=2`) creates a named
   `gsd-path-task/<id>` branch and linked worktree at that base; never a
   detached HEAD. Record dispatch through
   `python3 <absolute isolation.py> activate-task --repo <returned worktree>
   --base <recorded base> --task-id <id> --agent build_<id> --task-file
   <exact selected task-file path> [--task-branch <returned task_branch>]`.
   The helper sets `base`, `worktree`, `task_branch`, `status: in-progress`,
   and `agent` in the isolated task and records parallel build authorization.
   Do not edit those fields directly. Do not commit this dispatch state: it lands
   inside the task's own commit, and `recover` derives it from the task
   branch and worktree meanwhile. The primary stays clean during a parallel
   round. Do not append a dispatch Log entry: the isolated task later appends
   at that location, and two parallel appends make the cherry-pick ambiguous. Reuse a retained worktree only when
   its recorded base, branch, and task agree exactly.
   A member task (`repo: <member>`) returns `mode: member` from
   `prepare-task`: a member sidecar at the member bound tip, with no
   coordinator verify sidecar. Record its dispatch with `python3 <absolute
   isolation.py> activate-member-task --repo <absolute primary> --member
   <member> --task-id <id> --agent build_<id> --task-file <exact task-file
   path> --base <recorded base>`. It writes the live task copy (returned as
   `copy`) inside the member sidecar; the coordinator task file stays
   unchanged. Brief the coder with the member sidecar root and that live copy
   as its task file, plus the coordinator's INTENT.md. Step 5's `finish` lands
   it in the member and records it in the coordinator.

4. **Dispatch the round.** Following the local runtime dispatch contract,
   spawn one implementation-capable child per task with deterministic logical
   task name `build_<task_id>`.
   Its brief contains the absolute isolated-worktree root, coder role, task
   file, task template, and the absolute INTENT.md path in the coordinator for
   member tasks or in that worktree for coordinator tasks.
   For a coordinator task, also give it one `Verify command:` line with the
   exact command `python3 <absolute dispatch_driver.py> verify --repo
   <absolute primary> --task-id <id>`. Use the driver from the installed
   build skill, because a pinned runtime does not ship it, and the
   coordinator's primary, not the isolate. Quote each path that has a space.
   Never give this line to a member task's coder: the command refuses member
   tasks, and the coder runs the Verify text by hand. The driver's own briefs
   follow these rules.
   Generate the coder's intent view with `python3 <absolute task_context.py>
   --repo <absolute coordinator root for member tasks, otherwise isolated-worktree>
   --task <absolute live task copy for member tasks, otherwise isolated task file>` and include
   its output in the brief. The helper preserves all global rules and falls
   back to full intent when projection is ambiguous. Never summarize it by hand.
   Add no hidden implementation context; repair a
   defective task contract before establishing the round base. Run ready work
   up to capacity. Verify commands marked `Heavy: yes` (`verify_heavy` in the
   ready set) run one at a time across every concurrent task, including the
   step 5 rerun; light ones are unconstrained. `verify_heavy` is also true
   when step 5 reruns a heavy Verify of an earlier task. Do not wait for the whole
   round before unlocking dependents: each task landing in step 5 re-opens
   step 2, and a newly ready
   task dispatches in a fresh round at the current clean HEAD while unrelated
   tasks still run. The wave advances to review only when every wave task is
   `done`.

5. **Verify and land serially as results arrive.** A coder returns only
   `ready` or `blocked`; it never owns frontmatter or Git. Process each
   completion when it lands — never wait for slower in-flight tasks first;
   when several results wait, land them in task-id order.

   - For a `ready` coordinator task, compare the complete worktree diff to
     `base`. Permit only declared `files` plus append-only Log changes in that
     task file. Include additions, deletions, renames, and binary changes; an
     unexpected path blocks before any product commit.
   - For a `ready` member task, compare the complete member sidecar diff to the
     returned `member_base`. Permit only declared `files`, including additions,
     deletions, renames, and binary changes. Separately check the returned live
     task `copy` against the coordinator task contract for an append-only Log.
     An unexpected path or Log change blocks before any product commit.
   - For a returned `ready` coder, run `python3 <absolute dispatch_driver.py>
     finish --repo <absolute primary> --task-id <id>`. This action works with
     native child tools; no child command is needed. It reproduces serial work
     in its prepared sidecar, runs authoritative Verify, records exact output,
     lands through `isolation.py`, records eligible ledger evidence, and retires
     the isolate. Authoritative Verify is the task's own Verify, then the
     Verify of each `done` task of an earlier wave, in the same repo, that
     shares a declared file with this task. `finish` selects those commands;
     never select them by hand. An earlier command does not run again in two
     cases only: it is identical to the own Verify, or the own Verify is the
     unchanged Verify that `fix-tasks` wrote from the task's `deps` and the
     command belongs to one of them. A Verify that only contains the command
     text does not replace the rerun. A failed earlier-task Verify blocks the landing as a
     failed own Verify does. The receipt (`regressions`) and the task Log
     entry `orchestrator regression Verify of <task id>` name the earlier
     task. The ledger records only the own command.
     A plan-approved `supersedes` field retires the Verify of each earlier
     task that it names: `finish` does not run that Verify for the task, or
     for a task that lands after the task is `done`. The receipt (`retired`)
     and the task Log entry `orchestrator regression Verify of <task id>
     retired: superseded by <task id>` name both tasks. When the generated
     Verify of a fix task loses only the copy of a retired Verify, the
     `retired` entry has the key `part` and the Log entry is `orchestrator
     regression Verify of <fix task id>: part of <task id> retired:
     superseded by <task id>`. The superseding
     task inherits the role of each task that it names, also through a
     chain: after it is `done`, its Verify runs in the place of the retired
     Verify for each later landing that shares a file with a superseded
     task, also in its own wave. The Log entry is `orchestrator regression
     Verify of <task id> (supersedes <task id>)`.
     A `landed` receipt proves those steps; do not run them again
     or author another implementation narrative. A `cleanup_warning` on a
     landing means only that the isolate was not removed: the task is landed,
     and the next `round` or `finish` checks the isolate again. A blocked receipt preserves
     its failure evidence and follows the recovery rule, never a manual bypass.
     Keep the pre-finish declared-path check above. Each landing re-opens step 2
     so ready dependents can run while unrelated children remain in flight.
   - A block whose Log delta leads with `NEEDS-ORCHESTRATOR:` is a contract
     question, not a failure. When the approved artifacts (PLAN.md,
     INTENT.md, SYNTHESIS.md, and the Interface contracts of every involved
     task) pin exactly one answer, append `Orchestrator answer: <answer> —
     <artifact citation>` to the task Log, return the task to `pending`,
     checkpoint the bookkeeping, and let a later layer redispatch it; a question
     redispatch never consumes the failed-implementation redispatch. When the
     runtime's structured layer exposes a blocking ask/reply channel, relay
     the answer through it with the worker held alive per the runtime
     dispatch contract instead of redispatching. A dispatch-driver question
     keeps the isolate active: record the answer with `dispatch_driver.py
     answer`, and the next `round` redispatches that same isolate. When
     the artifacts admit more than one reading, ask the user through an
     interactive user-input tool when available, record the ruling verbatim
     as the answer, and repair the task contract as a documented plan defect
     when the ruling changes it — except a ruling that changes a success
     criterion, constraint, or veto, which follows the define-Corrections
     path above. A question block creates no product commit
     and preserves the isolated worktree under the same retirement rule. Before
     changing its canonical bookkeeping, revoke a parallel isolate's active
     dispatch with `python3 <absolute isolation.py> deactivate-task --repo
     <isolated worktree> --task-id <id> --task-branch <task_branch>`.
   - A blocked report, invalid diff, or failed Verify creates no product
     commit. Validate and copy the isolated task's append-only Log delta once;
     it is the coder's sole block/implementation narrative. Add orchestrator
     evidence only for a distinct diff or Verify rejection. Before changing the
     task to `blocked` or `failed`, revoke a parallel isolate's active dispatch
     with `python3 <absolute isolation.py> deactivate-task
     --repo <isolated worktree> --task-id <id> --task-branch <task_branch>`.
     Choose reauthorize (step 2) or rejection first: this command saves
     `deactivated_at` in the attempt under the driver lock, then clears the
     authorization. After it, the attempt cannot be reauthorized, and only the
     full retry is left. If it reports that the lock is held, or that the
     rejection was not saved, the authorization did not change; run it again.
     A member task keeps `pending` instead; follow the member retry in step 2.
     Then update and checkpoint the bookkeeping and apply the recovery
     rule. Preserve the isolated worktree unless and until the explicit clean
     retry-retirement procedure in step 2 owns and removes it.

6. **Review the wave.** The build orchestrator owns wave reviews; ship never
   runs them. Only after every wave task is done, read the wave's
   `Review depth` from PLAN.md (default `full`). At `full` or `deep` the
   dispatch driver's `review` action performs the sidecar, brief, validate,
   collect, and retire work of this step; perform it by hand only without a
   child command.
   - `full`: spawn one independent reviewer using deterministic logical task
     name `review_wave_<wave>_cycle_<cycle>`. Supply every task path, its
     recorded base and proven landing commit, the reviewer role, and
     wave-review template, and the absolute INTENT.md path.
     When INTENT selects quick lane and PLAN has one full wave, also assign
     final scope: supply PLAN.md's Surface contract and the recorded review HEAD.
     The same reviewer checks all success criteria and any remaining walkthrough
     in this pass, records `Review scope: final` and `Reviewed HEAD`, and adds
     Surface/Check/Observed fields to each surface criterion. Reuse recorded
     command evidence when it already proves the named walkthrough; execute
     only missing checks. Ship can then derive FINAL.md without another reviewer.
     Record current clean primary HEAD as the review collection base. Create
     a fresh review sidecar there; the serial task verification sidecar belongs
     to the earlier task base and cannot be collected after landing.
     Use `python3 <absolute isolation.py> isolate-verify --repo <absolute primary>
     --base <recorded review base> --name wave-<N>-cycle-<C>`. Each task's
     recorded base and landing commit still define its isolated review diff.
     Keep primary HEAD fixed until collection completes. Brief the
     recorded isolated Verify output per task (the Log entry the
     orchestrator appended at landing). The reviewer must not re-run that
     command or PLAN.md's project Verify. The reviewer
     stages `.project/review/wave-N.cycleC.md` there; the
     orchestrator validates it, atomically copies it to the primary canonical
     path, and only then retires that sidecar with `retire`.
   - `deep`: require an explicit user request for adversarial review recorded
     in INTENT.md. Risk alone does not authorize it; without the request,
     return the plan to its owner for `full` review selection before dispatch.
     Spawn two independent reviewers in parallel, each with a fresh
     isolated context and its own verify sidecar from `isolate-verify` at the
     recorded review base (`--name wave-<N>-cycle-<C>-contract` and
     `wave-<N>-cycle-<C>-adversarial`). Supply both every task path, its
     recorded base and proven landing commit, the reviewer role, and the
     wave-review template, and the absolute INTENT.md path. The contract lens —
     logical task name `review_wave_<wave>_cycle_<cycle>_contract` — does the
     full review: apply each task's `commit^..commit` product patch to the
     recorded base, check the recorded Verify plus the isolated diff, and
     check every acceptance criterion,
     owned INTENT success criterion, and interface contract. The adversarial
     lens — logical task name
     `review_wave_<wave>_cycle_<cycle>_adversarial` — exercises failure paths
     required by the agreed contract. Every blocker needs a named unmet
     requirement with checked evidence or missing required proof. Neither
     lens searches for improvements or expands the contract. Each stages its own file
     in its own worktree — `.project/review/wave-N.cycleC.contract.md` and
     `.project/review/wave-N.cycleC.adversarial.md`; the orchestrator validates
     each, atomically copies both to their primary canonical paths, and only
     then retires those sidecars. The wave passes only when both lenses
     return `pass`; any `blocked` lens blocks the wave, and both files'
     findings feed the fix-task batching in step 7.
   - A review file is written only during that cycle, at that cycle's recorded
     base, by the writer the selected depth names: a dispatched reviewer at
     `full` or `deep`, or the orchestrator at `verify-only`. Never backfill,
     split, rename, or reconstruct a review file for a cycle that already ran,
     and never write a placeholder verdict for a task that did not exist at
     that cycle. A missing or non-canonical earlier artifact is reported to
     the user; the
     only repair is a new review cycle at the current HEAD, which counts
     toward the cap.
   - `verify-only`: spawn no reviewer. The orchestrator writes
     `.project/review/wave-N.cycleC.md` itself from evidence it already
     holds — per task, the Verify evidence and the declared-files diff
     check — recording `Depth: verify-only`. Same command, same commit
     reuses the recorded pass: the task's Verify evidence is the ledger
     entry when `python3 <absolute build_state.py> verify-lookup --repo
     <absolute primary> --command <task Verify> --commit <landed commit>`
     returns `reuse: true`; otherwise run the command in an
     `isolate-verify --historical-task <task id>` sidecar at that commit, record it with
     `verify-record`, and use that result. A re-review after a fix cycle
     follows the same rule. It checks each acceptance
     criterion and each INTENT success criterion owned by the wave's tasks
     against that evidence and the diff; anything it cannot
     confirm from them is a finding, not a pass. Never spawn a review panel
     at `verify-only`.
   - After the canonical reviewer (or orchestrator-written
     `verify-only` file) is collected, run the optional review panel only
     for `full` and `deep`. Inspect advertised model slugs and run
     `python3 <absolute review_panel.py> resolve --plan <absolute PLAN.md>
     --intent <absolute INTENT.md> --advertised <comma slugs>
     --parent-slug <current model slug when known>
     --exclude-family <known canonical-reviewer family>`; repeat
     `--exclude-family` for every known parent and canonical-reviewer family,
     including all deep review lenses, before persisting the roster. Omit
     unknown identities. Also pass `--charter
     <absolute .project/CHARTER.md>` when that file exists. `status: off`
     continues with no current-cycle panel artifact. For `skipped`,
     persist the helper's exact JSON stdout as
     `.project/review/wave-N.cycleC.panel.skipped.json` and continue without
     a panel; do not translate or summarize the receipt. Exit 2 / `error`
     blocks the wave. `ready` requires that skipped-receipt path to be absent,
     then spawns one child per selected family with
     logical task name `review_wave_<wave>_cycle_<cycle>_panel_<family>`,
     the reviewer role in wave-panel mode, the wave-panel template, and the
     exact helper-returned model slug when the host advertises model
     selection. On `deep`, each panel brief is the adversarial lens only.
     Resolve model choices through the dispatch model-policy contract. Each child stages
     its family file in its own verify sidecar from `isolate-verify`
     (`--name wave-<N>-cycle-<C>-panel-<family>`); the parent validates
     those files and runs `python3 <absolute review_panel.py> merge --kind
     wave --wave <N> --cycle <C> --inputs <family files> --output
     <absolute .project/review/wave-N.cycleC.panel.md> --mode
     <detected|named>`. The canonical reviewer remains the only Wave verdict.
     Do not average panel findings into that verdict or auto-create fix
     tasks from preference findings.
   - After the canonical reviewer file (and each deep lens file) is
     on the primary path, run
     `python3 <absolute check_handoffs.py> wave --repo <absolute primary>
     --review <canonical wave-review path>`. A non-zero exit is a blocked
     wave, not a pass, including `verify-only`. Do not advance on helper
     failure.

7. **Fix or advance.** A valid canonical `pass` advances unless an
   actionable review-panel finding is waiting for a user ruling. On
   `blocked`, run `python3 <absolute review_findings.py> collect --repo
   <absolute primary> --wave <N> --cycle <C>`, adding one `--helper-failure
   "<helper and stderr>"` per bundled helper that exited non-zero in this
   cycle. The helper alone reads PLAN.md Config (`max_review_cycles`,
   `finding_skeptics`, `wave_budget`), the cycle's lens files, and every
   skeptic file of the wave; it groups blocking findings by criterion
   locator, collapses true duplicates, carries earlier refutations forward,
   separates structural blockers, batches fix groups by disjoint file scope,
   and reports `cap_reached`. Exit 2 blocks the wave. Never regroup,
   re-derive a locator, or re-decide refutation in model reasoning; act on
   the result in this order:
   - `structural_blockers` non-empty: a missing or invalid lens, panel, or
     skeptic artifact, a helper failure, or a finding that names no
     contract criterion never enters skeptic filtering. Keep it blocking
     through the ordinary blocked-wave handling — a fix task when applicable
     or `build/blocked` escalation otherwise.
   - `cap_reached` true: skip every branch below and use the cycle-cap
     escalation at the end of this step.
   - `skeptic_groups` non-empty: spawn one independent read-only skeptic
     per listed locator, concurrently up to the advertised child capacity,
     with logical task name
     `review_wave_<wave>_cycle_<cycle>_skeptic_<criterion_locator>`, the
     reviewer role in skeptic mode, the skeptic template, and its own verify
     sidecar from `isolate-verify`
     (`--name wave-<N>-cycle-<C>-skeptic-<criterion_locator>`) at the
     recorded review base. Brief each with the group's `locator`,
     `criterion` verbatim, every `observations` entry verbatim, the group's
     `tasks` files, their recorded bases and proven landing commits, and the
     absolute INTENT.md path. Each skeptic stages
     `.project/review/wave-N.cycleC.skeptic-<criterion_locator>.md` in its
     sidecar; validate each against the skeptic template, atomically copy it
     to the primary canonical path, then retire that sidecar. Rerun the
     helper; a locator refuted in an earlier cycle never gets a second
     skeptic, and the helper already routes it.
   - `all_refuted` true: stop and ask. Present **Outcome** with the blocked
     verdict and the refutation count, **Review** linking the lens and
     skeptic files, and **Next** listing `Re-run the review cycle with the
     skeptic files in the reviewer briefs (recommended — no finding survived
     scrutiny)` first, then `Open fix tasks from the findings anyway (an
     explicit ruling that overrides their refutations)`. A selected re-run
     consumes a cycle. After the user selects either option, record exact
     full HEAD, then use `pipeline_state.py transition` with the exact
     current phase, status, branch, and archive as expected and unchanged
     phase/status as the result. Append `wave <N> cycle <C> all-refuted
     ruling: <selected option verbatim>` to the STATE.md Log and require the
     returned position to remain `build/active`. Checkpoint STATE.md and the
     collected skeptic artifacts through the Bookkeeping checkpoint rule with
     subject `build: record wave <N> cycle <C> skeptic ruling`, body `Why:
     persist the all-refuted user ruling before acting`, and `Wave: <N>`. Do
     not start the selected review cycle or create, batch, or dispatch fix
     tasks until the checkpoint returns its commit. When the persisted ruling
     selects `Open fix tasks from the findings anyway`, the override set is
     every `refuted_groups` locator with its preserved `observations`; its
     governing refutation is the group's `skeptic` entry (the current
     cycle's file, or the earlier cycle's file for a same-evidence repeat).
     Add that set to `fix_groups` for batching. No other ruling re-admits
     refuted groups. Preserve their skeptic verdicts and eligibility
     history. After a crash, resume the recorded choice without asking
     again.
   - Otherwise batch `fix_batches` into complete fix tasks from the task
     template — one task per batch, never one per finding — each carrying
     its groups' failed criteria and observed evidence verbatim. Each batch
     is in one repo: a batch with `repo` is for that member and its fix task
     has `repo: <member>`; a batch without `repo` is for the coordinator. A
     finding whose source tasks are in two repos gives one batch for each
     repo. A group
     with `repeat` true is evidence its earlier fix failed, never a new
     finding; a re-review never spawns a duplicate fix task for a finding
     that a fix task not yet `done` already carries in the same repo. A
     repeat after its fix
     landed gets the next fix task. After a build recovery, a changed wave
     is reviewed again from cycle 1; the fix tasks and PLAN.md repair wave
     of the review that recovery set aside do not count for the new one.
     Write each fix task to `.project/tasks/` with `wave`
     set to the current wave or a newly appended `## Wave N` heading in
     PLAN.md before dispatch. Its dependencies include every source task of
     the batch that is in the same repo, and every landed fix task of the
     same source wave and repo that carried one of its findings; its Verify
     runs the Verify of those source tasks; its files are the batch files or a subset of them, never
     none. When a finding names a fix site outside the batch files, follow
     [build recovery](build-recovery.md) to plan, which adds a repair task
     with those files, the batch's `## Review findings` and the same
     dependencies; `repair-evidence` accepts that task. In
     `## Review findings`, use one
     `### <locator>` block per group, `Criterion: <verbatim criterion>`, and
     every observation verbatim. Run the repair through the same isolated
     layer loop, even when its appended wave repairs an earlier blocked wave.
     An appended repair wave has the highest wave number and still runs before
     the pending waves, because `ready` gates them on the blocked wave (step
     2). Do not renumber waves or move the repair wave.
     After landing, call `review_findings.py repair-evidence --repo <primary>
     --wave <source wave> --cycle <source cycle> --task <repair id>` and save
     its JSON as the repair evidence for the next review. The helper selects
     the batch by the repair's locators and repo, then validates
     the carried batch, original and repair landings, isolated product scope,
     unchanged source reports and reusable Verify. For a member repair it
     checks the product in the member repository, against the member commits
     and the member Verify record, and the receipt adds `member`,
     `member_base` and `member_commit`. Another change to the checked files
     is accepted only when it is the landing of a linked repair: a `done`
     task of the same repo that carries one of the repair's findings in
     `## Review findings`, with the same locator and criterion, and is
     joined to the repair by `deps`. A finding on an acceptance criterion of
     a fix task counts as the finding that this fix task carries with the
     same criterion; the same criterion text under another locator is
     another finding. Linked
     repairs in the repair base are in `earlier_repairs`. Linked repairs
     after the repair are in `later_repairs`; then the landing and the
     recorded Verify of the last one are the evidence, and `chain_files`
     lists the files checked from the repair base to the tip: those of the
     repair and of every later linked repair. From the repair base to the
     parent of the repair landing, no landing can change these files, also
     not a linked one. On success, brief the next
     original-wave review with this receipt and the reviewer role's
     **Re-review after a proven repair** contract. Reuse command evidence;
     the new review judges the repaired product against the original criteria.
     Preserve prior verdicts and source tasks. On helper rejection, resolve
     the evidence blocker rather than redispatching an already proven fix.
     When the blocker cannot be resolved, for example `repair base contains
     unlinked changes to original product` or `product changed after the
     repair landing` because a task that is not a linked repair changed the
     same files, run the next review cycle of the source wave in full at the
     current HEAD, without the receipt. This is the supported fallback: it
     needs no ruling and no plan change.
   At the cap, record all attempts in the STATE.md log and ask the user —
   through an interactive user-input tool when available — after linking
   the resolved absolute blocking wave review, every deep lens file for the
   cycle, and every skeptic file collected for the wave, plus the STATE.md
   attempt log. Ask whether to redirect the approach, raise the cap, or send
   define to amend INTENT.md `## Corrections` — never rewrite an AC from a
   Log waiver — or, in program flow (ROADMAP.md exists), to abandon the
   milestone under the Milestone abandon procedure — listing the
   orchestrator's recommended option first marked `(recommended)` with a
   one-line reason drawn from the review evidence. When the cap cycle is
   later than 1 and a blocking group in its `groups` has `first_seen_cycle`
   1, recommend sending it
   to define: fix cycles since cycle 1 have not closed that criterion, so it
   is likely unbounded. Never choose silently.
   When the canonical verdict is `pass` and `wave-N.cycleC.panel.md` reports
   `Actionable` greater than 0, do not advance silently: present **Outcome**
   with the canonical pass plus the actionable count, **Review** linking the
   panel file, and **Next** listing `Open fix tasks from panel findings
   (recommended)` first, then `Advance and keep panel findings as warnings`.
   Preference-only panel warnings do not block advance. On pass, checkpoint
   the review artifact, the panel file when present, STATE.md, and wave
   bookkeeping, then report `wave N/M done, C review cycle(s)`.

## Completion

Run `python3 <absolute dispatch_driver.py> complete --repo <absolute primary>`
even when the coders used native child tools. Follow the build skill's Completion
handoff. When it refuses a review, run the command that it names, then
`complete` again; a recorded review file is never edited. The last started
cycle of a wave decides: when its reviewer was refused, failed or left no file,
run the same `review` command for the same cycle again. The start record names
all tracked files outside `.project` as the reviewers saw them. A review stays
valid when a file changes that no task of its wave names. A review without a
start record counts by its file alone. Never write, edit or delete a start
record. The runtime owns landing evidence, transition, and checkpoint; ship owns
project Verify. Never repeat a proven operation in a manual sequence.
