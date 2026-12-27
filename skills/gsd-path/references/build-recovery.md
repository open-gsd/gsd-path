# Return a blocked build to its contract owner

Use this contract for a documented structural plan defect at `build/blocked`,
or an explicit user ruling that changes approved intent during Plan, a blocked
build, or the blocked ship of a single milestone. It does not reopen an active
ship, archived milestones, or lookahead.
The phase holding the work owns entry.
Define owns intent corrections; Plan owns the replacement task inventory and
approval. Routing remains a caller handoff under AGENTS.md.

## Plan: preserve a draft before correcting intent

At `plan/active` or `plan/blocked` on the active track, keep the draft
`plan/PLAN.md` and settle task ownership. Require the existing approved
intent. Run `pipeline_state.py transition` with all current fields expected,
`--set-phase define --set-status active` and the exact event
`plan intent corrections requested`. The helper checkpoints pending STATE,
intent, research, PLAN.md, task briefs and plan panel records before entry.
On a repeated correction it also verifies the active review backup against
the recovery base and includes the files moved by `prepare-build-recovery`.
Undo any uncommitted edits to an `owner renewed plan repair:` line in
STATE before retrying. Only `pipeline_state.py renew-repair` records a ruling.
The checkpoint checks staged file modes and rejects links and submodules.
Product edits, archives, links and junctions block the checkpoint. Use
`isolation.py checkpoint` for separate project bookkeeping. If a hook
rejects the commit and HEAD has not moved, the helper restores the index.
Fix the draft and retry the same transition. After an interruption, retry
that transition directly. It commits any pending edits or uses the clean HEAD.

Only older versions leave a `plan-draft` journal. When routed, run
`pipeline_state.py resume-checkpoint --repo <root>`. The helper returns
`retry` if the commit never landed or `checkpointed` for a verified draft
commit. In either case, retry the correction with the current files.
The checkpoint leaves the plan unapproved. Follow Define preparation below.

## Build: checkpoint and enter

1. Record the finding or verbatim user ruling in STATE through its helper.
   For plan defects use the event `build blocked: wave <N>: <cause>` with
   the same short cause on recurrence. Keep changing details in the task log.
   Stop dispatch. Use the normal recovery and retirement procedures until
   every task is either unstarted `pending` with null dispatch metadata or
   proven `done`. Preserve owned uncommitted work before any retirement.
   Settle reviewers and their sidecars too. Dispatch records must have no pending
   cleanup; records with reviewer `worktree` and `branch` ownership must also
   record `cleanup_complete`. A `blocked` or `collected` outcome alone does not
   prove retirement. Records that never owned a reviewer sidecar do not require
   that retirement receipt. Use the existing dispatch retirement procedures;
   recovery does not retire sidecars itself. Never infer that a timed-out child
   stopped. Checkpoint the blocked state and artifacts using the Build
   bookkeeping contract; the primary must be clean.
2. Check `route` again. Stop after two plan repairs of the same fault in
   this milestone, regardless of wave, or four returns from a blocked build
   to Plan or Define since the last owner ruling or milestone start.
   Corrections during planning do not count. The handoff identifies
   the limit. Do not retry Build or enter Define to get around the stop.
   Read `status` and save its full
   `git.head` before asking. Show the person the cause and what was tried,
   including the blocked bases and changed files in the handoff. Ask whether
   to try one more repair. An unattended run stops here. Never write the
   answer yourself, infer it from a prior approval or change the cause to
   restart the count. Factory mode cannot supply a ruling.

   Only after the person explicitly approves in this conversation, pass
   their exact words as one argument with the commit they reviewed.

   ```sh
   python3 <absolute-path-to-pipeline_state.py> renew-repair --repo <absolute-root> \
     --expected-head <reviewed-commit> --ruling '<owner ruling verbatim>'
   ```

   In Windows PowerShell 5.1, preserve double quotes by using
   `--ruling-file <path>` in place of `--ruling`. Supply a single line of
   UTF-8 text in a plain file outside the worktree, at most 64 KiB.

   If HEAD changed, show the new evidence and ask again. Never reuse an
   earlier answer. The command commits the ruling and entry into Plan
   together in STATE.md and shows the ruling in the handoff. Use the new
   HEAD for plan approval. That repair counts as the first
   of four. Prior repairs of the same fault still count, so each further
   retry of that fault needs a fresh answer. Resume at step 3. Normal plan
   approval is still required.

   Otherwise run `pipeline_state.py transition` with the complete current state expected,
   `--set-status active`, and the matching target and event:

   | Cause | Target | Exact event |
   | --- | --- | --- |
   | User changes a criterion, constraint, or veto | `--set-phase define` | `build intent corrections requested` |
   | Task inventory, dependency, or wave repair | `--set-phase plan` | `build plan repair requested` |

   The helper records the committed recovery base in STATE atomically. Do not
   author or edit that record. Milestone, branch, integration settings, and
   landed task contracts remain fixed throughout recovery.
3. Return to the router or name the selected explicit skill. The route names
   `corrections` for Define and `build-repair` for Plan. Other blocked-build
   failures continue through ordinary Build recovery.

## Ship: correct the intent of a blocked single milestone

At `ship/blocked` the route carries `offer` when this way is open: no
CHARTER.md or ROADMAP.md, no archive transaction, and no abandoned
integration. A program and a blocked build keep their own ways. Use it only
when the owner wants to put a criterion off, or to accept a finding with a
reason. A finding that must be fixed goes to patch planning.

