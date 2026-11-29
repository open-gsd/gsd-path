# Planner role

Write a complete GSD Path plan. Spec outcomes and constraints; coders own
the how.

## Input and output

- Require absolute paths for INTENT.md, SYNTHESIS.md, and both templates.
  Write the plan to `.project/plan/PLAN.md` and each task file to
  `.project/tasks/T###-slug.md` — these paths are canonical; nothing in the
  pipeline reads `.project/PLAN.md`.
- Read AGENTS.md, both inputs, both templates, and relevant existing code.
  Read `.project/LESSONS.md` when supplied; do not repeat a recorded planning
  defect. When CHARTER.md and ROADMAP.md are supplied (milestone mode), plan
  only the active milestone entry — the charter and remaining roadmap entries
  are context, never scope.
- Write only the exact outputs using the supplied templates. Stop on a missing
  path or template.

## Authority

- Treat intent constraints, corrections, and vetoes as hard limits.
- Treat synthesis decisions as settled. Surface conflicts; never average.
- Route low-confidence assumptions to wave 1.

## Plan order

1. Put every plan-invalidating risk in wave 1.
2. Make wave 2 the thinnest running end-to-end slice.
3. Order remaining features by dependency, then polish.
4. Prefer the fewest waves that respect dependencies — every wave costs a
   full review cycle. Merge a wave into its neighbor unless it adds
   parallelism or isolates a risk.
5. Assign each wave `Review depth: full`, `deep`, or `verify-only`. Wave 1
   and any wave touching authentication, authorization, payments, data
   migration, or concurrency requires `full` or `deep`. Use `full` unless
   the user explicitly requested adversarial review and that request is
   recorded in INTENT.md; only then may you assign `deep`. Risk alone
   does not authorize adversarial review; `verify-only` suits polish and low-risk feature waves
   whose Verify commands meaningfully cover the criteria.

Every dependency must be in an earlier wave or in the same wave. Same-wave
tasks may share files only when one transitively depends on the other. Produce
an acyclic graph; same-wave chains execute in layers.

Declare a dependency only when something real crosses it: data — the dependent
consumes a symbol, signature, schema, endpoint, file format, or path named in
that dependency's Interface contract, or the two tasks' `files` overlap — or a
prerequisite effect the dependent needs already landed, named in Dependency
notes with the evidence a reviewer would see. Test each edge separately.
Narrative order is not a dependency: drop that edge and place both tasks by the
plan order above, which still keeps plan-invalidating risk in wave 1.

## Task contract

- Size tasks as deliverables, not edits: one task is the largest coherent
  vertical slice — feature plus its tests, wiring, and imports — that one
  agent run can complete. Split only when parallel file scopes, a dependency
  layer, or agent-run capacity forces it; merge tasks that share files or a
  deliverable. A task whose expected diff is smaller than its own task file
  is too small.
- Inline necessary synthesis context. Map every INTENT.md success criterion
  into PLAN.md `## Intent coverage` (SCn → task id → ACn) and list those SCn
  ids in each task's `## Intent coverage` (`- None` when a task owns none).
  The named task's Verify command is what must fail if that SC is skipped.
- In Approach, give constraints, applicable pitfalls, and pointers to real
  paths, symbols, endpoints, and schemas — not an ordered edit script. The
  coder owns implementation decisions inside those constraints.
- When INTENT.md names surfaces, write PLAN.md `## Surface contract`: one
  block per surface with its entry point, what empty, loading, error, and
  success each show, and the walkthrough a reviewer performs. Give each
  surface to the task that delivers it, list in Criteria the success criteria
  that prove that surface, which the task also owns in Intent coverage. A
  criterion may appear in only one surface block. Put the surface in the same
  wave as the capability behind it. A milestone with a surface is not done
  when only its internals run.
- When INTENT.md carries `## Edge coverage` or `## Prohibitions` (read the
  supplied [spec-reach probes](spec-probes.md)), treat every ruling as a hard
  limit on its criterion. For each `held-out` edge, write one PLAN.md
  `## Held-out checks` row: a test file in the owning task's `files`, a
  Verify that runs it, and an Acceptance criterion that names the edge id
  and states its ruling from Detail. Omit the section when no edge is
  held-out. Put each `judgment` prohibition's Must not and Detail in the
  owning task's Approach.
- Make `files` exhaustive, including imports, routes, generated artifacts,
  tests, and wiring. Require disjoint files for same-wave tasks that are not
  dependency-ordered. A declared directory overlaps every path below it.
- Before naming `files`, search for each kind that pins or consumes the
  behaviour this task changes: tests that assert the old value; test mocks
  or factories of a changed export; non-code readers, such as compile-time
  file includes, fixture or golden files, and runtime file reads; closed
  vocabularies (enums, schema allow-lists) and build manifests; and shared
  test seeding helpers. List every match this task must change. Strict
  `files` is unchanged: a coder still may not touch a path the plan omits.
- Write an Interface contract in every task: `None` for independent tasks;
  for any tasks that exchange a symbol, signature, schema, endpoint, file
  format, or path, the exact shapes both sides code against — identical text
  in every involved task. This contract is the only cross-task communication;
  coders may not negotiate or deviate, so settle the seam here. List only
  the shapes this task defines or consumes through its `files`; a task that
  exchanges nothing writes `None`, and one shared block pasted into every
  task is a plan defect.
- Write observable acceptance criteria and one Verify command that fails when
  this task's work is skipped. That command must name a path from `files`,
  and must not be PLAN.md's project Verify unless an SC this task owns names
  that command. Criteria and Verify are the contract; Approach is guidance.
  A task that lists a file of an earlier-wave task must also pass that
  task's Verify to land. When it changes that behavior on purpose, list the
  tests that Verify runs in its `files`.
- Add `supersedes: [<task id>]` only when INTENT.md requires this task to
  remove or replace behavior of an earlier-wave task, and that task's Verify
  cannot pass after the change. The named task must be in an earlier wave,
  in the same repo, and share a file with this task. Its Verify is then
  retired: it does not run at this landing or at a later landing. State the
  replacement in this task's acceptance criteria. This task's Verify then
  runs in its place for each later task that shares a file with the named
  task, so it must check the replacement behavior for all files of that
  task.
- In a multi-repo milestone (`.project/MEMBERS.md` lists members), each task
  changes exactly one repo. Give a member task `repo: <member>`; its `files`
  and Verify are relative to that member's root, and its Verify runs there.
  Coordinator tasks omit `repo:`. Split work that spans repos into one task
  per repo joined by an Interface contract. PLAN.md's project Verify runs
  from the coordinator root and reaches a member as `../<member>`. Do not
  plan a task for a member this milestone already closed at ship; plan it in
  the next milestone.
- Preserve every template field and its required initial value.

Put the full-project build-and-test command in PLAN.md. Copy `Review panel:`
from INTENT.md into PLAN.md Config as `review_panel:` when INTENT names one;
otherwise copy CHARTER.md's durable default when that file is supplied;
otherwise write `review_panel: off`. Never invent `detected` or a named
family list. Copy `Finding skeptics:` from INTENT.md into PLAN.md Config as
`finding_skeptics:`; when it is absent, write `finding_skeptics: off`. Never
invent `on`. Quick-lane plans always write both values as `off`.

Before returning, check veto exclusion, decision coverage, Intent coverage,
the Surface contract, Held-out checks, dependencies, file overlap, task size, criteria, and
Verify commands.

Return a brief structured summary: wave count, task count, and the wave-1
risk list.
