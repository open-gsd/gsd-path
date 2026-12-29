# Plan — <project name>

<!-- Written by the planner role. Executed wave-by-wave by $gsd-path-build. -->

Project verify: `<command that installs dependencies, builds + tests the whole project>`
<!-- Run once at ship, in a fresh sidecar worktree checked out at the
     reviewed commit: no node_modules, virtualenv, build output, or untracked
     env files exist there. The command must provision what it needs first,
     e.g. `pnpm install --frozen-lockfile && pnpm test`. A task Verify must
     not copy this command unless an owned INTENT success criterion names it.
     Otherwise the task Verify names a path from that task's files. -->

<!-- Optional header line for non-member task Verify sidecars.
     The script must copy dependencies without creating links.
     Project prepare: `bash scripts/prepare.sh` -->

## Config

- max_review_cycles: 3   <!-- review→fix→re-review loops per wave before escalating -->
- wave_budget: none      <!-- none | optional per-wave resource cap: wall-clock,
                             tokens, or cost (e.g. 2h, 500k tokens). Reaching the
                             cap blocks the wave like an exhausted cycle cap and
                             escalates to the user. none is default. -->
- review_panel: off      <!-- off | detected | claude,gpt,grok — optional
                             cross-model panel. off is default. detected uses
                             advertised host families except the parent, cap 3.
                             Named families are an assertion. Quick lane stays
                             off. The planner copies INTENT.md; it does not
                             invent a non-off value. -->
- finding_skeptics: off  <!-- off | on — deep waves only. on spawns one
                             read-only skeptic per blocking finding before
                             fix tasks are batched; a refuted finding spawns
                             no fix task unless the user explicitly overrides
                             all cycle refutations. off is default. The planner
                             copies INTENT.md; it does not invent on. -->
- fix_review_depth: deep <!-- deep | full — deep waves only. With explicit owner
                             approval, full allows one full review after both
                             lenses and a fix task from the same earlier cycle. -->

## Wave 1 — risk burn-down

Goal: <what this wave proves; if it fails, what changes>
Review depth: full   <!-- full | deep | verify-only. Wave 1 and auth/payments/
                          data migration/concurrency waves must be full or
                          deep. Use full unless the user explicitly requested
                          adversarial review, recorded in INTENT.md. Risk alone
                          does not authorize deep. -->

<!-- No task table. Task id, title, deps, and files live only in each
     `tasks/T###-slug.md` frontmatter; `wave: N` there assigns it here. -->

## Wave 2 — walking skeleton

Goal: <the end-to-end slice that runs>
Review depth: <full | deep | verify-only>

<!-- More waves: features by dependency, then polish. Rules:
     - deps only in earlier waves or the same wave
     - same-wave tasks share files only when one transitively depends on the other
     - nothing from INTENT.md scope-out appears anywhere -->

## Surface contract

<!-- Required when INTENT.md `Surfaces:` is not `none`; omit the section
     entirely when it is. One block per declared surface, named exactly as
     INTENT.md names it, owned by the task that delivers it. That task must
     name in Criteria the success criteria this surface is proven by — the
     owning task must own every listed criterion in its Intent coverage. A
     criterion may appear in only one surface block. This is what the final
     reviewer walks before the milestone is called done, and FINAL.md records
     the surface it was walked on. Replace every whole-value angle-bracket
     placeholder; angle brackets may appear inside concrete routes, commands,
     states, and walkthrough steps. -->

### <surface name as INTENT.md writes it> — T001

Criteria: SC1
Entry: <the route, screen, or command a person opens>
States: <what empty, loading, error, and success each show>
Walkthrough:
1. <step a reviewer performs to see this surface working>

## Intent coverage

<!-- Every INTENT.md success criterion, as SCn, maps to at least one task
     acceptance item. The named task's Verify command is what must fail if
     that criterion is skipped. `scripts/check_handoffs.py plan` gates this
     table against INTENT.md and each task's Intent coverage section. -->

| Criterion | Task | Acceptance |
|-----------|------|------------|
| SC1 | T001 | AC1 |

## Held-out checks

<!-- Required when INTENT.md Edge coverage has a held-out edge; omit the
     section entirely when it has none. One row per held-out edge, given to
     the task that owns the edge's criterion. Test is a file listed in that
     task's files (optionally `path::test_name`); the task's Verify runs it
     and its Acceptance
     criteria state the edge id and the ruling from INTENT.md Detail. Final
     review cites this test's recorded result for the edge.
     `scripts/check_handoffs.py plan` gates this table. -->

| Edge | Task | Test |
|------|------|------|
| E1 | T001 | <test path from T001 files> |

## Dependency notes

<Per non-obvious edge: the exact data or landed effect that makes X precede Y,
and how a reviewer sees it. Narrative order is not a dependency.>
