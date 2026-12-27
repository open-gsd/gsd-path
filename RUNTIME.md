# Workflow runner and observed token budgets

The runner assembles arguments for existing canonical helpers. It returns a JSON
receipt containing each command, exit code, stdout, stderr, and parsed result.
`build-evidence` also appends a step with `script` and `evidence` fields naming
the written proof file.
A failed helper stops the sequence before any later gate or checkpoint. Preserve
that receipt with the phase evidence; a blocked receipt routes to forensics.
It does not dispatch models or supply owner approvals.

## Workflow commands

Use the absolute `workflow_run.py` path in the active skill's scripts directory.
All commands require `--repo <absolute repository root>`.

Initial inspection also uses `prepare-inspect` and `finish-inspect`. Their
inputs, receipt handling, and entry conditions are owned by the
[inspection procedure](skills/gsd-path-inspect/SKILL.md#process).

| Command | Required input | Result |
| --- | --- | --- |
| `route` | Optional `--project-dir .project/next` | Canonical route; follow its action even when it blocks or requests recovery. |
| `gate-plan` | Git HEAD; optional lookahead project directory | Pending discussion, intent coverage, brief paths, and panel configuration checked in order. |
| `approve-plan` | Owner approval and `--expected-head <reviewed full SHA>` | Plan gates followed by the existing journaled approval checkpoint. |
| `lint-round` | Git HEAD; optional `--project-dir .project/next` | Task brief checks against HEAD, then plan handoff checks. |
| `prepare-task` | `--expected-head <clean base> --task-id <id> --round-size <ready task count>` | Canonical task isolation; serial work also gets a verification sidecar before the primary becomes dirty. A verification sidecar that an earlier `prepare-task` left for the task is retired first only when it is proven untouched: its branch did not move from its creation base on the bound branch, and it has no tracked change and no untracked or gitignored file. Any other sidecar stays, and the command stops with its path and what was found. |
| `build-evidence` | `--expected-head <full SHA>` | Canonical landing proof written to `<project-dir>/build/evidence.json` (default: `.project/build/evidence.json`). |

Plan approval recovery remains `pipeline_state.py resume-checkpoint`. Pre-Git
approvals and patch approvals retain their existing canonical flows. The runner
never changes a recorded base, retries a failed mutation, or repairs state itself.

Checkpoint inputs must use the top-level `.project` entries defined by
[`isolation.PROJECT_ENTRIES`](scripts/isolation.py); ship verification uses the
same allowlist. `isolation.py checkpoint` refuses pending paths under any other
top-level entry that still exist in the worktree and asks for their removal; a
pending removal (`git rm`, `git mv`, or a deleted file) passes and the checkpoint
commits it. This check does not inspect nested entries inside an allowed
directory.

For serial work, keep the returned verification sidecar until the coder finishes.
Validate the full task diff, reproduce only that patch in the sidecar, compare the
product diffs, and run Task Verify there. Record that exact evidence before landing.
The runner avoids having to remove a live product patch merely to create a sidecar.
Task verification, wave review, and ship-only project verification retain their
existing responsibilities.

## Dispatch driver

`dispatch_driver.py` in the router and build bundles runs one build wave's
deterministic loop so the orchestrating model only supplies judgment. `round`
and `finish` run recovery against Git and the task files before processing
dispatch records under the Git common directory
(`gsd-path/dispatch/<milestone slug>/<task>/attempt-N/`). The milestone slug
replaces `/` in the bound branch with `-` (for example, `gsd-path/M001`
becomes `gsd-path-M001`). `answer` and `status`
read the newest attempt records. Records are keyed by the bound branch, so a
new milestone starts with no attempts and the previous milestone's records
remain as evidence.
Review attempts use `gsd-path/dispatch/<milestone slug>/reviews/<logical name>/attempt-N/`;
panel attempts use the same layout under `panels/` instead of `reviews/`, and
skeptic attempts under `skeptics/`.
`status` and `answer` cover task attempts only.

| Command | Result |
| --- | --- |
| `round --repo <root> --wave <N> --child-command '<cmd>' [--wait <s>] [--child-timeout <s>] [--capacity <N>] [--max-attempts <N>] [--task-limit <N> --session-limit <N> --budget-authority '<policy>']` | Enter `build/active` from `plan/done` or `build/blocked` (event `build started`, checkpoint `build: start milestone`); recover, settle exited children, `ready`, checkpoint bookkeeping, lint, isolate, dispatch; Verify, land, record, retire each result in task-id order. Receipt status `done`, `in-flight`, `question`, or `blocked`; a dependency deadlock or blocked recovery also sets `build/blocked` and checkpoints it. |
| `review --repo <root> --wave <N> --cycle <C> --child-command '<cmd>' [--wait <s>] [--child-timeout <s>] [--repair-evidence <receipt>]` | Step 6 at `full` or `deep` depth: clean primary, start record `wave-N.cycleC.started.json` committed (`build: start wave N cycle C review`), review base, one verify sidecar and reviewer child per lens, validate in the sidecar, collect, retire; after every lens settles, checkpoint a `pass` when no panel is configured, or return the `review_findings.py collect` grouping on `blocked`. `verify-only` returns `not-applicable`; `panel_required` reports the PLAN panel setting. |
| `panel --repo <root> --wave <N> --cycle <C> --advertised <slugs> [--parent-slug <slug>] --child-command '<cmd with {model}>' [--wait <s>]` | Step 6 panel: `review_panel.py resolve`; `off`, a persisted skipped receipt, or one panelist per family in its own sidecar; collect, `review_panel.py merge`, then the single on-pass checkpoint with the review. |
| `skeptics --repo <root> --wave <N> --cycle <C> --child-command '<cmd>' [--wait <s>] [--child-timeout <s>]` | Step 7 skeptic branch: one read-only skeptic per `skeptic_groups` locator in its own sidecar at the recorded review base, briefed with the criterion, every observation, and the cited tasks verbatim; validate with `review_findings.py`, collect, retire, then rerun the helper. `none` without skeptic groups; `escalate` for structural blockers or the cycle cap. The skeptic files stay uncommitted for the fix-task or ruling checkpoint. |
| `fix-tasks --repo <root> --wave <N> --cycle <C>` | Step 7 batching: one fix task per `review_findings.py collect` batch with the failed criteria and observations verbatim, lint-checked; `escalate` for structural blockers, skeptic groups, cycle cap, or all-refuted. |
| `complete --repo <root>` | Completion: clean primary at `build/active` (or a crash-left `build/done`), no unfinished wave, every wave reviewed (`check_handoffs.wave_review`, the one check that the driver, the wave gate and the archive use too: the last started cycle passes every check by itself, and the files that a task of the wave names are still the ones that the reviewers saw, by the fingerprint in its start record; a started cycle without an accepted review blocks, and an older pass never replaces it; a changed file that no task of the wave names does not count; a review without a start record, from an older version or written by the orchestrator, counts by its file alone; no earlier cycle is missing, except one that a recorded build recovery set aside; a task withdrawn after it landed is still reviewed), panel and skeptic artifacts present; `workflow_run.py build-evidence` at HEAD; `pipeline_state.py transition` to `ship/active` with event `build done; final review pending`; checkpoint `build: complete milestone`. |
| `finish --repo <root> --task-id <id>` | Recover first; return a proven landing without repeating Verify, or verify, land, record, and retire one returned task. Without a dispatch record, or when the newest record is settled and its base differs from the task's current in-progress base (a native retry after a driver block), read the primary task's in-progress state; if it lacks a recorded base, use the parallel task isolate's state only if that worktree is authorized. A blocked record at the same base still refuses the retry, except a host-dispatched record (no child command) while the task is still in progress at that base: `finish` may run again after a failed Verify. A deactivated isolate stays blocked. Receipt status `landed`, `question` (the child ended in a question), or `blocked`; a blocked receipt without a blocked entry carries a `reason`. |
| `answer --repo <root> --task-id <id> --answer '<text>'` | Append `Orchestrator answer:` to the isolate's task Log; the next `round` redispatches that isolate. |
| `status --repo <root>` | Every task's newest dispatch record. |

The child command is owner-supplied shell words. The driver runs it with the
isolated worktree as its working directory and the self-contained brief on
stdin; the owner's flags decide the child's permissions. Model and effort
controls follow the [dispatch model policy](skills/gsd-path/references/model-policy.md#cli-lifecycle).
Verified templates: `claude -p --output-format json <owner permission flags>` and
`codex exec --json <owner sandbox flags>`. A coder child ends its final message with
`RESULT: <task id> ready|blocked`; no line means blocked. A Log delta whose
first entry after the last recorded `Orchestrator answer:` leads with
`NEEDS-ORCHESTRATOR:` is a question only when the child exits successfully;
a timeout or nonzero exit is a failure even if the child wrote a question.
Canonical reviewer children instead return the `Wave verdict:` line in their
validated review artifact; they do not need a `RESULT:` line.
Panel children write family findings without a Wave verdict. The `{model}`
command example above is the legacy form; capability-based commands use the
argument slots defined in the dispatch model policy.
`--wave` is required and pins the parent-selected wave, including on resumed
calls. In `round`, an unfinished earlier wave blocks dispatch before the bookkeeping
checkpoint. Child completion is recorded in `exit.json`; the parent alone
writes `state.json`.
For `round`, `review`, `panel`, and `skeptics`, when the child process is gone and `finished_at` is
unset, the driver rereads that attempt's state and exit receipt before
collecting the result or blocking with
`child wrapper exited without recording a result`.
A landing is final when the removal of its isolate fails: the receipt reports
the task as landed with a `cleanup_warning`, and the next `round` or `finish`
checks the isolate again. When only a leftover of a landed task's isolate
remains and it holds nothing that Git does not have, the driver stops with
`task <id> is landed; remove its leftover isolate: <path>`, changes neither
STATE nor HEAD, and never deletes the path itself. Every other isolate error
keeps its recovery block.
Review starts from a clean base. A same-cycle retry may dispatch a missing lens
at that unchanged base while verified, already-collected review artifacts remain
uncommitted. Altered artifacts or unrelated changes block recovery.
`--wait`, `--child-timeout`, and `--capacity` (concurrent children) have
no defaults. `--max-attempts` defaults to 2 dispatches per task per milestone,
the build contract's one logged redispatch after the first attempt; question
redispatches do not count. At the limit `round` returns `blocked` naming the
task, and a person rules.

Token budgets are opt-in. Passing `--task-limit`, `--session-limit`, and
`--budget-authority` together configures this milestone's ledger at
`gsd-path/budget/<milestone slug>.json` under the Git common directory, records
each child's usage from its captured stdout when it exits, and runs `admit`
before preparing or activating a fresh task and before each question
redispatch; a blocked admission stops the round. The ledger's
policy is fixed once configured. Later rounds and `finish` enforce that policy
even when budget flags are omitted; only explicit flags configure it. Each
attempt records its own usage, including question redispatches. A new milestone
gets a new ledger. Usage
is read from Codex `--json` events or Claude `--output-format json`; output
that proves no usage stops the round rather than estimating. At most one `Heavy: yes`
Verify task is in flight at a time, and a round stops at a wave boundary.
Without `--wait`, the call returns after processing currently available work;
children continue running. `--capacity`, when supplied, must be positive.

Every action except `status` holds a
repository-scoped advisory lock for the whole call, including `--wait`.
A concurrent invocation returns `blocked`
with `another dispatch_driver invocation holds the lock`; wait for the
active call to return before retrying. Bookkeeping also blocks if an
in-progress primary task has no open dispatch record.

Verify output is saved in `verify.json`. `finish` also runs the Verify of each
earlier-wave task that shares a file with the task, under the
[wave loop](skills/gsd-path/references/build-native.md#wave-loop) rule; those
runs are saved under `regressions` and a failure blocks the landing. A Verify
that a `supersedes` field retires does not run; it is listed under `retired`. A fix
task Verify that loses only the copy of a retired Verify has a `retired` entry with
the key `part` (the superseded task) and the Log entry `orchestrator regression
Verify of <fix task id>: part of <task id> retired: superseded by <task id>`. A task
with a `Heavy: yes` regression Verify counts as heavy. A `verify-record` ledger entry is
written only when the landing commit's parent equals the recorded task base;
a later parallel landing can therefore have no ledger entry.

For task attempts, the driver reports and never repairs: a failed child, a failed Verify, a
recovery or reconciliation verdict, or a `ready` error returns `blocked` with
the evidence, and the isolate stays in place for the build contract's
documented procedure.

Resume an `in-flight` review with the same wave and cycle. Missing lens records
are dispatched only while the primary is clean and HEAD still matches the
recorded base. For cycle 2 or later, every previous-cycle lens artifact must
exist before dispatch. Invalid review files remain in their sidecars for
inspection. Collection progress is saved before cleanup; a cleanup failure
returns `blocked` with helper findings, and a later call retries cleanup.
Reusing a collected verdict requires the canonical artifact to match its saved
validation hash. Review inputs must still match the recorded base: only this
cycle's review artifacts may differ, and HEAD may advance only by the cycle's
own review checkpoint. Other changes block reuse and require a new cycle.

Before the first reviewer of a cycle starts, `review` commits
`.project/review/wave-N.cycleC.started.json` with the wave, the cycle and one
fingerprint of all tracked files outside `.project`. When a lens ends without an
accepted review (refused report, failed child, no file, HEAD moved), the same
command starts a new attempt for that lens; when HEAD moved, all lenses of the
cycle start again and the record gets the new fingerprint. This works until a
review file of the cycle is committed; after that, use the next cycle. A project
that pins a runtime without start records gets none; upgrade it with
`install.py --runtime-upgrade`.

Resume an `in-flight` panel with `panel` for the same wave and cycle. Before
the first spawn, it saves the families, slugs, mode, and base in
`panels/wave-N-cycle-C/roster.json` under the milestone's dispatch directory.
Missing families resume only at that base. Merge waits for the whole roster
and successful cleanup; later calls retry pending cleanup. Before merging or
checkpointing, HEAD must still equal the recorded base. Only this cycle's
review files, panel family files, merged panel, and skipped receipt may differ.
Other changes return `blocked` with
`inputs changed after the review base; run a new cycle` and no checkpoint.
A skipped-panel retry uses the base saved in this cycle's review records;
missing records block with `review base is not recorded; run review first`.
An interrupted checkpoint's skipped receipt is reused only if it is a JSON
object with `status: skipped`; other contents block as an invalid receipt.
The same input guard runs before writing or reusing that receipt and again
before checkpointing. Panel `status`
describes panel processing; `review_verdict` holds the canonical verdict.
A blocked canonical review leaves `checkpoint: null`, including for a skipped
panel, so `fix-tasks` can checkpoint the blocked review with its repairs.

Resume an `in-flight` skeptic run with `skeptics` for the same wave and cycle.
Dispatching missing locators requires HEAD to equal the recorded review base.
Panel and skeptic collection save validated fields and a content hash before
moving the staged file. If interrupted after that move, collection resumes
through its receipt only when the canonical file matches the saved hash.

`fix-tasks` reconciles existing repair tasks and PLAN rows before linting and
checkpointing. It creates missing batches in an appended repair wave and
reports new tasks in `created`, reused tasks in `existing`, and batches that
other repair tasks not yet `done` cover in the same repo in `carried`. A member
batch and its task carry `repo`. A fix task for a finding that repeats after
its fix landed also depends on that landed fix task, so
`review_findings.py repair-evidence` can link the two. Status `created` includes restored
PLAN rows or pending project bookkeeping; `exists` means nothing was written
and no project changes needed a checkpoint. Status `none` means no batches
need work; `escalate` leaves the named decisions with build step 7 and the user.
Each generated fix-task Verify runs the distinct source Verify commands in
separate subshells under `set -e`. An `exit 0` or trailing comment in one source
cannot skip the next source command, and a failing subshell stops the Verify.

## Token accounting

`token_budget.py` is in the router and build bundles. Limits have no defaults.
The dispatch driver owns its ledger as described [above](#dispatch-driver).
For manual accounting, configure one ledger for the logical session, outside
the worktree, using the owner's exact
limits and their authority. For example, use a path under the Git common directory
returned by Git; do not assume `.git` is a directory in a linked worktree.

```text
python3 <token_budget.py> configure --ledger <absolute ledger> --task-limit <owner value> --session-limit <owner value> --authority <quoted owner policy>
python3 <token_budget.py> record --ledger <absolute ledger> --task <logical task> --events <completed host event file>
python3 <token_budget.py> admit --ledger <absolute ledger> --task <next logical task>
```

The metric is the host's `output_tokens`, including its reported reasoning output;
reasoning is not added again. Input and cached input are not included. Resumptions
reuse the ledger and task identity. Each CLI invocation uses its immutable event
file. Re-observing that file is idempotent. For per-invocation versus cumulative
resume counters, follow the [dispatch accounting contract](platforms/shared-agents/dispatch.md#configured-output-budgets):
new invocations must charge only new output. Native
single-invocation child sessions and Claude `--output-format json` usage
receipts are supported. Resumed native child logs with
ambiguous cumulative counters fail closed; use separate CLI run receipts instead.
Record every completed parent invocation and child, not only coder work.

`admit` blocks once observed task or session output reaches the configured limit.
A negative exit is not permission to start a new ledger, rename the task, or omit
usage. Incomplete usage cannot establish remaining budget. Configuration preserves
existing observations and refuses a changed policy for the same session ledger.

This is **observed admission enforcement**. Concurrent, unreported, and in-flight
usage remains unproven. Codex CLI 0.153.4 exposes usage after execution but its help
and published configuration list no hard output-token cap. Use
`admit --require-hard-cap` when hard enforcement is required: this host returns
blocked with `hard_cap_supported: false`. These helpers do not make a strict
budget-compliance claim. Other hosts need a verified counter/cap adapter.

Sources checked for this host: local `codex exec --help`,
[official CLI reference](https://developers.openai.com/codex/cli/reference), and
[official configuration reference](https://developers.openai.com/codex/config-reference).
The Responses API's generation limits are a different interface; they do not
establish a Codex CLI capability.

## Lean final verification

The ship bundle's `workflow_run.py prepare-final --repo <root> --expected-head
<full SHA>` sequences landing proof, isolated project Verify, evidence collection,
and final reuse. A command/commit receipt stores exact stdout/stderr once; retry
rebuilds its gap view and cleans up an interrupted sidecar without another run.
Legacy receipts without output require reconciliation if no valid proof can be
recovered. A full quick-lane wave explicitly covering final scope supplies FINAL.md
when every criterion and surface walkthrough is proven and Git shows unchanged
product and contracts. Other scopes retain final review. The output names whether
review is needed; models do not route reuse by comparing prose or file sizes.

## Return a verified closed checkout to the default branch

On explicit owner direction, run the selected runtime's `pipeline_git.py
closeout-main --repo <root> --ship <original-ship-SHA> --base <remote-default-SHA>`.
The preview verifies the published integration and exact remote default, requires
unchanged `.project/` contents, and refuses staged changes, unrelated dirt, a
divergent local default branch, or a default branch owned by another worktree.
Apply the reviewed preview with the same arguments plus `--apply
--runtime-pin-sha <preview.runtime_pin_sha>`.

Only an approved local runtime-pin change may be dropped as checkout switches
to the published pin. A stale unpublished direct-integration tag is preserved
under `refs/gsd-path/closeout/` before the local milestone tag is synchronized
to its verified published object. The helper never pushes, edits the archive or
STATE, retires the bound milestone, or creates a new milestone. It checks clean
status and integration again after switching. The same arguments safely resume
an interrupted switch; changed remote inputs require a new preview.

After closeout, `pipeline_git.py retire-maintenance --repo <retained-root>
--checkout <duplicate-clone> --head <default-SHA>` previews removal of a redundant
maintenance clone. Both checkouts must be at that SHA with the same origin; the
retained checkout must be on the verified remote default. Every duplicate commit
must remain reachable in the retained repository. Local changes and unknown
ignored data block removal; only build/cache directories are expendable. Add
`--apply` to remove the reviewed duplicate. Canonical milestone artifacts remain
in the retained checkout; linked worktrees are not accepted by this command.