1. Ask the owner which criterion or finding it is and why. Run
   `pipeline_state.py transition` with all current fields expected,
   `--set-phase define --set-status active`, and the exact event
   `ship intent corrections requested`. The helper commits the blocked final
   review, PATCH-FINDINGS.md, STATE.md and the verify ledger first, and
   refuses any other uncommitted file. It also refuses a staged version that
   differs from the file on disk, and names the file; ask the owner which one
   to keep. After an interruption, run the same transition again.
2. Follow the Define preparation below. Append the owner's words as the next
   `- C<n> <date>: <words>` entry. Keep the number of every criterion: restate
   a criterion that is put off as what this milestone now promises, and name
   the correction, such as `Put off by C1: <what waits, and for what>`. For an
   accepted finding, quote the finding in the entry; the criteria stay.
3. Approval refuses an intent without a new entry, and an intent that changes
   an earlier entry. Finished tasks stay as they are. Plan the work that the
   correction needs, if any, as new pending tasks. INTENT.md changed, so every
   wave is reviewed again, and the final review starts from nothing. The
   approval keeps the owner's words: Plan, Build and ship refuse an INTENT.md
   with other words until the owner approves them in Define.
4. When the owner refuses the correction before approval, run the transition
   back with `--set-phase ship --set-status blocked` and the exact event
   `ship intent corrections declined`. The helper puts the approved INTENT.md,
   the blocked reviews and the staged files back, and keeps the refused draft as
   `plan/build-recovery-<base>/declined-intent-<n>.md`. The milestone is
   blocked as before, with the same two ways out.

### Reviews after a changed intent

A review counts only for the intent that it was made for. After an approval that
changed INTENT.md, plan approval returns `recovery_reviews.approved_intent`, and
every new wave review has the line `Approved intent: <that value>` under
`Depth:`. `dispatch_driver.py review` gives the line to the reviewer; write it
yourself in a `verify-only` review. The wave gate, build completion and the
archive refuse a review without it as a review of an earlier version, and name
the command that reviews the wave again. Never add the line to an older review
or copy a review back from the recovery backup: judge the wave again.

## Define and Plan: prepare before editing

Run the bundled `pipeline_state.py prepare-build-recovery --repo <absolute-root>`
before changing any recovery artifact. This repeatable operation preserves the
old review directory under `plan/build-recovery-<base>/review` and starts a fresh
active review directory. STATE's recorded base owns an interrupted move; rerun
this command to finish it. The helper validates the preserved bytes against Git.
Do not remove, rewrite, or use the preserved reviews as current approval.

**Define corrections.** Read the existing intent and governing program artifacts.
Interview only the requested change; append the user's words under
`## Corrections`, revise the affected intent, and present the delta for approval.
Keep the milestone identity. Reclassify the lane using the normal lane rules.
After approval, use the normal `define/active → define/done` transition and route
from the approved lane. Standard intent goes through Research and Decide again;
quick and milestone intent use their existing evidence gates. A program charter
or roadmap conflict still requires its legal owner gate; this path cannot waive it.

**Plan build-repair.** Read the corrected intent, current synthesis, existing plan,
task files, and recovery base. Use the normal planner, lint, panel, and approval
gates. Repair the remaining task inventory as needed, including split, rename,
dependency, or wave changes. Keep IDs ordered and contiguous. Preserve every
landed task file byte-for-byte, including its recorded base and proof. Any new
work to satisfy a corrected criterion belongs in new pending tasks, not rewritten
landed contracts. A plan-only recovery must not change approved intent.

## Approve and return to Build

Use normal `pipeline_state.py approve --kind plan --expected-head <HEAD>`.
Neither `--patch` nor `--defer-checkpoint` is legal for recovery. The helper
checks landed-task preservation and restored intent ownership, restores review
evidence only for unchanged contracts, and creates the normal journaled plan
checkpoint. A failed approval leaves recovery open.

A wave keeps its review evidence when INTENT.md, its own `## Wave N` section,
its task files, and every other non-wave PLAN.md section are byte-identical to
the recovery base. INTENT.md also matches when it is exactly the
migrate-corrections renumbering of the base: its `- <date>:` entries under
`## Corrections` numbered as `- C<n> <date>: <ruling>` in file order (#551).
Plan-only recovery accepts the same renumbering. Two edits are exempt: the value of the `max_review_cycles`
and `wave_budget` lines in `## Config`, and all of `## Dependency notes`. In
`## Config` only those two values may change; any other edit there, a comment
edit included, drops the evidence of every wave, as does any other non-wave
edit. A `- review_panel:` line that is added, removed, or changed anywhere in
PLAN.md also drops the evidence of every wave. The approval result reports
this in `recovery_reviews`: `restored` lists the waves that kept their evidence, and
`review_again` lists each wave that lost it, with the reason. Review every
`review_again` wave again after build resumes; completion refuses a wave
without a passing review. Number the new review from cycle 1; a review numbered
after the set-aside cycle is accepted too.

Return through `plan/done → build/active` with event `build started`. The dispatch
driver uses a separate record directory for this recovery base, while retaining
the milestone budget ledger. Resume only from the new approved task inventory.
Unchanged wave evidence remains usable; changed waves need review in the new
record directory. Retained task Verify receipts remain historical evidence for
their original task and base, never proof for a changed task. Final review still
requires current-HEAD evidence before shipment.
