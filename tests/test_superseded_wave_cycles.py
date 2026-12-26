"""Superseded wave review cycles are history, not re-checked against current PLAN."""

import tempfile
import unittest
from pathlib import Path
from typing import Optional

from scripts import discussion_validate
from scripts.archive_milestone import ArchiveError


class ReviewCycleCountsSupersededTest(unittest.TestCase):
    def make_project(self, project: Path, depth: str) -> None:
        for directory in ("intent", "plan", "tasks", "review"):
            (project / directory).mkdir()
        (project / "intent" / "INTENT.md").write_text(
            "# Intent\n\n## Success criteria\n\n1. demo works\n",
            encoding="utf-8",
        )
        (project / "plan" / "PLAN.md").write_text(
            f"""# Plan

## Wave 1 — demo

| Task | Title | Deps | Files |
|------|-------|------|-------|
| T001 | demo | — | src/demo.py |

Review depth: {depth}

## Intent coverage

| Criterion | Task | Acceptance |
|-----------|------|------------|
| SC1 | T001 | AC1 |
""",
            encoding="utf-8",
        )
        (project / "tasks" / "T001-demo.md").write_text(
            "---\nid: T001\ntitle: demo\nwave: 1\n---\n",
            encoding="utf-8",
        )

    def write_cycle_review(
        self,
        project: Path,
        *,
        cycle: int,
        depth: str,
        wave_verdict: str,
        task_verdict: str = "pass",
        lens: Optional[str] = None,
    ) -> Path:
        suffix = f".{lens}" if lens else ""
        path = project / "review" / f"wave-1.cycle{cycle}{suffix}.md"
        marker = "✅" if task_verdict == "pass" else "❌"
        lens_field = f"Lens: {lens}\n" if lens else ""
        path.write_text(
            f"""# Review — wave 1, cycle {cycle}

Wave verdict: {wave_verdict}
Cycle: {cycle}
Depth: {depth}
{lens_field}Tasks reviewed: 1

## T001 — demo: {task_verdict}

- {marker} demo works — evidence recorded in tests/ExampleTest.py:14 from the Verify output.

## Intent coverage

### SC1 — demo works: pass

- ✅ Evidence recorded in tests/ExampleTest.py:21 from the Verify output.
""",
            encoding="utf-8",
        )
        return path

    def write_deep_cycles(
        self,
        project: Path,
        first_verdicts: tuple[str, str],
        *,
        last_verdicts: tuple[str, str] = ("pass", "pass"),
        last_task_verdicts: tuple[str, str] = ("pass", "pass"),
    ) -> tuple[Path, Path, Path, Path]:
        self.make_project(project, "deep")
        first = tuple(
            self.write_cycle_review(
                project,
                cycle=1,
                depth="deep",
                lens=lens,
                wave_verdict=verdict,
            )
            for lens, verdict in zip(("contract", "adversarial"), first_verdicts)
        )
        last = tuple(
            self.write_cycle_review(
                project,
                cycle=2,
                depth="deep",
                lens=lens,
                wave_verdict=verdict,
                task_verdict=task_verdict,
            )
            for lens, verdict, task_verdict in zip(
                ("contract", "adversarial"), last_verdicts, last_task_verdicts
            )
        )
        return (*first, *last)

    def test_deep_superseded_cycles_can_have_any_verdict(self) -> None:
        # Only the last cycle decides, so a pass can be followed by a new cycle (#584).
        for verdicts in (("blocked", "pass"), ("pass", "blocked"), ("blocked", "blocked"), ("pass", "pass")):
            with self.subTest(verdicts=verdicts), tempfile.TemporaryDirectory() as directory:
                project = Path(directory)
                self.write_deep_cycles(project, verdicts)
                self.assertEqual(discussion_validate.review_cycle_counts(project), [2])

    def test_deep_latest_cycle_requires_every_gate_and_task_to_pass(self) -> None:
        cases = (
            (("blocked", "pass"), ("pass", "pass"), "last review cycle"),
            (("pass", "pass"), ("fail", "pass"), "Wave verdict is pass while a task failed"),
        )
        for last_verdicts, task_verdicts, expected_error in cases:
            with self.subTest(last_verdicts=last_verdicts, task_verdicts=task_verdicts), tempfile.TemporaryDirectory() as directory:
                project = Path(directory)
                self.write_deep_cycles(
                    project,
                    ("pass", "blocked"),
                    last_verdicts=last_verdicts,
                    last_task_verdicts=task_verdicts,
                )
                with self.assertRaisesRegex(ArchiveError, expected_error):
                    discussion_validate.review_cycle_counts(project)

    def test_content_of_a_superseded_cycle_is_history(self) -> None:
        # Only the last cycle is judged. The same fault there is refused.
        task = "## T001 — demo: pass"
        evidence = "- ✅ demo works — evidence recorded in tests/ExampleTest.py:14 from the Verify output."
        cases = (
            ("task-heading", task, "## T009 — unrelated: pass", "must review exactly T001"),
            ("evidence", evidence, "- no evidence", "task T001 lacks pass evidence"),
            ("criterion", "### SC1 — demo works: pass", "### SC1 — demo paraphrased: pass", "SC1 heading text differs"),
            ("depth", "Depth: deep", "Depth: full", "Depth does not match PLAN.md"),
        )
        for name, original, replacement, expected_error in cases:
            with self.subTest(case=name), tempfile.TemporaryDirectory() as directory:
                project = Path(directory)
                reviews = self.write_deep_cycles(project, ("pass", "blocked"))
                for review, refused in ((reviews[0], None), (reviews[2], expected_error)):
                    text = review.read_text(encoding="utf-8")
                    self.assertIn(original, text)
                    review.write_bytes(text.replace(original, replacement).encode("utf-8"))
                    if refused is None:
                        self.assertEqual(discussion_validate.review_cycle_counts(project), [2])
                    else:
                        with self.assertRaisesRegex(ArchiveError, refused):
                            discussion_validate.review_cycle_counts(project)

    def test_verbatim_heading_keeps_marker_comments_inside_code_spans(self) -> None:
        # A criterion quoting a Path marker comment as inline code is text,
        # not markup: the verbatim heading binds at completion too (#548).
        criterion = "`AGENTS.md` points outside `<!-- gsd-path:begin -->` to `<!-- gsd-path:end -->`."
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            self.make_project(project, "full")
            review = self.write_cycle_review(project, cycle=1, depth="full", wave_verdict="pass")
            for path in (project / "intent/INTENT.md", review):
                text = path.read_text(encoding="utf-8")
                path.write_bytes(text.replace("1. demo works", f"1. {criterion}")
                                 .replace("SC1 — demo works", f"SC1 — {criterion}").encode("utf-8"))
            self.assertEqual(discussion_validate.review_cycle_counts(project), [1])

    def test_later_cycle_supersedes_a_pass_cycle(self) -> None:
        # Issue #437: a pass cycle with SC headings out of order cannot close the
        # wave. Issue #584: a valid pass cycle can also be followed by a new one.
        cycle_text = """# Review — wave 1, cycle {cycle}

Wave verdict: pass
Cycle: {cycle}
Depth: full
Tasks reviewed: 1

## T001 — demo: pass

- ✅ demo works — evidence recorded in tests/ExampleTest.py:14 from the Verify output.

## Intent coverage

{coverage}"""
        sc1 = "### SC1 — demo works: pass\n\n- ✅ Evidence recorded in tests/ExampleTest.py:21 from the Verify output.\n\n"
        sc2 = "### SC2 — demo is fast: pass\n\n- ✅ Evidence recorded in tests/ExampleTest.py:30 from the Verify output.\n\n"
        for case, first in (("out of order", sc2 + sc1), ("valid", sc1 + sc2)):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as directory:
                project = Path(directory)
                self.make_project(project, "full")
                (project / "intent" / "INTENT.md").write_text(
                    "# Intent\n\n## Success criteria\n\n1. demo works\n2. demo is fast\n",
                    encoding="utf-8",
                )
                plan = project / "plan" / "PLAN.md"
                plan.write_text(
                    plan.read_text(encoding="utf-8") + "| SC2 | T001 | AC2 |\n",
                    encoding="utf-8",
                )
                for cycle, coverage in ((1, first), (2, sc1 + sc2)):
                    (project / "review" / f"wave-1.cycle{cycle}.md").write_text(
                        cycle_text.format(cycle=cycle, coverage=coverage),
                        encoding="utf-8",
                    )
                self.assertEqual(discussion_validate.review_cycle_counts(project), [2])

    def test_singleton_full_and_verify_only_cycles_still_pass(self) -> None:
        for depth in ("full", "verify-only"):
            with self.subTest(depth=depth), tempfile.TemporaryDirectory() as directory:
                project = Path(directory)
                self.make_project(project, depth)
                self.write_cycle_review(
                    project,
                    cycle=1,
                    depth=depth,
                    wave_verdict="pass",
                )
                self.assertEqual(discussion_validate.review_cycle_counts(project), [1])

    def test_fix_task_added_after_blocked_wave_cycle_one(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            project = Path(temporary_directory)
            for directory in ("intent", "plan", "tasks", "review"):
                (project / directory).mkdir()
            (project / "intent" / "INTENT.md").write_text(
                "# Intent\n\n## Success criteria\n\n1. demo works\n",
                encoding="utf-8",
            )
            (project / "plan" / "PLAN.md").write_text(
                """# Plan

## Wave 1 — demo

| Task | Title | Deps | Files |
|------|-------|------|-------|
| T001 | demo | — | src/demo.py |
| T002 | fix demo | T001 | src/demo.py |

Review depth: full

## Intent coverage

| Criterion | Task | Acceptance |
|-----------|------|------------|
| SC1 | T001 | AC1 |
| SC1 | T002 | AC1 |
""",
                encoding="utf-8",
            )
            (project / "tasks" / "T001-demo.md").write_text(
                "---\nid: T001\ntitle: demo\nwave: 1\n---\n",
                encoding="utf-8",
            )
            (project / "tasks" / "T002-fix.md").write_text(
                "---\nid: T002\ntitle: fix demo\nwave: 1\n---\n",
                encoding="utf-8",
            )
            (project / "review" / "wave-1.cycle1.md").write_text(
                """# Review — wave 1, cycle 1

Wave verdict: blocked
Cycle: 1
Depth: full
Tasks reviewed: 1

## T001 — demo: pass

- ✅ demo works — a wave-level gate was blocked before the fix task existed

## Intent coverage

### SC1 — demo works: pass

- ✅ cycle one evidence
""",
                encoding="utf-8",
            )
            (project / "review" / "wave-1.cycle2.md").write_text(
                """# Review — wave 1, cycle 2

Wave verdict: pass
Cycle: 2
Depth: full
Tasks reviewed: 2

## T001 — demo: pass

- ✅ demo works — still passes after fix

## T002 — fix demo: pass

- ✅ fix closes external review finding

## Intent coverage

### SC1 — demo works: pass

- ✅ both tasks covered in cycle two
""",
                encoding="utf-8",
            )

            self.assertEqual(discussion_validate.review_cycle_counts(project), [2])

    def test_blocked_cycle_one_with_stale_sc_heading(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            project = Path(temporary_directory)
            for directory in ("intent", "plan", "tasks", "review"):
                (project / directory).mkdir()
            (project / "intent" / "INTENT.md").write_text(
                "# Intent\n\n## Success criteria\n\n1. demo works\n",
                encoding="utf-8",
            )
            (project / "plan" / "PLAN.md").write_text(
                """# Plan

## Wave 1 — demo

| Task | Title | Deps | Files |
|------|-------|------|-------|
| T001 | demo | — | src/demo.py |

Review depth: full

## Intent coverage

| Criterion | Task | Acceptance |
|-----------|------|------------|
| SC1 | T001 | AC1 |
""",
                encoding="utf-8",
            )
            (project / "tasks" / "T001-demo.md").write_text(
                "---\nid: T001\ntitle: demo\nwave: 1\n---\n",
                encoding="utf-8",
            )
            (project / "review" / "wave-1.cycle1.md").write_text(
                """# Review — wave 1, cycle 1

Wave verdict: blocked
Cycle: 1
Depth: full
Tasks reviewed: 1

## T001 — demo: fail

- ❌ demo works — blocked on SC wording slip

## Intent coverage

### SC1 — demo works (paraphrased): fail

- ❌ stale heading text from blocked cycle one
""",
                encoding="utf-8",
            )
            (project / "review" / "wave-1.cycle2.md").write_text(
                """# Review — wave 1, cycle 2

Wave verdict: pass
Cycle: 2
Depth: full
Tasks reviewed: 1

## T001 — demo: pass

- ✅ demo works — cycle two passes with exact heading

## Intent coverage

### SC1 — demo works: pass

- ✅ conforming heading in authoritative cycle
""",
                encoding="utf-8",
            )

            self.assertEqual(discussion_validate.review_cycle_counts(project), [2])


    def test_template_comment_does_not_make_a_wave_a_repair_wave(self) -> None:
        # The stock task template mentions "## Review findings" inside a comment;
        # only a parsed section marks a repair wave (parity with build_state's
        # _sections rule), or every ordinary wave would waive its review.
        comment = (
            "<!-- Fix tasks only: add ## Review findings before Log, with one\n"
            "     ### <canonical locator> block per group. -->\n"
        )
        for name, task_body, repaired in (
            ("comment-mention", comment, False),
            ("parsed-section", comment + "\n## Review findings\n", True),
        ):
            with self.subTest(case=name), tempfile.TemporaryDirectory() as directory:
                project = Path(directory)
                for directory_name in ("intent", "plan", "tasks", "review"):
                    (project / directory_name).mkdir()
                (project / "intent" / "INTENT.md").write_text(
                    "# Intent\n\n## Success criteria\n\n1. demo works\n",
                    encoding="utf-8",
                )
                (project / "plan" / "PLAN.md").write_text(
                    """# Plan

## Wave 1 — demo

| Task | Title | Deps | Files |
|------|-------|------|-------|
| T001 | demo | — | src/demo.py |

Review depth: full

## Intent coverage

| Criterion | Task | Acceptance |
|-----------|------|------------|
| SC1 | T001 | AC1 |
""",
                    encoding="utf-8",
                )
                (project / "tasks" / "T001-demo.md").write_text(
                    f"---\nid: T001\ntitle: demo\nwave: 1\n---\n\n{task_body}",
                    encoding="utf-8",
                )
                if repaired:
                    self.assertEqual(discussion_validate.review_cycle_counts(project), [])
                else:
                    with self.assertRaisesRegex(
                        ArchiveError, "wave 1 has no review cycle"
                    ):
                        discussion_validate.review_cycle_counts(project)

    def test_appended_repair_wave_is_judged_by_its_source_wave_next_cycle(self) -> None:
        # Issue #361: an appended fix wave's tasks all carry Review findings, so
        # the wave needs no canonical review of its own; the source wave's next
        # cycle judges it. A review it does have is still validated.
        for own_review, expected in ((False, [2]), (True, [2, 1])):
            with self.subTest(own_review=own_review), tempfile.TemporaryDirectory() as directory:
                project = Path(directory)
                for directory_name in ("intent", "plan", "tasks", "review"):
                    (project / directory_name).mkdir()
                (project / "intent" / "INTENT.md").write_text(
                    "# Intent\n\n## Success criteria\n\n1. demo works\n",
                    encoding="utf-8",
                )
                (project / "plan" / "PLAN.md").write_text(
                    """# Plan

## Wave 1 — demo

| Task | Title | Deps | Files |
|------|-------|------|-------|
| T001 | demo | — | src/demo.py |

Review depth: full

## Wave 2 — fix wave 1 cycle 1 review findings

Goal: Repair the blocking findings of the wave 1 cycle 1 review without changing source task contracts.
Review depth: full

| Task | Title | Deps | Files |
|------|-------|------|-------|
| T002 | fix demo | T001 | src/demo.py |

## Intent coverage

| Criterion | Task | Acceptance |
|-----------|------|------------|
| SC1 | T001 | AC1 |
""",
                    encoding="utf-8",
                )
                (project / "tasks" / "T001-demo.md").write_text(
                    "---\nid: T001\ntitle: demo\nwave: 1\n---\n",
                    encoding="utf-8",
                )
                (project / "tasks" / "T002-fix.md").write_text(
                    "---\nid: T002\ntitle: fix demo\nwave: 2\ndeps: [T001]\n"
                    "files: [src/demo.py]\n---\n\n## Review findings\n\n"
                    "### src/demo.py: greeting\n\nCriterion: demo works\n\n- greeting misspelled\n",
                    encoding="utf-8",
                )
                (project / "review" / "wave-1.cycle1.md").write_text(
                    """# Review — wave 1, cycle 1

Wave verdict: blocked
Cycle: 1
Depth: full
Tasks reviewed: 1

## T001 — demo: fail

- ❌ demo works — greeting misspelled in the verified tree

## Intent coverage

### SC1 — demo works: fail

- ❌ greeting misspelled in the verified tree
""",
                    encoding="utf-8",
                )
                (project / "review" / "wave-1.cycle2.md").write_text(
                    """# Review — wave 1, cycle 2

Wave verdict: pass
Cycle: 2
Depth: full
Tasks reviewed: 1

## T001 — demo: pass

- ✅ demo works — repair judged at the current HEAD in cycle two

## Intent coverage

### SC1 — demo works: pass

- ✅ repair judged at the current HEAD in cycle two
""",
                    encoding="utf-8",
                )
                if own_review:
                    (project / "review" / "wave-2.cycle1.md").write_text(
                        """# Review — wave 2, cycle 1

Wave verdict: pass
Cycle: 1
Depth: full
Tasks reviewed: 1

## T002 — fix demo: pass

- ✅ fix closes the carried finding — evidence recorded in tests/ExampleTest.py:14 from the Verify output.
""",
                        encoding="utf-8",
                    )

                self.assertEqual(discussion_validate.review_cycle_counts(project), expected)

    def test_appended_repair_wave_review_is_still_gated(self) -> None:
        # A repair wave that does carry a review artifact must pass it: a
        # blocked last cycle refuses exactly like any other wave's.
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            for directory_name in ("intent", "plan", "tasks", "review"):
                (project / directory_name).mkdir()
            (project / "intent" / "INTENT.md").write_text(
                "# Intent\n\n## Success criteria\n\n1. demo works\n",
                encoding="utf-8",
            )
            (project / "plan" / "PLAN.md").write_text(
                """# Plan

## Wave 1 — demo

| Task | Title | Deps | Files |
|------|-------|------|-------|
| T001 | demo | — | src/demo.py |

Review depth: full

## Wave 2 — fix wave 1 cycle 1 review findings

Review depth: full

| Task | Title | Deps | Files |
|------|-------|------|-------|
| T002 | fix demo | T001 | src/demo.py |

## Intent coverage

| Criterion | Task | Acceptance |
|-----------|------|------------|
| SC1 | T001 | AC1 |
""",
                encoding="utf-8",
            )
            (project / "tasks" / "T001-demo.md").write_text(
                "---\nid: T001\ntitle: demo\nwave: 1\n---\n",
                encoding="utf-8",
            )
            (project / "tasks" / "T002-fix.md").write_text(
                "---\nid: T002\ntitle: fix demo\nwave: 2\ndeps: [T001]\n"
                "files: [src/demo.py]\n---\n\n## Review findings\n\n"
                "### src/demo.py: greeting\n\nCriterion: demo works\n\n- greeting misspelled\n",
                encoding="utf-8",
            )
            (project / "review" / "wave-1.cycle1.md").write_text(
                """# Review — wave 1, cycle 1

Wave verdict: pass
Cycle: 1
Depth: full
Tasks reviewed: 1

## T001 — demo: pass

- ✅ demo works — evidence recorded in tests/ExampleTest.py:14 from the Verify output.

## Intent coverage

### SC1 — demo works: pass

- ✅ Evidence recorded in tests/ExampleTest.py:21 from the Verify output.
""",
                encoding="utf-8",
            )
            (project / "review" / "wave-2.cycle1.md").write_text(
                """# Review — wave 2, cycle 1

Wave verdict: blocked
Cycle: 1
Depth: full
Tasks reviewed: 1

## T002 — fix demo: fail

- ❌ fix does not close the carried finding — still reproduced in the verified tree
""",
                encoding="utf-8",
            )

            with self.assertRaisesRegex(ArchiveError, "last review cycle for wave 2"):
                discussion_validate.review_cycle_counts(project)


if __name__ == "__main__":
    unittest.main()
