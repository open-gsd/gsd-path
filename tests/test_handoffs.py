import contextlib
import io
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Optional, Tuple

from scripts import check_handoffs, pipeline_state


RESEARCH_HEAD = "a" * 40


def git(root: Path, *arguments: str) -> None:
    subprocess.run(
        ("git", "-C", str(root), *arguments),
        encoding="utf-8", errors="replace",
        capture_output=True,
        check=True,
    )


def git_output(root: Path, *arguments: str) -> str:
    return subprocess.run(
        ("git", "-C", str(root), *arguments),
        encoding="utf-8", errors="replace",
        capture_output=True,
        check=True,
    ).stdout.strip()


ROADMAP = """# Roadmap — demo

## Milestones

### M001 — demo
Goal: First release
Depends on: []
Surfaces: Demo web app
Status: active
Archive: null
Integrated: null
Scope: in
- First capability
Scope: out
- None
Success criteria
1. First works
Risks
- Delivery risk
Open questions
- None
"""


SURFACE_CONTRACT = """
## Surface contract

### Demo web app — T001

Criteria: SC1
Entry: `/demo`
States: empty shows the starter card, loading a spinner, error a retry, success the report.
Walkthrough:
1. Open `/demo` and see the starter card.
"""


class HandoffValidationTests(unittest.TestCase):
    def write(self, root: Path, relative: str, content: str) -> None:
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content.encode("utf-8"))

    def write_state(
        self, root: Path, phase: str, status: str, project_dir: str = ".project"
    ) -> None:
        branch = "null" if project_dir == ".project/next" else "gsd-path/M001"
        self.write(
            root,
            f"{project_dir}/STATE.md",
            f"""---
pipeline: gsd-path/v2
project: demo
milestone: demo
phase: {phase}
status: {status}
branch: {branch}
archive: null
---

# Project State

## Log
- 2026-08-03 — {phase} — handoff ready
""",
        )

    def write_intent(
        self, root: Path, questions: str, project_dir: str = ".project"
    ) -> None:
        self.write(
            root,
            f"{project_dir}/intent/INTENT.md",
            f"""# Intent — demo

## Open questions
{questions}
""",
        )

    def write_evidence(
        self,
        root: Path,
        dimension: str,
        project_dir: str = ".project",
        questions=("Which domain applies?",),
    ) -> None:
        assigned = "; ".join(questions) if questions else "none"
        answers = (
            "\n".join(
                f"- {question} → The evidence answers this with the cited source."
                for question in questions
            )
            if questions
            else "- none"
        )
        self.write(
            root,
            f"{project_dir}/research/evidence-{dimension}.md",
            f"""# Evidence — {dimension}

Dimension: {dimension}
Questions assigned: {assigned}

## Finding: {dimension} finding

- **Claim**: The {dimension} claim is falsifiable.
- **Source**: https://example.test/{dimension}
- **Confidence**: high
- **Why it matters here**: It affects the demo intent.

## Assigned questions — answers

{answers}
""",
        )

    def write_research_handoff(
        self, root: Path, project_dir: str = ".project"
    ) -> None:
        self.write(
            root,
            f"{project_dir}/research/RESEARCH.md",
            f"""# Research Handoff

Phase: research
Status: complete
Intent: `{project_dir}/intent/INTENT.md`

## Dispatch
- `domain` — dispatched → `{project_dir}/research/evidence-domain.md` — assigned question
- `stack` — skipped → none — intent settles the stack
- `pitfalls` — skipped → none — no risk was assigned
- `similar` — skipped → none — no comparison is needed

## Question assignments
- `[RESEARCH] Which domain applies?` → `domain`
""",
        )
        self.write_evidence(root, "domain", project_dir)

    def write_dimension_assignment_case(
        self,
        root: Path,
        assignment_rows,
        dispatched_dimensions=("stack", "pitfalls"),
        questions=("Which approach is viable?",),
    ) -> None:
        self.write_state(root, "research", "active")
        question_text = "".join(f"- [RESEARCH] {question}\n" for question in questions)
        self.write_intent(root, question_text)

        dispatch_rows = []
        for dimension in check_handoffs.STANDARD_DIMENSIONS:
            if dimension in dispatched_dimensions:
                dispatch_rows.append(
                    f"- `{dimension}` — dispatched → `.project/research/evidence-{dimension}.md` — assigned question"
                )
            else:
                dispatch_rows.append(
                    f"- `{dimension}` — skipped → none — no question needs this dimension"
                )
        handoff = "\n".join(
            [
                "# Research Handoff",
                "",
                "Phase: research",
                "Status: complete",
                "Intent: `.project/intent/INTENT.md`",
                "",
                "## Dispatch",
                *dispatch_rows,
                "",
                "## Question assignments",
                *assignment_rows,
                "",
            ]
        )
        self.write(root, ".project/research/RESEARCH.md", handoff)
        for dimension in dispatched_dimensions:
            self.write_evidence(root, dimension, questions=questions)

    def write_research_assignment_case(
        self,
        root: Path,
        questions: Tuple[str, ...],
        assignments: Tuple[str, ...],
        target: str = "domain",
        evidence_questions: Optional[Tuple[str, ...]] = None,
    ) -> None:
        self.write_state(root, "research", "active")
        self.write_intent(
            root,
            "".join(f"- [RESEARCH] {question}\n" for question in questions),
        )
        self.write_research_handoff(root)
        handoff_path = root / ".project/research/RESEARCH.md"
        handoff = handoff_path.read_text(encoding="utf-8")
        before, marker, _after = handoff.partition("## Question assignments\n")
        self.assertTrue(marker)
        rows = "".join(f"- {assignment} → `{target}`\n" for assignment in assignments)
        handoff_path.write_text(
            before + marker + rows,
            encoding="utf-8",
        )
        self.write_evidence(
            root,
            "domain",
            questions=questions if evidence_questions is None else evidence_questions,
        )

    def write_custom_only_research_handoff(self, root: Path) -> None:
        self.write(
            root,
            ".project/research/RESEARCH.md",
            """# Research Handoff

Phase: research
Status: complete
Intent: `.project/intent/INTENT.md`

## Dispatch
- `domain` — skipped → none — no domain question was assigned
- `stack` — skipped → none — the stack is settled
- `pitfalls` — skipped → none — no risk was assigned
- `similar` — skipped → none — no comparison is needed
- `security` — dispatched → `.project/research/evidence-security.md` — an intent risk needs a focused check

## Question assignments
- none
""",
        )
        self.write_evidence(root, "security", questions=())

    def test_research_handoff_program_flow_uses_charter(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_state(root, "research", "active")
            self.write(
                root,
                ".project/CHARTER.md",
                "# Charter — demo\n\n## Open questions\n- [RESEARCH] Which domain applies?\n",
            )
            self.write_research_handoff(root)
            handoff = root / ".project" / "research" / "RESEARCH.md"
            handoff.write_bytes(
                handoff.read_text(encoding="utf-8").replace(
                    "Intent: `.project/intent/INTENT.md`",
                    "Intent: `.project/CHARTER.md`",
                ).encode("utf-8"),
            )

            result = check_handoffs.validate_research(root)

            self.assertEqual(result["phase"], "research")
            self.assertEqual(result["dispatched"], ["domain"])

    def test_research_handoff_intent_wins_when_both_exist(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_state(root, "research", "active")
            self.write_intent(root, "- [RESEARCH] Which domain applies?\n")
            self.write(root, ".project/CHARTER.md", "# Charter — demo\n")
            self.write_research_handoff(root)

            result = check_handoffs.validate_research(root)

            self.assertEqual(result["phase"], "research")

    def test_research_handoff_program_flow_rejects_intent_pointer(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_state(root, "research", "active")
            self.write(
                root,
                ".project/CHARTER.md",
                "# Charter — demo\n\n## Open questions\n- [RESEARCH] Which domain applies?\n",
            )
            self.write_research_handoff(root)

            with self.assertRaises(check_handoffs.HandoffError) as failure:
                check_handoffs.validate_research(root)
            self.assertIn("must point to .project/CHARTER.md", str(failure.exception))

    def test_research_handoff_validates_dispatch_and_question_assignment(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_state(root, "research", "active")
            self.write_intent(root, "- [RESEARCH] Which domain applies?\n")
            self.write_research_handoff(root)

            result = check_handoffs.validate_research(root)

            self.assertEqual(result["phase"], "research")
            self.assertEqual(result["dispatched"], ["domain"])
            self.assertEqual(result["skipped"], ["pitfalls", "similar", "stack"])

    def test_research_question_can_target_multiple_dispatched_dimensions(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_dimension_assignment_case(
                root,
                ("- `[RESEARCH] Which approach is viable?` → `stack`, `pitfalls`",),
            )

            result = check_handoffs.validate_research(root)

            self.assertEqual(result["dispatched"], ["pitfalls", "stack"])
            self.assertEqual(result["questions"], 1)
            for dimension in ("stack", "pitfalls"):
                evidence = (root / f".project/research/evidence-{dimension}.md").read_text(
                    encoding="utf-8"
                )
                self.assertIn("Questions assigned: Which approach is viable?", evidence)

    def test_research_multi_dimension_assignment_requires_each_evidence_file(self) -> None:
        for dimension in ("stack", "pitfalls"):
            with self.subTest(dimension=dimension), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                self.write_dimension_assignment_case(
                    root,
                    ("- `[RESEARCH] Which approach is viable?` → `stack`, `pitfalls`",),
                )
                (root / f".project/research/evidence-{dimension}.md").unlink()

                with self.assertRaisesRegex(check_handoffs.HandoffError, dimension):
                    check_handoffs.validate_research(root)

    def test_research_multi_dimension_assignments_reject_invalid_rows(self) -> None:
        question_row = "- `[RESEARCH] Which approach is viable?` → `stack`, `pitfalls`"
        cases = (
            (
                "repeated target",
                ("- `[RESEARCH] Which approach is viable?` → `stack`, `stack`",),
                "repeats a target in a question assignment",
            ),
            (
                "undispatched target",
                ("- `[RESEARCH] Which approach is viable?` → `domain`",),
                "every assigned question must target a dispatched dimension",
            ),
            (
                "repeated question row",
                (question_row, question_row),
                "repeats a question assignment",
            ),
            (
                "mixed none and question row",
                ("- none", question_row),
                "mixes none with question assignments",
            ),
            (
                "unformatted comma-separated targets",
                ("- `[RESEARCH] Which approach is viable?` → `stack`, pitfalls",),
                "malformed question assignment",
            ),
        )
        for name, assignment_rows, error in cases:
            with self.subTest(case=name), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                self.write_dimension_assignment_case(root, assignment_rows)

                with self.assertRaisesRegex(check_handoffs.HandoffError, error):
                    check_handoffs.validate_research(root)

    def test_each_dispatched_dimension_still_needs_an_assigned_question(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_dimension_assignment_case(
                root,
                ("- `[RESEARCH] Which approach is viable?` → `stack`",),
            )

            with self.assertRaisesRegex(
                check_handoffs.HandoffError,
                "dispatched pitfalls has no assigned research question",
            ):
                check_handoffs.validate_research(root)

    def test_research_handoff_accepts_single_and_longer_question_code_spans(self) -> None:
        cases = (
            (
                "Which domain applies?",
                "`[RESEARCH] Which domain applies?`",
            ),
            (
                "Does `Widget` and `sample.json` match?",
                "`` [RESEARCH] Does `Widget` and `sample.json` match? ``",
            ),
            (
                "Does `Widget`, ``raw``, and `sample.json` match?",
                "``` [RESEARCH] Does `Widget`, ``raw``, and `sample.json` match? ```",
            ),
            (
                "Does this marker end in a backtick `",
                "`` [RESEARCH] Does this marker end in a backtick ` ``",
            ),
        )
        for question, assignment in cases:
            with self.subTest(question=question), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                self.write_research_assignment_case(root, (question,), (assignment,))

                result = check_handoffs.validate_research(root)

                self.assertEqual(result["questions"], 1)
                self.assertEqual(result["dispatched"], ["domain"])

    def test_research_handoff_rejects_invalid_question_code_spans(self) -> None:
        question = "Which domain applies?"
        cases = (
            # Opening and closing delimiters must each be one maximal, equal run.
            (question, "``[RESEARCH] Which domain applies?```"),
            (question, "```[RESEARCH] Which domain applies?``"),
            # A body run matching the delimiter length cannot occur inside the span.
            (
                "Does the ``raw`` token work?",
                "`` [RESEARCH] Does the ``raw`` token work? ``",
            ),
            # Padding is removed only as a pair, once at each edge.
            (question, "`` [RESEARCH] Which domain applies?``"),
            (question, "``[RESEARCH] Which domain applies? ``"),
            (question, "``  [RESEARCH] Which domain applies?  ``"),
            (question, "``[RESEARCH] Which domain applies?  ``"),
            # The body must begin with the required marker, and its question must
            # retain exact identity with the approved intent.
            (question, "`` [RESEARCH]Which domain applies? ``"),
            (question, "`` [RESEARCH] Which other domain applies? ``"),
        )
        for intent_question, assignment in cases:
            with self.subTest(assignment=assignment), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                self.write_research_assignment_case(
                    root, (intent_question,), (assignment,)
                )

                with self.assertRaises(check_handoffs.HandoffError):
                    check_handoffs.validate_research(root)

    def test_research_handoff_rejects_multiline_question_assignments(self) -> None:
        question = "Which domain applies?"
        assignment = "`` [RESEARCH] Which domain applies?\n``"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_research_assignment_case(root, (question,), (assignment,))

            with self.assertRaises(check_handoffs.HandoffError):
                check_handoffs.validate_research(root)

    def test_research_handoff_preserves_question_assignment_identity_checks(self) -> None:
        question = "Which domain applies?"
        assignment = "`` [RESEARCH] Which domain applies? ``"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_research_assignment_case(
                root,
                (question, question),
                (assignment, assignment),
            )

            with self.assertRaisesRegex(check_handoffs.HandoffError, "repeats a question assignment"):
                check_handoffs.validate_research(root)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_research_assignment_case(
                root,
                (question,),
                (assignment,),
                target="stack",
            )

            with self.assertRaisesRegex(check_handoffs.HandoffError, "must target a dispatched dimension"):
                check_handoffs.validate_research(root)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_research_assignment_case(
                root,
                (question,),
                (assignment,),
            )
            evidence = root / ".project/research/evidence-domain.md"
            evidence.write_text(
                evidence.read_text(encoding="utf-8").replace(
                    f"- {question} → The evidence answers this with the cited source.\n",
                    "",
                ),
                encoding="utf-8",
            )

            with self.assertRaisesRegex(check_handoffs.HandoffError, "answers do not match"):
                check_handoffs.validate_research(root)

    def test_backtick_question_can_target_multiple_dispatched_dimensions(self) -> None:
        question = "Does `Widget` and ``raw`` match?"
        assignment = (
            "- ``` [RESEARCH] Does `Widget` and ``raw`` match? ``` "
            "→ `stack`, `pitfalls`"
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_dimension_assignment_case(
                root,
                (assignment,),
                questions=(question,),
            )

            result = check_handoffs.validate_research(root)

            self.assertEqual(result["dispatched"], ["pitfalls", "stack"])
            self.assertEqual(result["questions"], 1)
            for dimension in ("stack", "pitfalls"):
                evidence = (root / f".project/research/evidence-{dimension}.md").read_text(
                    encoding="utf-8"
                )
                self.assertIn(f"Questions assigned: {question}", evidence)

    def test_research_can_skip_every_settled_dimension(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_state(root, "research", "active")
            self.write_intent(root, "- None\n")
            self.write(
                root, ".project/research/RESEARCH.md",
                "# Research\n\nPhase: research\nStatus: complete\nIntent: .project/intent/INTENT.md\n\n"
                "## Dispatch\n" + "".join(
                    f"- `{dimension}` — skipped → none — approved intent has no open question\n"
                    for dimension in check_handoffs.STANDARD_DIMENSIONS
                ) + "\n## Question assignments\n- none\n",
            )
            result = check_handoffs.validate_research(root)
            self.assertEqual(result["dispatched"], [])
            self.assertEqual(result["questions"], 0)
            self.assertEqual(set(result["skipped"]), set(check_handoffs.STANDARD_DIMENSIONS))
            self.write_intent(root, "- [RESEARCH] Which domain applies?\n")
            with self.assertRaisesRegex(check_handoffs.HandoffError, "question assignments"):
                check_handoffs.validate_research(root)

    def test_research_transition_validates_evidence_before_writing_state(self):
        source = Path(__file__).resolve().parents[1]
        helpers = [source / "scripts/pipeline_state.py", *sorted(source.glob("skills/*/scripts/pipeline_state.py"))]
        for helper in helpers:
            for track in (".project", ".project/next"):
                for status in ("active", "done"):
                    with self.subTest(helper=helper, track=track, status=status), tempfile.TemporaryDirectory() as directory:
                        root = Path(directory)
                        self.write_state(root, "research", status, track)
                        self.write_intent(root, "- [RESEARCH] Which domain applies?\n", track)
                        self.write_research_handoff(root, track)
                        state = root / track / "STATE.md"
                        evidence = root / track / "research/evidence-domain.md"
                        valid = evidence.read_text(encoding="utf-8")
                        evidence.write_bytes(valid.replace("Questions assigned: Which domain applies?", "Questions assigned: wrong").encode("utf-8"))
                        original = state.read_bytes()
                        command = [sys.executable, "-B", str(helper), "transition", "--repo", str(root),
                                   "--project-dir", track, "--expect-phase", "research", "--expect-status", status,
                                   "--expect-branch", "null" if track.endswith("next") else "gsd-path/M001",
                                   "--expect-archive", "null", "--set-phase", "research" if status == "active" else "decide",
                                   "--set-status", "done" if status == "active" else "active", "--event", "research gate"]
                        failed = subprocess.run(command, capture_output=True, encoding="utf-8", errors="replace")
                        self.assertNotEqual(failed.returncode, 0, failed.stdout)
                        self.assertIn("Questions assigned", failed.stderr)
                        self.assertEqual(state.read_bytes(), original)
                        evidence.write_bytes(valid.encode("utf-8"))
                        passed = subprocess.run(command, capture_output=True, encoding="utf-8", errors="replace")
                        self.assertEqual(passed.returncode, 0, passed.stderr)
                        self.assertNotEqual(state.read_bytes(), original)

    def test_research_handoff_rejects_done_state_before_the_gate(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_state(root, "research", "done")
            self.write_intent(root, "- [RESEARCH] Which domain applies?\n")
            self.write_research_handoff(root)

            with self.assertRaisesRegex(
                check_handoffs.HandoffError,
                "STATE.md must be one of decide/active, research/active",
            ):
                check_handoffs.validate_research(root)

    def test_research_handoff_cli_runs_at_decide_active(self) -> None:
        script = Path(__file__).resolve().parents[1] / "scripts/check_handoffs.py"
        for track in (".project", ".project/next"):
            with self.subTest(track=track), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                self.write_state(root, "decide", "active", track)
                self.write_intent(root, "- [RESEARCH] Which domain applies?\n", track)
                self.write_research_handoff(root, track)
                command = [sys.executable, "-B", str(script), "research",
                           "--repo", str(root), "--project-dir", track]
                passed = subprocess.run(command, capture_output=True, encoding="utf-8", errors="replace")
                self.assertEqual(passed.returncode, 0, passed.stderr)
                self.assertIn('"dispatched": ["domain"]', passed.stdout)

                evidence = root / track / "research/evidence-domain.md"
                evidence.write_bytes(evidence.read_text(encoding="utf-8").replace(
                    "Questions assigned: Which domain applies?", "Questions assigned: wrong").encode("utf-8"))
                failed = subprocess.run(command, capture_output=True, encoding="utf-8", errors="replace")
                self.assertNotEqual(failed.returncode, 0, failed.stdout)
                self.assertIn("Questions assigned", failed.stderr)

    def test_frontmatter_keeps_a_hash_inside_a_quoted_value(self) -> None:
        values = check_handoffs._strict_frontmatter(
            '---\ntitle: "Fix issue #12"  # comment\nfiles: [a.py, "b#.py"] # note\n'
            "deps:\n  - 'T00#1' # first\n---\n",
            "task",
        )
        self.assertEqual(values["title"], "Fix issue #12")
        self.assertEqual(values["files"], ["a.py", "b#.py"])
        self.assertEqual(values["deps"], ["T00#1"])

    def test_placeholder_scan_ignores_code_spans_not_whole_quoted_tokens(self) -> None:
        self.assertEqual(
            check_handoffs._non_placeholder(
                "`Record<ApprovalPolicyV1, { stage: ScheduleSweepStage }>`",
                "x",
            ),
            "Record<ApprovalPolicyV1, { stage: ScheduleSweepStage }>",
        )
        self.assertEqual(
            check_handoffs._non_placeholder("`Queues unavailable: <stored reason>`", "x"),
            "Queues unavailable: <stored reason>",
        )
        with self.assertRaises(check_handoffs.HandoffError) as failure:
            check_handoffs._non_placeholder("`<fill in>`", "label")
        self.assertIn("<fill in>", str(failure.exception))
        with self.assertRaises(check_handoffs.HandoffError) as failure:
            check_handoffs._non_placeholder("Queues unavailable: <stored reason>", "label")
        self.assertIn("<stored reason>", str(failure.exception))

    def test_repair_source_scans_intact_code_spans(self) -> None:
        for ticks in ("`", "``", "```"):
            evidence = f"{ticks}Queues unavailable: <stored reason>{ticks}"
            text = (
                "### SC1 — Demo\n"
                "- **Verdict**: not-met\n"
                f"- **Finding**: {evidence}\n"
                "- **Fix direction**: Restore queues\n"
            )
            with self.subTest(ticks=ticks):
                self.assertEqual(
                    check_handoffs._source_repair_fields("FINAL.md", text, "SC1"),
                    ("Queues unavailable: <stored reason>", "Restore queues"),
                )
                with self.assertRaises(check_handoffs.HandoffError):
                    check_handoffs._source_repair_fields(
                        "FINAL.md", text.replace(evidence, f"{ticks}<record observation>{ticks}"), "SC1"
                    )

    def test_placeholder_checks_accept_comparison_angle_brackets(self) -> None:
        self.assertEqual(
            check_handoffs._non_placeholder("p95 latency < 200ms and > 0", "x"),
            "p95 latency < 200ms and > 0",
        )
        block = "- **Finding**: p95 < 200ms\n- **Fix direction**: <describe the fix>\n"
        self.assertEqual(
            check_handoffs._source_field(block, "Finding", "review"), "p95 < 200ms"
        )
        with self.assertRaises(check_handoffs.HandoffError) as failure:
            check_handoffs._source_field(block, "Fix direction", "review")
        self.assertIn("<describe the fix>", str(failure.exception))
        with self.assertRaises(check_handoffs.HandoffError) as failure:
            check_handoffs._non_placeholder("<fill in>", "label")
        self.assertIn("label still contains the placeholder <fill in>", str(failure.exception))

    def test_task_log_is_exempt_from_the_placeholder_scan(self) -> None:
        """Log is append-only and immutable after landing, so it cannot be repaired."""
        def task(log: str, context: str = "Real context.") -> str:
            return (
                "---\n"
                "id: T001\n"
                "title: Demo task\n"
                "status: pending\n"
                "agent: null\n"
                "base: null\n"
                "worktree: null\n"
                "task_branch: null\n"
                "---\n\n"
                "## Context\n\n" + context + "\n\n"
                "## Approach\n\nReal approach.\n\n"
                "## Interface contract\n\nReal contract.\n\n"
                "## Log\n\n" + log + "\n"
            )

        # Unquoted <name> notation in Log is accepted: coders write key formats.
        check_handoffs._require_task_structure(
            "T001", task("Keyed report-schedule:<versionId>:<instant>."), initial=True
        )
        # The contract fields are still scanned.
        with self.assertRaises(check_handoffs.HandoffError) as failure:
            check_handoffs._require_task_structure(
                "T001", task("Real log.", context="<fill in the context>"), initial=True
            )
        self.assertIn("Context", str(failure.exception))
        for heading in ("Context", "Approach", "Interface contract"):
            for ticks in ("`", "``", "```"):
                with self.subTest(heading=heading, ticks=ticks):
                    text = task("Real log.")
                    body = check_handoffs._section(text, heading).strip()
                    with self.assertRaisesRegex(check_handoffs.HandoffError, heading):
                        check_handoffs._require_task_structure(
                            "T001", text.replace(body, f"{ticks}<record observation>{ticks}"), initial=True
                        )
        # Log must still be non-empty.
        with self.assertRaises(check_handoffs.HandoffError) as failure:
            check_handoffs._require_task_structure("T001", task(""), initial=True)
        self.assertIn("Log", str(failure.exception))

    def test_research_handoff_rejects_placeholder_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_state(root, "research", "active")
            self.write_intent(root, "- [RESEARCH] Which domain applies?\n")
            self.write_research_handoff(root)
            template = (
                Path(__file__).resolve().parents[1]
                / "skills/gsd-path/templates/evidence.md"
            ).read_text(encoding="utf-8")
            self.write(root, ".project/research/evidence-domain.md", template)

            with self.assertRaisesRegex(
                check_handoffs.HandoffError, "evidence dimension|placeholder"
            ):
                check_handoffs.validate_research(root)

    def test_research_handoff_rejects_an_unanswered_assigned_question(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_state(root, "research", "active")
            self.write_intent(root, "- [RESEARCH] Which domain applies?\n")
            self.write_research_handoff(root)
            evidence = root / ".project/research/evidence-domain.md"
            evidence.write_bytes(
                evidence.read_text(encoding="utf-8").replace(
                    "- Which domain applies? → The evidence answers this with the cited source.\n",
                    "",
                ).encode("utf-8"),
            )

            with self.assertRaisesRegex(
                check_handoffs.HandoffError, "answers do not match"
            ):
                check_handoffs.validate_research(root)

    def test_research_evidence_gate_reports_every_format_error(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_dimension_assignment_case(
                root,
                ("- `[RESEARCH] Which approach is viable?` → `stack`, `pitfalls`",),
            )
            for dimension, confidence in (
                ("stack", "medium (code read, not executed)"),
                ("pitfalls", "medium-high"),
            ):
                evidence = root / f".project/research/evidence-{dimension}.md"
                text = evidence.read_text(encoding="utf-8")
                text = text.replace("**Confidence**: high", f"**Confidence**: {confidence}", 1)
                text = text.replace(
                    "Questions assigned: Which approach is viable?",
                    "Questions assigned: [RESEARCH] Which approach is viable?",
                    1,
                )
                if dimension == "stack":
                    text = text.replace(
                        "The stack claim is falsifiable.",
                        "The token <type>:<value> is not a real claim.",
                        1,
                    )
                evidence.write_text(text, encoding="utf-8")

            with self.assertRaises(check_handoffs.HandoffError) as failure:
                check_handoffs.validate_research(root)
            message = str(failure.exception)
            for fragment in (
                "evidence-stack.md Questions assigned must be 'Which approach is viable?'",
                "evidence-pitfalls.md Questions assigned must be 'Which approach is viable?'",
                "evidence-stack.md finding has invalid Confidence: medium (code read, not executed)",
                "evidence-pitfalls.md finding has invalid Confidence: medium-high",
                "evidence-stack.md finding Claim still contains the placeholder <type>",
            ):
                self.assertIn(fragment, message)

    def test_research_handoff_rejects_an_unassigned_intent_question(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_state(root, "research", "active")
            self.write_intent(
                root,
                "- [RESEARCH] Which domain applies?\n- [RESEARCH] Which risk matters?\n",
            )
            self.write_research_handoff(root)

            with self.assertRaises(check_handoffs.HandoffError):
                check_handoffs.validate_research(root)

    def test_research_rejects_a_settled_standard_dispatch(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_state(root, "research", "active")
            self.write_intent(root, "- none\n")
            self.write_research_handoff(root)
            handoff = root / ".project/research/RESEARCH.md"
            handoff.write_bytes(handoff.read_text(encoding="utf-8").replace(
                "- `[RESEARCH] Which domain applies?` → `domain`", "- none"
            ).encode("utf-8"))
            self.write_evidence(root, "domain", questions=())
            with self.assertRaisesRegex(check_handoffs.HandoffError, "no assigned research question"):
                check_handoffs.validate_research(root)

    def test_research_handoff_rejects_dispatch_without_a_question(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_state(root, "research", "active")
            self.write_intent(root, "")
            self.write_custom_only_research_handoff(root)

            with self.assertRaisesRegex(check_handoffs.HandoffError, "no assigned research question"):
                check_handoffs.validate_research(root)

    def write_review_sources(self, root: Path, project_dir: str = ".project") -> None:
        self.write(
            root,
            f"{project_dir}/review/FINAL.md",
            f"""# Final Review — demo

Reviewed HEAD: {RESEARCH_HEAD}
Overall verdict: blocked

### SC1 — demo works
- **Verdict**: not-met
- **Finding**: The demo does not run.
- **Fix direction**: Make the demo run and rerun the criterion.

### SC2 — unrelated criterion
- **Verdict**: met
- **Check**: `python -m unittest`
- **Observed**: The unrelated criterion passed.
- **Reference**: tests/test_demo.py
- **Finding**: none
- **Fix direction**: none
""",
        )
        self.write(
            root,
            f"{project_dir}/review/final-gap-1.md",
            f"""# Gap Review — 1: project verify

Reviewed HEAD: {RESEARCH_HEAD}
Gap verdict: blocked
Risk: project Verify

## Finding

- **Found**: The project Verify risk is blocked.
- **Fix direction**: Run project Verify at the reviewed HEAD and fix the failure.
""",
        )

    def write_patch_findings(self, root: Path, project_dir: str = ".project") -> None:
        self.write(
            root,
            f"{project_dir}/review/PATCH-FINDINGS.md",
            f"""# Patch Findings

Reviewed HEAD: {RESEARCH_HEAD}
State: ship/blocked

## Findings
### P001 — demo criterion
- **Source**: `{project_dir}/review/FINAL.md`
- **Locator**: `SC1`
- **Evidence**: The demo does not run.
- **Fix direction**: Make the demo run and rerun the criterion.

### P002 — project verify
- **Source**: `{project_dir}/review/final-gap-1.md`
- **Locator**: `Risk: project Verify`
- **Evidence**: The project Verify risk is blocked.
- **Fix direction**: Run project Verify at the reviewed HEAD and fix the failure.
""",
        )

    def test_patch_findings_validate_selected_sources_and_reviewed_head(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_state(root, "ship", "blocked")
            self.write_review_sources(root)
            self.write_patch_findings(root)

            result = check_handoffs.validate_patch_findings(root)

            self.assertEqual(result["phase"], "ship")
            self.assertEqual(result["findings"], ["P001", "P002"])
            self.assertEqual(result["reviewed_head"], RESEARCH_HEAD)

    def write_plan_state_log(self, root: Path, *log: str) -> None:
        self.write_state(root, "plan", "active")
        state = root / ".project/STATE.md"
        text = state.read_text(encoding="utf-8")
        state.write_bytes(
            text.replace("- 2026-08-03 — plan — handoff ready\n", "".join(
                f"- 2026-08-03 — {entry}\n" for entry in log
            )).encode("utf-8"),
        )

    def test_patch_findings_accept_a_reopened_patch_plan(self) -> None:
        logs = {
            "reopened": (
                "ship — final review blocked",
                "plan — patch plan reopened",
            ),
            "resumed": (
                "ship — final review blocked",
                "plan — patch plan reopened",
                "plan — patch planner blocked",
                "plan — planning resumed",
            ),
        }
        for name, log in logs.items():
            with self.subTest(log=name), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                self.write_plan_state_log(root, *log)
                self.write_review_sources(root)
                self.write_patch_findings(root)

                result = check_handoffs.validate_patch_findings(root)

                self.assertEqual(result["findings"], ["P001", "P002"])
                self.assertEqual(result["reviewed_head"], RESEARCH_HEAD)

    def test_patch_findings_reject_plan_active_without_a_patch_reopen(self) -> None:
        logs = {
            "normal plan": ("decide — decide approved", "plan — planning started"),
            "normal resume": (
                "plan — planning started",
                "plan — planner blocked",
                "plan — planning resumed",
            ),
            "earlier reopen": (
                "plan — patch plan reopened",
                "build — build started",
                "plan — build repair planning",
            ),
        }
        for name, log in logs.items():
            with self.subTest(log=name), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                self.write_plan_state_log(root, *log)
                self.write_review_sources(root)
                self.write_patch_findings(root)

                with self.assertRaisesRegex(
                    check_handoffs.HandoffError,
                    "STATE.md must be one of ship/blocked, found plan/active",
                ):
                    check_handoffs.validate_patch_findings(root)

    def test_patch_findings_reopened_plan_still_requires_the_reviewed_head(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_plan_state_log(
                root, "ship — final review blocked", "plan — patch plan reopened"
            )
            self.write_review_sources(root)
            self.write_patch_findings(root)
            final_review = root / ".project/review/FINAL.md"
            final_review.write_bytes(
                final_review.read_text(encoding="utf-8").replace(
                    RESEARCH_HEAD, "b" * 40
                ).encode("utf-8"),
            )

            with self.assertRaisesRegex(check_handoffs.HandoffError, "Reviewed HEAD differs"):
                check_handoffs.validate_patch_findings(root)

    def test_patch_findings_explain_the_full_gap_locator_requirement(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_state(root, "ship", "blocked")
            self.write_review_sources(root)
            self.write_patch_findings(root)
            patch = root / ".project/review/PATCH-FINDINGS.md"
            patch.write_bytes(
                patch.read_text(encoding="utf-8").replace(
                    "`Risk: project Verify`", "`project Verify`", 1
                ).encode("utf-8"),
            )

            with self.assertRaises(check_handoffs.HandoffError) as failure:
                check_handoffs.validate_patch_findings(root)

            message = str(failure.exception)
            self.assertIn("full 'Risk: ...' line", message)
            self.assertIn("Risk: project Verify", message)

    def test_patch_findings_explain_exact_gap_fields_for_evidence_and_fix_direction(self) -> None:
        source_values = {
            "Evidence": (
                "The project Verify risk is blocked.",
                "The verification is blocked.",
            ),
            "Fix direction": (
                "Run project Verify at the reviewed HEAD and fix the failure.",
                "Rerun the verification.",
            ),
        }
        for field, (expected, paraphrase) in source_values.items():
            with self.subTest(field=field), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                self.write_state(root, "ship", "blocked")
                self.write_review_sources(root)
                self.write_patch_findings(root)
                patch = root / ".project/review/PATCH-FINDINGS.md"
                patch.write_bytes(
                    patch.read_text(encoding="utf-8").replace(
                        f"- **{field}**: {expected}",
                        f"- **{field}**: {paraphrase}",
                        1,
                    ).encode("utf-8"),
                )

                with self.assertRaises(check_handoffs.HandoffError) as failure:
                    check_handoffs.validate_patch_findings(root)

                message = str(failure.exception)
                self.assertIn(f"{field} must equal the source's", message)
                self.assertIn("copy it verbatim", message)
                self.assertIn(expected, message)

    def test_patch_findings_reject_a_source_with_a_different_reviewed_head(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_state(root, "ship", "blocked")
            self.write_review_sources(root)
            self.write_patch_findings(root)
            final_review = root / ".project/review/FINAL.md"
            final_review.write_bytes(
                final_review.read_text(encoding="utf-8").replace(
                    RESEARCH_HEAD, "b" * 40
                ).encode("utf-8"),
            )

            with self.assertRaises(check_handoffs.HandoffError):
                check_handoffs.validate_patch_findings(root)

    def test_patch_findings_reject_a_passing_success_criterion(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_state(root, "ship", "blocked")
            self.write_review_sources(root)
            self.write_patch_findings(root)
            patch = root / ".project/review/PATCH-FINDINGS.md"
            patch.write_bytes(
                patch.read_text(encoding="utf-8").replace("`SC1`", "`SC2`", 1).encode("utf-8"),
            )

            with self.assertRaises(check_handoffs.HandoffError):
                check_handoffs.validate_patch_findings(root)

    def test_patch_findings_reject_fabricated_source_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_state(root, "ship", "blocked")
            self.write_review_sources(root)
            self.write_patch_findings(root)
            patch = root / ".project/review/PATCH-FINDINGS.md"
            patch.write_bytes(
                patch.read_text(encoding="utf-8").replace(
                    "The demo does not run.", "An invented failure.", 1
                ).encode("utf-8"),
            )

            with self.assertRaises(check_handoffs.HandoffError):
                check_handoffs.validate_patch_findings(root)

    def test_patch_findings_reject_a_malformed_finding_heading(self) -> None:
        for malformed in ("### P02 — project verify", "### P002 project verify"):
            with self.subTest(malformed=malformed), \
                    tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                self.write_state(root, "ship", "blocked")
                self.write_review_sources(root)
                self.write_patch_findings(root)
                patch = root / ".project/review/PATCH-FINDINGS.md"
                patch.write_bytes(
                    patch.read_text(encoding="utf-8").replace(
                        "### P002 — project verify", malformed
                    ).encode("utf-8"),
                )

                with self.assertRaises(check_handoffs.HandoffError) as failure:
                    check_handoffs.validate_patch_findings(root)
                self.assertIn("P### ids", str(failure.exception))

    def test_research_handoff_passes_under_next_project_dir(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_state(root, "research", "active", ".project/next")
            self.write_intent(
                root, "- [RESEARCH] Which domain applies?\n", ".project/next"
            )
            self.write_research_handoff(root, ".project/next")

            exit_code = check_handoffs.main(
                ["research", "--repo", str(root), "--project-dir", ".project/next"]
            )

            self.assertEqual(exit_code, 0)

    def test_research_handoff_ignores_default_project_dir_in_lookahead(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_state(root, "research", "active")
            self.write_intent(root, "- [RESEARCH] Which domain applies?\n")
            self.write_research_handoff(root)

            with self.assertRaises(check_handoffs.HandoffError):
                check_handoffs.validate_research(root, ".project/next")

    def test_patch_findings_are_illegal_under_next_project_dir(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_state(root, "ship", "blocked", ".project/next")
            self.write_review_sources(root, ".project/next")
            self.write_patch_findings(root, ".project/next")

            with self.assertRaisesRegex(
                check_handoffs.HandoffError, "ship phase requires a branch"
            ):
                check_handoffs.validate_patch_findings(root, ".project/next")

    def test_patch_findings_ignore_default_project_dir_in_lookahead(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_state(root, "ship", "blocked")
            self.write_review_sources(root)
            self.write_patch_findings(root)

            with self.assertRaises(check_handoffs.HandoffError):
                check_handoffs.validate_patch_findings(root, ".project/next")

    def test_project_dir_rejects_an_absolute_path(self) -> None:
        with self.assertRaises(SystemExit):
            check_handoffs.main(
                ["research", "--repo", ".", "--project-dir", "/abs/path"]
            )

    def test_project_dir_rejects_parent_traversal(self) -> None:
        with self.assertRaises(SystemExit):
            check_handoffs.main(["research", "--repo", ".", "--project-dir", "../x"])

    def write_intent_criteria(
        self, root: Path, project_dir: str = ".project", surfaces: str = "none"
    ) -> None:
        self.write(
            root,
            f"{project_dir}/intent/INTENT.md",
            f"""# Intent — demo

Surfaces: {surfaces}

## Success criteria

1. The demo command prints hello.
2. The demo test suite is green.
""",
        )

    def write_plan_coverage(
        self,
        root: Path,
        rows: str = "| SC1 | T001 | AC1 |\n| SC2 | T002 | AC1 |\n",
        task_rows: str = (
            "| T001 | Demo task T001 | — | src/app.py |\n"
            "| T002 | Demo task T002 | — | tests/test_app.py |\n"
        ),
        surface_contract: str = "",
        project_dir: str = ".project",
    ) -> None:
        self.write(
            root,
            f"{project_dir}/plan/PLAN.md",
            f"""# Plan — demo

Project verify: `python3 -m unittest discover`

## Config

- max_review_cycles: 3
- wave_budget: none
- review_panel: off

## Wave 1 — demo

Goal: Prove the demo behavior.
Review depth: full

| Task | Title | Deps | Files |
|------|-------|------|-------|
{task_rows}
{surface_contract}
## Intent coverage

| Criterion | Task | Acceptance |
|-----------|------|------------|
{rows}
""",
        )

    def write_coverage_task(
        self,
        root: Path,
        task_id: str,
        owns: str,
        acceptance: str = "1. The demo behavior holds.",
        verify: str = "",
        wave: int = 1,
        deps: str = "[]",
        files: str = "",
        project_dir: str = ".project",
    ) -> None:
        task_file = files or (
            "src/app.py" if task_id == "T001" else "tests/test_app.py"
        )
        verify_command = verify or f"python3 {task_file}"
        self.write(
            root,
            f"{project_dir}/tasks/{task_id}-demo.md",
            f"""---
id: {task_id}
title: Demo task {task_id}
wave: {wave}
deps: {deps}
status: pending
agent: null
base: null
worktree: null
task_branch: null
files:
  - {task_file}
---

# {task_id} — demo

## Context

The task implements the demo.

## Approach

- Keep the existing command.

## Interface contract

- None

## Intent coverage

{owns}

## Acceptance criteria

{acceptance}

## Verify

```bash
{verify_command}
```

## Log

- 2026-08-22 — created by planner
""",
        )

    def write_plan_handoff(self, root: Path, project_dir: str = ".project") -> None:
        self.write_state(root, "plan", "active", project_dir)
        self.write_intent_criteria(root, project_dir)
        self.write_plan_coverage(root, project_dir=project_dir)
        self.write_coverage_task(
            root,
            "T001",
            "- SC1",
            acceptance="1. The demo command prints hello.",
            project_dir=project_dir,
        )
        self.write_coverage_task(
            root,
            "T002",
            "- SC2",
            acceptance="1. The demo test suite is green.",
            project_dir=project_dir,
        )

    def test_project_prepare_requires_one_real_command_when_present(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_plan_handoff(root)
            plan = root / ".project/plan/PLAN.md"
            text = plan.read_text(encoding="utf-8")
            for value in ("", "`<command>`", "none", "install\nProject prepare: more",
                          "# TODO", "` # TODO `", "``# TODO``"):
                with self.subTest(value=value), self.assertRaisesRegex(check_handoffs.HandoffError, "Project prepare"):
                    plan.write_text(text.replace("## Config", f"Project prepare: {value}\n## Config"), encoding="utf-8")
                    check_handoffs.validate_plan(root)

    def test_project_prepare_preserves_shell_substitutions(self) -> None:
        for command in ("mkdir -p cache/`uname -s`", "`which python3` scripts/prepare.py",
                        "`which mkdir` -p cache/`uname -s`", "bash scripts/prepare.sh"):
            for value in (command, f"` {command} `", f"`` {command} ``"):
                with self.subTest(value=value):
                    self.assertEqual(check_handoffs.project_prepare(f"Project prepare: {value}"), command)

    def test_build_plan_gate_preserves_progress_and_checks_contracts(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_plan_handoff(root)
            task = root / ".project/tasks/T001-demo.md"
            progressed = task.read_text(encoding="utf-8").replace("status: pending", "status: done").replace(
                "base: null", "base: " + "a" * 40
            ).replace("agent: null", "agent: /root/build_t001")
            task.write_bytes(progressed.encode("utf-8"))
            # Patch mode: a landed task keeps its metadata while planning reopens.
            self.assertEqual(check_handoffs.validate_plan(root)["tasks"], 2)
            task.write_bytes(progressed.replace("status: done", "status: pending").encode("utf-8"))
            with self.assertRaisesRegex(check_handoffs.HandoffError, "initially"):
                check_handoffs.validate_plan(root)
            task.write_bytes(progressed.encode("utf-8"))
            self.write_state(root, "build", "active")
            self.assertEqual(check_handoffs.validate_plan(root)["tasks"], 2)
            self.assertEqual(task.read_text(encoding="utf-8"), progressed)
            task.write_bytes(progressed.replace("- SC1", "- SC2").encode("utf-8"))
            with self.assertRaisesRegex(check_handoffs.HandoffError, "Intent coverage"):
                check_handoffs.validate_plan(root)

    def test_plan_coverage_maps_each_success_criterion(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_plan_handoff(root)

            result = check_handoffs.validate_plan(root)

            self.assertEqual(result["phase"], "plan")
            self.assertEqual(result["criteria"], ["SC1", "SC2"])
            self.assertEqual(result["rows"], 2)
            self.assertEqual(result["tasks"], 2)

    def test_plan_preserves_inline_code_in_surface_names(self) -> None:
        surface = "CLI — `reports.py STORE total`; `reports.py STORE csv`"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_plan_handoff(root)
            self.write_intent_criteria(root, surfaces=surface)
            self.write_plan_coverage(
                root,
                surface_contract=SURFACE_CONTRACT.replace("Demo web app", surface),
            )

            result = check_handoffs.validate_plan(root)

            self.assertEqual(result["surfaces"], {surface: "T001"})

    def test_plan_accepts_typed_interface_and_rejects_unfilled_body(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_plan_handoff(root)
            task = root / ".project/tasks/T001-demo.md"
            text = task.read_text(encoding="utf-8").replace(
                "## Interface contract\n\n- None",
                "## Interface contract\n\n- `total_amount(records) -> int`: return the sum.",
            )
            task.write_bytes(text.encode("utf-8"))
            self.assertEqual(check_handoffs.validate_plan(root)["tasks"], 2)
            task.write_bytes(text.replace("return the sum.", "<fill in>").encode("utf-8"))
            with self.assertRaisesRegex(check_handoffs.HandoffError, "placeholder"):
                check_handoffs.validate_plan(root)

    def test_plan_coverage_rejects_an_omitted_criterion(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_plan_handoff(root)
            self.write_plan_coverage(root, rows="| SC1 | T001 | AC1 |\n")
            self.write_coverage_task(root, "T002", "- None")

            with self.assertRaises(check_handoffs.HandoffError) as failure:
                check_handoffs.validate_plan(root)
            self.assertIn("omits SC2", str(failure.exception))

    def withdraw_t001(self, root: Path, *, citation: bool = True,
                      keep_owns: bool = True, section: str = "## Log") -> None:
        task = root / ".project/tasks/T001-demo.md"
        text = task.read_text(encoding="utf-8")
        text = text.replace("status: pending", "status: withdrawn")
        if not keep_owns:
            text = text.replace(
                "## Intent coverage\n\n- SC1", "## Intent coverage\n\n- None"
            )
        if citation:
            text = text.replace(
                section,
                f'{section}\n\n- Withdrawn — 2026-10-26: "owner rules this out of scope"',
            )
        task.write_bytes(text.encode("utf-8"))

    def test_plan_blocks_an_uncited_withdrawn_tombstone(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_plan_handoff(root)
            self.write_state(root, "build", "active")
            self.withdraw_t001(root, citation=False)

            with self.assertRaisesRegex(
                check_handoffs.HandoffError, "withdrawn without an owner citation"
            ):
                check_handoffs.validate_plan(root)

    def test_plan_rejects_a_criterion_still_owned_by_a_withdrawn_task(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_plan_handoff(root)
            self.write_state(root, "build", "active")
            self.withdraw_t001(root)

            with self.assertRaisesRegex(
                check_handoffs.HandoffError, "still owned by withdrawn T001"
            ):
                check_handoffs.validate_plan(root)

    def test_plan_accepts_a_withdrawn_task_once_its_criterion_is_re_owned(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_plan_handoff(root)
            self.write_state(root, "build", "active")
            self.withdraw_t001(root, keep_owns=False)
            self.write_plan_coverage(
                root, rows="| SC1 | T002 | AC1 |\n| SC2 | T002 | AC1 |\n"
            )
            self.write_coverage_task(root, "T002", "- SC1\n- SC2")

            result = check_handoffs.validate_plan(root)

            self.assertEqual(result["tasks"], 2)

    def test_plan_phase_accepts_a_cited_withdrawn_tombstone(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_plan_handoff(root)
            self.write_state(root, "plan", "active")
            self.withdraw_t001(root, keep_owns=False)
            self.write_plan_coverage(
                root, rows="| SC1 | T002 | AC1 |\n| SC2 | T002 | AC1 |\n"
            )
            self.write_coverage_task(root, "T002", "- SC1\n- SC2")

            result = check_handoffs.validate_plan(root)

            self.assertEqual(result["tasks"], 2)

    def test_only_unlanded_tasks_may_not_depend_on_a_withdrawn_task(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_plan_handoff(root)
            self.write_state(root, "build", "active")
            self.withdraw_t001(root, keep_owns=False)
            self.write_plan_coverage(
                root, rows="| SC1 | T002 | AC1 |\n| SC2 | T002 | AC1 |\n"
            )
            self.write_coverage_task(root, "T002", "- SC1\n- SC2", deps="[T001]")

            with self.assertRaisesRegex(
                check_handoffs.HandoffError, "T002 depends on withdrawn T001"
            ):
                check_handoffs.validate_plan(root)

            task = root / ".project/tasks/T002-demo.md"
            task.write_bytes(
                task.read_text(encoding="utf-8")
                .replace("status: pending", "status: done")
                .encode("utf-8")
            )
            self.assertEqual(check_handoffs.validate_plan(root)["tasks"], 2)

    def test_withdrawn_citation_must_live_in_the_log(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_plan_handoff(root)
            self.write_state(root, "build", "active")
            self.withdraw_t001(root, keep_owns=False, section="## Context")
            self.write_plan_coverage(
                root, rows="| SC1 | T002 | AC1 |\n| SC2 | T002 | AC1 |\n"
            )
            self.write_coverage_task(root, "T002", "- SC1\n- SC2")

            with self.assertRaisesRegex(
                check_handoffs.HandoffError, "withdrawn without an owner citation"
            ):
                check_handoffs.validate_plan(root)

    def test_plan_rejects_a_noncanonical_task_filename(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_plan_handoff(root)
            (root / ".project/tasks/notes.md").write_bytes(
                "post-review notes\n".encode("utf-8")
            )

            with self.assertRaisesRegex(
                check_handoffs.HandoffError, "non-canonical task artifact"
            ):
                check_handoffs.validate_plan(root)

    def test_plan_skips_an_ignored_ds_store_in_tasks(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            subprocess.run(("git", "init", "-q", str(root)), check=True)
            (root / ".git" / "info" / "exclude").write_bytes(".DS_Store\n".encode("utf-8"))
            self.write_plan_handoff(root)
            (root / ".project/tasks/.DS_Store").write_bytes("finder\n".encode("utf-8"))

            self.assertEqual(check_handoffs.validate_plan(root)["tasks"], 2)

    def test_plan_rejects_a_task_filename_id_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_plan_handoff(root)
            (root / ".project/tasks/T001-demo.md").rename(
                root / ".project/tasks/T009-demo.md"
            )

            with self.assertRaisesRegex(
                check_handoffs.HandoffError, "does not match task id T001"
            ):
                check_handoffs.validate_plan(root)

    def test_plan_rejects_an_unsafe_declared_file_path(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_plan_handoff(root)
            self.write_coverage_task(
                root,
                "T001",
                "- SC1",
                files="../src/app.py",
            )

            with self.assertRaisesRegex(
                check_handoffs.HandoffError,
                "task files has an unsafe or non-canonical path",
            ):
                check_handoffs.validate_plan(root)

    def test_plan_uses_the_strict_pipeline_state_contract(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_plan_handoff(root)
            state = root / ".project/STATE.md"
            state.write_bytes(
                state.read_text(encoding="utf-8").replace("project: demo\n", "").encode("utf-8"),
            )

            with self.assertRaisesRegex(
                check_handoffs.HandoffError, "STATE.md is missing fields: project"
            ):
                check_handoffs.validate_plan(root)

    def test_plan_coverage_rejects_a_task_owns_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_plan_handoff(root)
            self.write_coverage_task(
                root,
                "T001",
                "- None",
                acceptance="1. The demo command prints hello.",
            )

            with self.assertRaises(check_handoffs.HandoffError) as failure:
                check_handoffs.validate_plan(root)
            self.assertIn("T001 Intent coverage does not match PLAN.md", str(failure.exception))

    def test_plan_coverage_rejects_a_missing_acceptance_item(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_plan_handoff(root)
            self.write_plan_coverage(
                root, rows="| SC1 | T001 | AC2 |\n| SC2 | T002 | AC1 |\n"
            )

            with self.assertRaises(check_handoffs.HandoffError) as failure:
                check_handoffs.validate_plan(root)
            self.assertIn("T001 has no AC2", str(failure.exception))

    def test_plan_coverage_passes_under_next_project_dir(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_plan_handoff(root, ".project/next")

            exit_code = check_handoffs.main(
                ["plan", "--repo", str(root), "--project-dir", ".project/next"]
            )

            self.assertEqual(exit_code, 0)

    def test_plan_coverage_ignores_default_project_dir_in_lookahead(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_plan_handoff(root)

            with self.assertRaises(check_handoffs.HandoffError):
                check_handoffs.validate_plan(root, ".project/next")

    def test_plan_rejects_a_task_verify_that_copies_project_verify(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_plan_handoff(root)
            self.write_coverage_task(
                root,
                "T001",
                "- SC1",
                acceptance="1. The demo command prints hello.",
                verify="python3 -m unittest discover",
            )

            with self.assertRaises(check_handoffs.HandoffError) as failure:
                check_handoffs.validate_plan(root)
            self.assertIn("T001 Verify must not copy Project verify", str(failure.exception))

    def test_plan_requires_a_surface_contract_for_each_declared_surface(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_plan_handoff(root)
            self.write_intent_criteria(root, surfaces="Demo web app")

            with self.assertRaises(check_handoffs.HandoffError) as failure:
                check_handoffs.validate_plan(root)
            self.assertIn("missing ## Surface contract", str(failure.exception))

    def test_plan_accepts_a_complete_surface_contract(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_plan_handoff(root)
            self.write_intent_criteria(root, surfaces="Demo web app")
            self.write_plan_coverage(root, surface_contract=SURFACE_CONTRACT)

            result = check_handoffs.validate_plan(root)
            self.assertEqual(result["surfaces"], {"Demo web app": "T001"})

    def test_plan_allows_embedded_angle_brackets_in_surface_fields(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_plan_handoff(root)
            self.write_intent_criteria(root, surfaces="Demo web app")
            contract = (
                SURFACE_CONTRACT.replace("Entry: `/demo`", "Entry: GET /users/<id>")
                .replace(
                    "States: empty shows the starter card, loading a spinner, "
                    "error a retry, success the report.",
                    "States: inline <empty> state, loading, error, and success.",
                )
                .replace(
                    "Open `/demo` and see the starter card.",
                    "Run tool < request.json and inspect the response.",
                )
            )
            self.write_plan_coverage(root, surface_contract=contract)

            result = check_handoffs.validate_plan(root)
            self.assertEqual(result["surfaces"], {"Demo web app": "T001"})

            self.write_plan_coverage(
                root,
                surface_contract=contract.replace(
                    "Entry: GET /users/<id>",
                    "Entry: <the route, screen, or command a person opens>",
                ),
            )
            with self.assertRaises(check_handoffs.HandoffError) as failure:
                check_handoffs.validate_plan(root)
            self.assertIn(
                "Demo web app surface Entry is still a placeholder",
                str(failure.exception),
            )

    def test_plan_distinguishes_bracketed_states_from_a_placeholder(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_plan_handoff(root)
            self.write_intent_criteria(root, surfaces="Demo web app")
            states = "<empty> shows help; <success> shows the report"
            contract = SURFACE_CONTRACT.replace(
                "empty shows the starter card, loading a spinner, "
                "error a retry, success the report.",
                states,
            )
            self.write_plan_coverage(root, surface_contract=contract)

            result = check_handoffs.validate_plan(root)
            self.assertEqual(result["surfaces"], {"Demo web app": "T001"})

            self.write_plan_coverage(
                root,
                surface_contract=contract.replace(
                    states,
                    "<what empty, loading, error, and success each show>",
                ),
            )
            with self.assertRaises(check_handoffs.HandoffError) as failure:
                check_handoffs.validate_plan(root)
            self.assertIn(
                "Demo web app surface States is still a placeholder",
                str(failure.exception),
            )

    def test_plan_rejects_surface_blocks_when_intent_declares_none(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_plan_handoff(root)
            self.write_plan_coverage(root, surface_contract=SURFACE_CONTRACT)

            with self.assertRaises(check_handoffs.HandoffError) as failure:
                check_handoffs.validate_plan(root)
            message = str(failure.exception)
            self.assertIn("Demo web app", message)
            self.assertIn("INTENT.md declares no surfaces", message)

    def test_plan_rejects_a_criterion_shared_by_multiple_surfaces(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_plan_handoff(root)
            self.write_intent_criteria(root, surfaces="Demo web app, Demo CLI")
            self.write_plan_coverage(
                root,
                surface_contract=SURFACE_CONTRACT
                + SURFACE_CONTRACT.replace("## Surface contract\n\n", "").replace(
                    "Demo web app", "Demo CLI"
                ),
            )

            with self.assertRaises(check_handoffs.HandoffError) as failure:
                check_handoffs.validate_plan(root)
            message = str(failure.exception)
            self.assertIn("SC1", message)
            self.assertIn("Demo web app", message)
            self.assertIn("Demo CLI", message)

    def test_plan_rejects_a_duplicate_surface_heading(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_plan_handoff(root)
            self.write_intent_criteria(root, surfaces="Demo web app")
            self.write_plan_coverage(
                root,
                surface_contract=SURFACE_CONTRACT
                + SURFACE_CONTRACT.replace("## Surface contract\n\n", ""),
            )

            with self.assertRaises(check_handoffs.HandoffError) as failure:
                check_handoffs.validate_plan(root)
            self.assertIn(
                "Surface contract repeats the Demo web app surface",
                str(failure.exception),
            )

    def test_plan_rejects_a_duplicate_surface_contract_section(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_plan_handoff(root)
            self.write_intent_criteria(root, surfaces="Demo web app")
            self.write_plan_coverage(
                root,
                surface_contract=SURFACE_CONTRACT + SURFACE_CONTRACT,
            )

            with self.assertRaises(check_handoffs.HandoffError) as failure:
                check_handoffs.validate_plan(root)
            self.assertIn(
                "PLAN.md repeats ## Surface contract",
                str(failure.exception),
            )

    def test_plan_rejects_a_surface_block_without_a_walkthrough(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_plan_handoff(root)
            self.write_intent_criteria(root, surfaces="Demo web app")
            self.write_plan_coverage(
                root,
                surface_contract=SURFACE_CONTRACT.replace(
                    "1. Open `/demo` and see the starter card.\n", ""
                ),
            )

            with self.assertRaises(check_handoffs.HandoffError) as failure:
                check_handoffs.validate_plan(root)
            self.assertIn("Walkthrough has no steps", str(failure.exception))

    def test_plan_rejects_a_placeholder_walkthrough_step(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_plan_handoff(root)
            self.write_intent_criteria(root, surfaces="Demo web app")
            self.write_plan_coverage(
                root,
                surface_contract=SURFACE_CONTRACT.replace(
                    "Open `/demo` and see the starter card.",
                    "<step a reviewer performs>",
                ),
            )

            with self.assertRaises(check_handoffs.HandoffError) as failure:
                check_handoffs.validate_plan(root)
            self.assertIn(
                "Demo web app surface Walkthrough step 1 is still a placeholder",
                str(failure.exception),
            )

    def test_plan_rejects_surface_criteria_the_owning_task_does_not_own(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_plan_handoff(root)
            self.write_intent_criteria(root, surfaces="Demo web app")
            self.write_plan_coverage(
                root,
                rows="| SC1 | T002 | AC1 |\n| SC2 | T002 | AC2 |\n",
                surface_contract=SURFACE_CONTRACT,
            )
            self.write_coverage_task(root, "T001", "- None")
            self.write_coverage_task(
                root,
                "T002",
                "- SC1\n- SC2",
                acceptance=(
                    "1. The demo command prints hello.\n"
                    "2. The demo test suite is green."
                ),
            )

            with self.assertRaises(check_handoffs.HandoffError) as failure:
                check_handoffs.validate_plan(root)
            self.assertIn(
                "surface criteria are not owned by T001: SC1", str(failure.exception)
            )

    def test_plan_rejects_repeated_criteria_within_a_surface(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_plan_handoff(root)
            self.write_intent_criteria(root, surfaces="Demo web app")
            self.write_plan_coverage(
                root,
                rows="| SC1 | T001 | AC1 |\n| SC2 | T001 | AC2 |\n",
                surface_contract=SURFACE_CONTRACT.replace(
                    "Criteria: SC1",
                    "Criteria: SC1\nCriteria: SC2",
                ),
            )
            self.write_coverage_task(
                root,
                "T001",
                "- SC1\n- SC2",
                acceptance=(
                    "1. The demo command prints hello.\n"
                    "2. The demo test suite is green."
                ),
            )
            self.write_coverage_task(root, "T002", "- None")

            with self.assertRaises(check_handoffs.HandoffError) as failure:
                check_handoffs.validate_plan(root)
            self.assertIn(
                "Demo web app surface repeats Criteria",
                str(failure.exception),
            )

    def test_plan_rejects_repeated_entry_and_states_fields(self) -> None:
        fields = (
            ("Entry", "Entry: `/demo#tab`", "Entry: `/admin`"),
            (
                "States",
                "States: empty, loading, error, and success are visible.",
                "States: success only.",
            ),
        )
        for field, first, duplicate in fields:
            with self.subTest(field=field):
                with tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    self.write_plan_handoff(root)
                    self.write_intent_criteria(root, surfaces="Demo web app")
                    original = next(
                        line
                        for line in SURFACE_CONTRACT.splitlines()
                        if line.startswith(f"{field}:")
                    )
                    self.write_plan_coverage(
                        root,
                        surface_contract=SURFACE_CONTRACT.replace(
                            original,
                            f"{first}\n{duplicate}",
                        ),
                    )

                    with self.assertRaises(check_handoffs.HandoffError) as failure:
                        check_handoffs.validate_plan(root)
                    self.assertIn(
                        f"Demo web app surface repeats {field}",
                        str(failure.exception),
                    )

    def test_surfaces_splits_only_on_top_level_commas(self) -> None:
        text = (
            "Surfaces: HTTP API (/api/v1 — revizie complete, ticket revizii list), "
            "Filament back office (ticket view)\n"
        )
        surfaces = check_handoffs._surfaces(text, "INTENT.md")
        self.assertEqual(
            surfaces,
            [
                "HTTP API (/api/v1 — revizie complete, ticket revizii list)",
                "Filament back office (ticket view)",
            ],
        )

    def test_plan_rejects_an_empty_surface_list(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_plan_handoff(root)
            self.write_intent_criteria(root, surfaces=",")

            with self.assertRaises(check_handoffs.HandoffError) as failure:
                check_handoffs.validate_plan(root)
            self.assertIn("names no surface", str(failure.exception))

    def test_plan_rejects_walkthrough_steps_outside_the_walkthrough(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_plan_handoff(root)
            self.write_intent_criteria(root, surfaces="Demo web app")
            self.write_plan_coverage(
                root,
                surface_contract=SURFACE_CONTRACT.replace(
                    "Walkthrough:\n1. Open `/demo` and see the starter card.",
                    "1. Open `/demo` and see the starter card.\nWalkthrough:",
                ),
            )

            with self.assertRaises(check_handoffs.HandoffError) as failure:
                check_handoffs.validate_plan(root)
            self.assertIn("Walkthrough has no steps", str(failure.exception))

    def test_plan_rejects_surfaces_that_differ_from_the_roadmap_entry(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_plan_handoff(root)
            self.write_intent_criteria(root, surfaces="none")
            self.write(root, ".project/ROADMAP.md", ROADMAP)

            with self.assertRaises(check_handoffs.HandoffError) as failure:
                check_handoffs.validate_plan(root)
            self.assertIn("do not match ROADMAP.md demo", str(failure.exception))

    def test_plan_requires_one_matching_roadmap_milestone_slug(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_plan_handoff(root)
            self.write_intent_criteria(root, surfaces="Demo web app")
            self.write_plan_coverage(root, surface_contract=SURFACE_CONTRACT)
            self.write(
                root,
                ".project/ROADMAP.md",
                ROADMAP.replace("### M001 — demo", "### M001 — demo-ui"),
            )

            with self.assertRaises(check_handoffs.HandoffError) as failure:
                check_handoffs.validate_plan(root)
            self.assertIn(
                "ROADMAP.md is missing milestone slug demo",
                str(failure.exception),
            )

            duplicate = ROADMAP.replace(
                "# Roadmap — demo\n\n## Milestones\n\n### M001 — demo",
                "### M002 — demo",
            )
            self.write(root, ".project/ROADMAP.md", ROADMAP + "\n" + duplicate)
            with self.assertRaises(check_handoffs.HandoffError) as failure:
                check_handoffs.validate_plan(root)
            self.assertIn(
                "ROADMAP.md repeats milestone slug demo",
                str(failure.exception),
            )

    def test_roadmap_gate_requires_surfaces_on_an_unshipped_milestone(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_state(root, "roadmap", "active")
            self.write(
                root,
                ".project/ROADMAP.md",
                ROADMAP.replace("Surfaces: Demo web app\n", "").replace(
                    "Status: active", "Status: pending"
                ),
            )

            with self.assertRaises(check_handoffs.HandoffError) as failure:
                check_handoffs.validate_roadmap(root)
            self.assertIn("M001 is missing Surfaces", str(failure.exception))

    def test_roadmap_gate_runs_only_where_a_roadmap_or_boundary_reslice_is_legal(self) -> None:
        for phase, status, legal in (
            ("roadmap", "active", True),
            ("inspect", "active", True),
            ("define", "active", True),
            ("inspect", "done", False),
            ("define", "done", False),
            ("plan", "active", False),
            ("build", "active", False),
        ):
            with self.subTest(phase=phase, status=status), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                self.write_state(root, phase, status)
                self.write(root, ".project/ROADMAP.md", ROADMAP)
                if legal:
                    self.assertEqual(check_handoffs.validate_roadmap(root)["milestones"], ["M001"])
                    continue
                with self.assertRaises(check_handoffs.HandoffError) as failure:
                    check_handoffs.validate_roadmap(root)
                self.assertIn(f"found {phase}/{status}", str(failure.exception))

    def test_roadmap_gate_rejects_define_reentered_after_intent_approval(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            git(root, "init", "-b", "gsd-path/M001")
            git(root, "config", "user.email", "test@example.test")
            git(root, "config", "user.name", "Test")
            self.write_state(root, "plan", "active")
            self.write(root, ".project/ROADMAP.md", ROADMAP)
            self.write(root, ".project/intent/INTENT.md", "# Approved\n")
            self.write(root, ".project/plan/PLAN.md", "# Draft\n")
            git(root, "add", ".project")
            git(root, "commit", "-q", "-m", "approved intent")
            pipeline_state.transition_state(
                root,
                {"phase": "plan", "status": "active", "branch": "gsd-path/M001", "archive": None},
                {"phase": "define", "status": "active"},
                "plan intent corrections requested",
            )

            with self.assertRaises(check_handoffs.HandoffError) as failure:
                check_handoffs.validate_roadmap(root)
            self.assertIn("after intent approval", str(failure.exception))

    def test_define_reslice_that_removes_a_surface_reaches_the_plan_gate(self) -> None:
        # Issue #362: the owner rules one surface out of the active milestone.
        wide = ROADMAP.replace(
            "Surfaces: Demo web app", "Surfaces: Demo web app, X page",
        ).replace("- First capability\n", "- First capability\n- X page publishing\n")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            git(root, "init", "-b", "gsd-path/M001")
            git(root, "config", "user.email", "test@example.test")
            git(root, "config", "user.name", "Test")
            self.write_state(root, "define", "active")
            self.write(root, ".project/ROADMAP.md", wide)
            git(root, "add", ".project")
            git(root, "commit", "-q", "-m", "milestone started")
            self.write(root, ".project/ROADMAP.before-reslice.md", wide)
            self.write(root, ".project/ROADMAP.md", ROADMAP)
            self.assertEqual(check_handoffs.validate_roadmap(root)["milestones"], ["M001"])
            with contextlib.redirect_stdout(io.StringIO()):
                approved = pipeline_state.main([
                    "approve", "--repo", str(root), "--kind", "roadmap-reslice",
                    "--milestone", "demo", "--expected-head", git_output(root, "rev-parse", "HEAD"),
                ])
            self.assertEqual(approved, 0)
            self.assertEqual(git_output(root, "show", "HEAD:.project/ROADMAP.md"), ROADMAP.strip())

            self.write_plan_handoff(root)
            self.write_intent_criteria(root, surfaces="Demo web app")
            self.write_plan_coverage(root, surface_contract=SURFACE_CONTRACT)
            self.assertEqual(check_handoffs.validate_plan(root)["tasks"], 2)
            # The same plan fails against the entry before the re-slice.
            self.write(root, ".project/ROADMAP.md", wide)
            with self.assertRaises(check_handoffs.HandoffError) as failure:
                check_handoffs.validate_plan(root)
            self.assertIn("INTENT.md Surfaces do not match ROADMAP.md demo", str(failure.exception))

    def test_roadmap_rejects_repeated_surfaces_within_one_milestone(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_state(root, "roadmap", "active")
            second_milestone = ROADMAP.replace(
                "# Roadmap — demo\n\n## Milestones\n\n### M001 — demo",
                "### M002 — second",
            ).replace("Surfaces: Demo web app", "Surfaces: Demo CLI")
            roadmap = ROADMAP + "\n" + second_milestone
            self.write(root, ".project/ROADMAP.md", roadmap)

            result = check_handoffs.validate_roadmap(root)
            self.assertEqual(result["milestones"], ["M001", "M002"])

            self.write(
                root,
                ".project/ROADMAP.md",
                roadmap.replace(
                    "Surfaces: Demo web app\n",
                    "Surfaces: Demo web app\nSurfaces: Demo CLI\n",
                    1,
                ),
            )
            with self.assertRaises(check_handoffs.HandoffError) as failure:
                check_handoffs.validate_roadmap(root)
            self.assertIn("M001 repeats Surfaces", str(failure.exception))

    def test_roadmap_rejects_duplicate_and_mixed_none_surfaces(self) -> None:
        cases = (
            ("Demo web app, demo WEB APP", "demo WEB APP"),
            ("none, Demo web app", "none"),
        )
        for surfaces, offending in cases:
            with self.subTest(surfaces=surfaces):
                with tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    self.write_state(root, "roadmap", "active")
                    self.write(
                        root,
                        ".project/ROADMAP.md",
                        ROADMAP.replace("Demo web app", surfaces),
                    )

                    with self.assertRaises(check_handoffs.HandoffError) as failure:
                        check_handoffs.validate_roadmap(root)
                    self.assertIn(offending, str(failure.exception))

    def test_plan_allows_project_verify_when_an_owned_sc_names_it(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_state(root, "plan", "active")
            self.write(
                root,
                ".project/intent/INTENT.md",
                """# Intent — demo

Surfaces: none

## Success criteria

1. python3 -m unittest discover is green at cutover.
2. The demo test suite is green.
""",
            )
            self.write_plan_coverage(root)
            self.write_coverage_task(
                root,
                "T001",
                "- SC1",
                acceptance="1. python3 -m unittest discover is green at cutover.",
                verify="python3 -m unittest discover",
            )
            self.write_coverage_task(
                root,
                "T002",
                "- SC2",
                acceptance="1. The demo test suite is green.",
            )

            result = check_handoffs.validate_plan(root)

            self.assertEqual(result["tasks"], 2)

    def test_plan_rejects_a_task_verify_that_names_no_files_path(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_plan_handoff(root)
            self.write_coverage_task(
                root,
                "T001",
                "- SC1",
                acceptance="1. The demo command prints hello.",
                verify="pnpm test",
            )

            with self.assertRaises(check_handoffs.HandoffError) as failure:
                check_handoffs.validate_plan(root)
            self.assertIn("T001 Verify must name a path from files", str(failure.exception))

    def test_plan_allows_a_task_verify_with_a_pytest_node_id(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_plan_handoff(root)
            self.write_coverage_task(
                root,
                "T001",
                "- SC1",
                acceptance="1. The demo command prints hello.",
                verify="pytest src/app.py::test_hello",
            )

            result = check_handoffs.validate_plan(root)

            self.assertEqual(result["tasks"], 2)

    def test_plan_rejects_unknown_dependencies(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_plan_handoff(root)
            self.write_plan_coverage(
                root,
                task_rows=(
                    "| T001 | Demo task T001 | T999 | src/app.py |\n"
                    "| T002 | Demo task T002 | — | tests/test_app.py |\n"
                ),
            )
            self.write_coverage_task(root, "T001", "- SC1", deps="[T999]")

            with self.assertRaises(check_handoffs.HandoffError) as failure:
                check_handoffs.validate_plan(root)
            self.assertIn("unknown dependency T999", str(failure.exception))

    def test_plan_rejects_same_wave_file_overlap(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_plan_handoff(root)
            self.write_plan_coverage(
                root,
                task_rows=(
                    "| T001 | Demo task T001 | — | src/app.py |\n"
                    "| T002 | Demo task T002 | — | src/app.py |\n"
                ),
            )
            self.write_coverage_task(
                root,
                "T002",
                "- SC2",
                acceptance="1. The demo test suite is green.",
                files="src/app.py",
            )

            with self.assertRaises(check_handoffs.HandoffError) as failure:
                check_handoffs.validate_plan(root)
            self.assertEqual(
                str(failure.exception),
                "same-wave file overlap between T001 and T002: src/app.py",
            )

    def write_plan_pair(
        self, root: Path, left: str, right: str, *, deps: str = "[]", repo: str = ""
    ) -> None:
        """Write a Wave 1 plan: T001 declares `left`, T002 declares `right`."""
        self.write_plan_handoff(root)
        self.write_plan_coverage(
            root,
            task_rows=(
                f"| T001 | Demo task T001 | — | {left} |\n"
                f"| T002 | Demo task T002 | {deps.strip('[]') or '—'} | {right} |\n"
            ),
        )
        self.write_coverage_task(root, "T001", "- SC1", files=left)
        self.write_coverage_task(
            root,
            "T002",
            "- SC2",
            acceptance="1. The demo test suite is green.",
            deps=deps,
            files=right,
        )
        if repo:
            path = root / ".project/tasks/T002-demo.md"
            path.write_bytes(
                path.read_text(encoding="utf-8")
                .replace("files:", f"repo: {repo}\nfiles:", 1)
                .encode("utf-8")
            )

    def test_plan_rejects_a_declared_directory_and_a_path_below_it(self) -> None:
        for child in ("fixtures/set/a.json", "fixtures/set/deep/b.json"):
            with self.subTest(child=child), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                self.write_plan_pair(root, child, "fixtures/set")

                with self.assertRaises(check_handoffs.HandoffError) as failure:
                    check_handoffs.validate_plan(root)
                self.assertEqual(
                    str(failure.exception),
                    f"same-wave file overlap between T001 and T002: {child}",
                )

    def test_plan_allows_a_sibling_of_a_declared_directory(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_plan_pair(root, "fixtures/set", "fixtures/setx.json")

            self.assertEqual(check_handoffs.validate_plan(root)["tasks"], 2)

    def test_plan_allows_a_directory_and_a_path_below_it_in_different_repos(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_plan_pair(root, "fixtures/set", "fixtures/set/a.json", repo="web")

            self.assertEqual(check_handoffs.validate_plan(root)["tasks"], 2)

    def test_plan_allows_a_dependent_path_below_a_declared_directory(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_plan_pair(root, "fixtures/set", "fixtures/set/a.json", deps="[T001]")

            self.assertEqual(check_handoffs.validate_plan(root)["tasks"], 2)

    def test_plan_allows_same_wave_overlap_between_landed_tasks(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_plan_handoff(root)
            self.write_plan_coverage(
                root,
                task_rows=(
                    "| T001 | Demo task T001 | — | src/app.py |\n"
                    "| T002 | Demo task T002 | — | src/app.py |\n"
                ),
            )
            self.write_coverage_task(root, "T001", "- SC1", files="src/app.py")
            self.write_coverage_task(
                root,
                "T002",
                "- SC2",
                acceptance="1. The demo test suite is green.",
                files="src/app.py",
            )
            for task_id in ("T001", "T002"):
                path = next(root.glob(f".project/tasks/{task_id}-*.md"))
                path.write_bytes(
                    path.read_text(encoding="utf-8")
                    .replace("status: pending", "status: done")
                    .replace("agent: null", "agent: coder")
                    .encode("utf-8")
                )
            check_handoffs.validate_plan(root)

    def test_plan_allows_same_wave_overlap_between_dependency_ordered_tasks(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_plan_handoff(root)
            self.write_plan_coverage(
                root,
                task_rows=(
                    "| T001 | Demo task T001 | — | src/app.py |\n"
                    "| T002 | Demo task T002 | T001 | src/app.py |\n"
                ),
            )
            self.write_coverage_task(root, "T001", "- SC1", files="src/app.py")
            self.write_coverage_task(
                root,
                "T002",
                "- SC2",
                acceptance="1. The demo test suite is green.",
                deps="[T001]",
                files="src/app.py",
            )

            result = check_handoffs.validate_plan(root)

            self.assertEqual(result["tasks"], 2)

    def test_plan_allows_same_wave_overlap_across_a_dependency_chain(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_plan_handoff(root)
            self.write_plan_coverage(
                root,
                task_rows=(
                    "| T001 | Demo task T001 | — | src/app.py |\n"
                    "| T002 | Demo task T002 | T001 | tests/test_app.py |\n"
                    "| T003 | Demo task T003 | T002 | src/app.py |\n"
                ),
            )
            self.write_coverage_task(root, "T001", "- SC1", files="src/app.py")
            self.write_coverage_task(
                root,
                "T002",
                "- SC2",
                acceptance="1. The demo test suite is green.",
                deps="[T001]",
            )
            self.write_coverage_task(
                root,
                "T003",
                "- None",
                deps="[T002]",
                files="src/app.py",
            )

            result = check_handoffs.validate_plan(root)

            self.assertEqual(result["tasks"], 3)

    def test_plan_rejects_same_wave_overlap_without_a_dependency_path(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_plan_handoff(root)
            self.write_plan_coverage(
                root,
                task_rows=(
                    "| T001 | Demo task T001 | — | src/app.py |\n"
                    "| T002 | Demo task T002 | T001 | tests/test_app.py |\n"
                    "| T003 | Demo task T003 | — | src/app.py |\n"
                ),
            )
            self.write_coverage_task(root, "T001", "- SC1", files="src/app.py")
            self.write_coverage_task(
                root,
                "T002",
                "- SC2",
                acceptance="1. The demo test suite is green.",
                deps="[T001]",
            )
            self.write_coverage_task(root, "T003", "- None", files="src/app.py")

            with self.assertRaises(check_handoffs.HandoffError) as failure:
                check_handoffs.validate_plan(root)
            self.assertIn("same-wave file overlap between T001 and T003", str(failure.exception))

    def test_plan_rejects_a_later_wave_dependency(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_plan_handoff(root)
            self.write_plan_coverage(
                root,
                task_rows=(
                    "| T002 | Demo task T002 | T001 | tests/test_app.py |\n"
                    "\n## Wave 2 — coverage\n\n"
                    "Goal: Cover the demo behavior.\n"
                    "Review depth: full\n\n"
                    "| Task | Title | Deps | Files |\n"
                    "|------|-------|------|-------|\n"
                    "| T001 | Demo task T001 | — | src/app.py |"
                ),
            )
            self.write_coverage_task(root, "T001", "- SC1", wave=2)
            self.write_coverage_task(
                root,
                "T002",
                "- SC2",
                acceptance="1. The demo test suite is green.",
                deps="[T001]",
            )

            with self.assertRaises(check_handoffs.HandoffError) as failure:
                check_handoffs.validate_plan(root)
            self.assertIn("depends on later-wave T001", str(failure.exception))

    def test_plan_accepts_supersedes_only_for_an_earlier_wave_task_that_shares_a_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_plan_handoff(root)
            wave = ("\n## Wave {0} — replace\n\nGoal: Replace the demo behavior.\nReview depth: full\n\n"
                    "| Task | Title | Deps | Files |\n|------|-------|------|-------|\n")
            self.write_plan_coverage(
                root,
                task_rows=(
                    "| T001 | Demo task T001 | — | src/app.py |\n"
                    "| T002 | Demo task T002 | — | tests/test_app.py |\n"
                    "| T003 | Demo task T003 | — | src/app.py |\n"
                    + wave.format(2)
                    + "| T004 | Demo task T004 | — | src/app.py |\n"
                    "| T005 | Demo task T005 | — | src/other.py |\n"
                    + wave.format(3)
                    + "| T006 | Demo task T006 | — | src/app.py |"
                ),
            )
            self.write_coverage_task(root, "T003", "- None", files="src/app.py")
            self.write_coverage_task(root, "T005", "- None", wave=2, files="src/other.py")
            self.write_coverage_task(root, "T006", "- None", wave=3, files="src/app.py")

            def add_field(task_id: str, line: str) -> None:
                path = root / f".project/tasks/{task_id}-demo.md"
                path.write_bytes(path.read_text(encoding="utf-8").replace(
                    "files:\n", f"{line}\nfiles:\n").encode("utf-8"))

            add_field("T003", "repo: api")  # the same path in another repository

            def supersede(value: str) -> None:
                self.write_coverage_task(root, "T004", "- None", wave=2, files="src/app.py")
                add_field("T004", f"supersedes: {value}")

            for value, problem in (
                ("[T999]", "T004 supersedes unknown task T999"),
                ("[T005]", "T004 supersedes T005, which is not in an earlier wave"),
                ("[T006]", "T004 supersedes T006, which is not in an earlier wave"),
                ("[T004]", "T004 supersedes T004, which is not in an earlier wave"),
                ("[T003]", "T004 supersedes T003, which is in another repo"),
                ("[T002]", "T004 supersedes T002, which shares no declared file with it"),
                ("[T001, T002]", "T004 supersedes T002, which shares no declared file with it"),
                ("T001", "T004 supersedes must be a list of different task ids, for example [T001]"),
                ("none", "T004 supersedes must be a list of different task ids, for example [T001]"),
                ("-", "T004 supersedes must be a list of different task ids, for example [T001]"),
                ("—", "T004 supersedes must be a list of different task ids, for example [T001]"),
                ("[none]", "T004 supersedes must be a list of different task ids, for example [T001]"),
                ("[T1]", "T004 supersedes must be a list of different task ids, for example [T001]"),
                ("[T001, T001]", "T004 supersedes must be a list of different task ids, for example [T001]"),
            ):
                supersede(value)
                with self.assertRaises(check_handoffs.HandoffError, msg=value) as failure:
                    check_handoffs.validate_plan(root)
                self.assertEqual(str(failure.exception), problem)

            supersede("[T001]")
            self.assertEqual(check_handoffs.validate_plan(root)["tasks"], 6)
            supersede("\n  - T001")  # the block list form that `deps` and `files` accept
            self.assertEqual(check_handoffs.validate_plan(root)["tasks"], 6)

    def test_plan_accepts_supersedes_for_a_file_below_a_declared_directory(self) -> None:
        # The regression rule reads a declared directory as its files; the plan gate must read it the same way.
        for earlier, later in (("src", "src/app.py"), ("src/app.py", "src")):
            with self.subTest(earlier=earlier, later=later), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                self.write_plan_handoff(root)
                self.write_plan_coverage(
                    root,
                    task_rows=(
                        f"| T001 | Demo task T001 | — | {earlier} |\n"
                        "| T002 | Demo task T002 | — | tests/test_app.py |\n"
                        "\n## Wave 2 — replace\n\nGoal: Replace the demo behavior.\nReview depth: full\n\n"
                        "| Task | Title | Deps | Files |\n|------|-------|------|-------|\n"
                        f"| T003 | Demo task T003 | — | {later} |"
                    ),
                )
                self.write_coverage_task(root, "T001", "- SC1", files=earlier)
                self.write_coverage_task(root, "T003", "- None", wave=2, files=later)
                path = root / ".project/tasks/T003-demo.md"
                path.write_bytes(path.read_text(encoding="utf-8").replace(
                    "files:\n", "supersedes: [T001]\nfiles:\n").encode("utf-8"))
                self.assertEqual(check_handoffs.validate_plan(root)["tasks"], 3)

    def test_plan_rejects_dependency_cycles(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_plan_handoff(root)
            self.write_plan_coverage(
                root,
                task_rows=(
                    "| T001 | Demo task T001 | T002 | src/app.py |\n"
                    "| T002 | Demo task T002 | T001 | tests/test_app.py |\n"
                ),
            )
            self.write_coverage_task(root, "T001", "- SC1", deps="[T002]")
            self.write_coverage_task(
                root,
                "T002",
                "- SC2",
                acceptance="1. The demo test suite is green.",
                deps="[T001]",
            )

            with self.assertRaises(check_handoffs.HandoffError) as failure:
                check_handoffs.validate_plan(root)
            self.assertIn("dependency cycle", str(failure.exception))

    def test_decide_gate_requires_complete_decision_blocks(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_state(root, "decide", "active")
            self.write(root, ".project/CHARTER.md", "# Charter — demo\n")
            self.write(
                root,
                ".project/SYNTHESIS.md",
                """# Synthesis

## Settled
- Runtime — Python (`INTENT.md`)

## Decisions
### Storage
- **Decision**: Files
- **Runner-up**: SQLite; unnecessary here
- **Evidence**: evidence-stack.md § Storage
- **Confidence**: high

## For the planner
- **Wave-1 blockers**: File locking
- **Walking skeleton**: One append flow
- **Pitfalls → tasks**: interrupted write → recovery task

## User rulings
- None

## Still unknown
- None
""",
            )

            result = check_handoffs.validate_decide(root)
            self.assertEqual(result["decisions"], ["Storage"])

            synthesis = root / ".project/SYNTHESIS.md"
            synthesis.write_bytes(
                synthesis.read_text(encoding="utf-8").replace(
                    "- **Evidence**: evidence-stack.md § Storage\n", ""
                ).encode("utf-8"),
            )
            with self.assertRaises(check_handoffs.HandoffError):
                check_handoffs.validate_decide(root)

    def test_roadmap_gate_rejects_forward_dependencies(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_state(root, "roadmap", "active")
            self.write(
                root,
                ".project/ROADMAP.md",
                """# Roadmap — demo

## Milestones

### M001 — first
Goal: First release
Depends on: [M002]
Status: pending
Archive: null
Integrated: null
Scope: in
- First capability
Scope: out
- Later capability
Success criteria
1. First works
Risks
- Delivery risk
Open questions
- None

### M002 — second
Goal: Second release
Depends on: [M001]
Status: pending
Archive: null
Integrated: null
Scope: in
- Second capability
Scope: out
- None
Success criteria
1. Second works
Risks
- Delivery risk
Open questions
- None
""",
            )

            with self.assertRaises(check_handoffs.HandoffError) as failure:
                check_handoffs.validate_roadmap(root)
            self.assertIn("earlier milestones", str(failure.exception))

    def test_roadmap_gate_protects_a_shipped_milestone_slug(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            git(root, "init", "-b", "gsd-path/demo")
            git(root, "config", "user.email", "test@example.test")
            git(root, "config", "user.name", "Test")
            self.write_state(root, "roadmap", "active")
            self.write(
                root,
                ".project/ROADMAP.md",
                """# Roadmap — demo

## Milestones

### M001 — first
Goal: First release
Depends on: []
Status: shipped
Archive: .project/archive/001-first
Integrated: aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
Scope: in
- First capability
Scope: out
- Later capability
Success criteria
1. First works
Risks
- Delivery risk
Open questions
- None
""",
            )
            git(root, "add", ".project")
            git(root, "commit", "-q", "-m", "roadmap")
            roadmap = root / ".project/ROADMAP.md"
            roadmap.write_bytes(
                roadmap.read_text(encoding="utf-8").replace(
                    "### M001 — first", "### M001 — renamed"
                ).encode("utf-8"),
            )

            with self.assertRaises(check_handoffs.HandoffError) as failure:
                check_handoffs.validate_roadmap(root)
            self.assertIn("immutable content", str(failure.exception))

    def write_wave_review(
        self,
        root: Path,
        *,
        sc1: str = "pass",
        sc2: str = "pass",
        verdict: str = "pass",
        extra: str = "",
        project_dir: str = ".project",
    ) -> str:
        self.write_state(root, "build", "active", project_dir)
        relative = f"{project_dir}/review/wave-1.cycle1.md"
        sc1_marker = "✅" if sc1 == "pass" else "❌"
        sc2_marker = "✅" if sc2 == "pass" else "❌"
        self.write(
            root,
            relative,
            f"""# Review — wave 1, cycle 1

Wave verdict: {verdict}
Cycle: 1
Depth: full
Tasks reviewed: 2

## T001 — Demo task T001: pass

- ✅ The demo command prints hello. — ran hello.py

## T002 — Demo task T002: pass

- ✅ The demo test suite is green. — unittest OK

## Intent coverage

### SC1 — The demo command prints hello.: {sc1}
- {sc1_marker} hello.py output
### SC2 — The demo test suite is green.: {sc2}
- {sc2_marker} unittest
{extra}
""",
        )
        return relative

    def test_wave_accepts_empty_lens_without_consuming_next_field(self) -> None:
        for field in ("Lens:", "Lens: \t"):
            with self.subTest(field=field), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                self.write_plan_handoff(root)
                relative = self.write_wave_review(root)
                review = root / relative
                review.write_bytes(review.read_text(encoding="utf-8").replace(
                    "Tasks reviewed:", field + "\nTasks reviewed:",
                ).encode("utf-8"))
                result = check_handoffs.validate_wave(root, review=relative)
                self.assertEqual(result["verdict"], "pass")
                review.write_bytes(review.read_text(encoding="utf-8").replace(field + "\n", "Lens: contract\n").encode("utf-8"))
                with self.assertRaisesRegex(check_handoffs.HandoffError, "must not declare a review lens"):
                    check_handoffs.validate_wave(root, review=relative)

    def test_wave_gate_rejects_a_noncanonical_wave_cycle_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_plan_handoff(root)
            relative = self.write_wave_review(root)
            stray = root / ".project" / "review" / "wave-1.cycle1.panel-claude.md"
            stray.write_text("# family panel\n", encoding="utf-8")

            with self.assertRaisesRegex(
                check_handoffs.HandoffError,
                "canonical wave artifacts must be real wave-N.cycleC.md files",
            ):
                check_handoffs.validate_wave(root, review=relative)

            stray.unlink()
            result = check_handoffs.validate_wave(root, review=relative)
            self.assertEqual(result["verdict"], "pass")

    def test_review_examples_pass_the_handoff_gates(self) -> None:
        examples = Path(__file__).resolve().parents[1] / "skills/gsd-path/templates/examples"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_plan_handoff(root)
            self.write_state(root, "build", "active")
            review = root / ".project/review"
            review.mkdir()
            (review / "wave-1.cycle1.md").write_text(
                (examples / "wave-review.md").read_text(encoding="utf-8"),
                encoding="utf-8",
            )

            wave = check_handoffs.validate_wave(root, review=".project/review/wave-1.cycle1.md")

            self.assertEqual(wave["verdict"], "pass")
            self.assertEqual(wave["owned"], ["SC1", "SC2"])

            (root / "README.md").write_text("demo\n", encoding="utf-8")
            git(root, "init")
            git(root, "config", "user.email", "test@example.test")
            git(root, "config", "user.name", "Test")
            git(root, "add", "README.md")
            git(root, "commit", "-m", "init")
            git(root, "checkout", "-b", "gsd-path/M001")
            head = git_output(root, "rev-parse", "HEAD")
            self.write_state(root, "ship", "active")
            for name in ("final-review.md", "gap-review.md"):
                text = (examples / name).read_text(encoding="utf-8")
                self.assertRegex(text, r"(?m)^Reviewed HEAD: [0-9a-f]{40}$")
                stamped = re.sub(
                    r"(?m)^Reviewed HEAD: [0-9a-f]{40}$",
                    f"Reviewed HEAD: {head}",
                    text,
                    count=1,
                )
                target = "FINAL.md" if name == "final-review.md" else "final-gap-1.md"
                (review / target).write_text(stamped, encoding="utf-8")

            final = check_handoffs.validate_final(root)

            self.assertEqual(final["verdict"], "pass")
            self.assertEqual(final["criteria"], ["SC1", "SC2"])
            self.assertEqual(final["gaps"], [1])

    def test_wave_requires_owned_sc_headings(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_plan_handoff(root)
            relative = self.write_wave_review(root)

            result = check_handoffs.validate_wave(root, review=relative)

            self.assertEqual(result["owned"], ["SC1", "SC2"])
            self.assertEqual(result["verdict"], "pass")

    def test_wave_review_skips_a_withdrawn_tombstone(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_plan_handoff(root)
            self.withdraw_t001(root)
            relative = self.write_wave_review(root)
            review = root / relative
            original = review.read_text(encoding="utf-8")
            # Only the live task is reviewed; the withdrawn owner's criterion
            # is no longer this wave's to judge (#483).
            trimmed = original.replace(
                "Tasks reviewed: 2", "Tasks reviewed: 1"
            ).replace(
                "## T001 — Demo task T001: pass\n\n"
                "- ✅ The demo command prints hello. — ran hello.py\n\n",
                "",
            ).replace(
                "### SC1 — The demo command prints hello.: pass\n"
                "- ✅ hello.py output\n",
                "",
            )
            review.write_bytes(trimmed.encode("utf-8"))

            result = check_handoffs.validate_wave(root, review=relative)

            self.assertEqual(result["verdict"], "pass")
            self.assertEqual(result["owned"], ["SC2"])

            # A review that still lists the tombstone no longer matches the wave.
            review.write_bytes(original.encode("utf-8"))
            with self.assertRaisesRegex(
                check_handoffs.HandoffError, "must review exactly T002 in task id order"
            ):
                check_handoffs.validate_wave(root, review=relative)

            # Exclusion is earned: dropping the citation fails the wave gate too.
            task = root / ".project/tasks/T001-demo.md"
            task.write_bytes(
                task.read_text(encoding="utf-8").replace(
                    '\n- Withdrawn — 2026-10-26: "owner rules this out of scope"', ""
                ).encode("utf-8")
            )
            review.write_bytes(trimmed.encode("utf-8"))
            with self.assertRaisesRegex(
                check_handoffs.HandoffError, "withdrawn without an owner citation"
            ):
                check_handoffs.validate_wave(root, review=relative)

    def test_reviews_bind_the_full_wrapped_intent_criterion(self) -> None:
        for phase in ("wave", "final"):
            with self.subTest(phase=phase), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                self.write_plan_handoff(root)
                if phase == "wave":
                    relative = self.write_wave_review(root)
                    validate = lambda: check_handoffs.validate_wave(root, review=relative)
                else:
                    self.write_state(root, "ship", "active")
                    self.write_final_review(root)
                    relative = ".project/review/FINAL.md"
                    validate = lambda: check_handoffs.validate_final(root)
                intent = root / ".project/intent/INTENT.md"
                intent.write_bytes(intent.read_text(encoding="utf-8").replace(
                    "1. The demo command prints hello.",
                    "1. The demo command prints\n   hello.\n   It preserves signed integers.",
                ).encode("utf-8"))
                review = root / relative
                original = review.read_text(encoding="utf-8")
                review.write_bytes(original.replace(
                    "### SC1 — The demo command prints hello.",
                    "### SC1 — The demo command prints hello. It preserves signed integers.",
                ).encode("utf-8"))
                self.assertEqual(validate()["verdict"], "pass")
                review.write_bytes(original.encode("utf-8"))
                with self.assertRaisesRegex(
                    check_handoffs.HandoffError, "SC1 heading text differs from INTENT.md"
                ):
                    validate()

    def test_reviews_bind_criterion_quoting_marker_comments_as_code(self) -> None:
        # A criterion may quote a Path marker comment as inline code; the
        # comment is text, not markup, so the verbatim quote binds (#548).
        criterion = (
            "`AGENTS.md` points outside `<!-- gsd-path:begin -->` to "
            "`<!-- gsd-path:end -->`."
        )
        for phase in ("wave", "final"):
            with self.subTest(phase=phase), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                self.write_plan_handoff(root)
                if phase == "wave":
                    relative = self.write_wave_review(root)
                    validate = lambda: check_handoffs.validate_wave(root, review=relative)
                else:
                    self.write_state(root, "ship", "active")
                    self.write_final_review(root)
                    relative = ".project/review/FINAL.md"
                    validate = lambda: check_handoffs.validate_final(root)
                intent = root / ".project/intent/INTENT.md"
                intent.write_bytes(intent.read_text(encoding="utf-8").replace(
                    "1. The demo command prints hello.",
                    f"1. {criterion}",
                ).encode("utf-8"))
                review = root / relative
                original = review.read_text(encoding="utf-8")
                review.write_bytes(original.replace(
                    "### SC1 — The demo command prints hello.",
                    f"### SC1 — {criterion}",
                ).encode("utf-8"))
                self.assertEqual(validate()["verdict"], "pass")
                # A heading that drops the marker comments quotes a different
                # criterion and no longer binds.
                stripped = criterion.replace("<!-- gsd-path:begin -->", "").replace(
                    "<!-- gsd-path:end -->", ""
                )
                review.write_bytes(original.replace(
                    "### SC1 — The demo command prints hello.",
                    f"### SC1 — {stripped}",
                ).encode("utf-8"))
                with self.assertRaisesRegex(
                    check_handoffs.HandoffError, "SC1 heading text differs from INTENT.md"
                ):
                    validate()

    def test_comment_stripper_keeps_code_spans_within_one_line(self) -> None:
        from scripts._common import strip_code_spans, strip_html_comments

        # A stray backtick does not pair with one on a later line, so the
        # comment between them still strips and a placeholder stays visible.
        stray = "1. Don't use ` here.\n<!-- hint: write criteria -->\n2. Run `make`.\n"
        self.assertEqual(
            strip_html_comments(stray), "1. Don't use ` here.\n\n2. Run `make`.\n"
        )
        self.assertIn("<placeholder>", strip_code_spans("a ` b\n<placeholder>\n`c`"))
        self.assertEqual(
            strip_html_comments("text `<!-- x -->` more"), "text `<!-- x -->` more"
        )
        issue = (
            "`AGENTS.md` outside `<!-- gsd-path:begin -->` to "
            "`<!-- gsd-path:end -->`."
        )
        self.assertEqual(strip_html_comments(issue), issue)
        self.assertEqual(strip_html_comments("a <!-- x --> b"), "a  b")

    def test_reviews_bind_intent_criterion_with_sub_bullet_continuations(self) -> None:
        joined = (
            "At a store with a due review: - The board lists the store. "
            "- The dashboard shows a badge."
        )
        for phase in ("wave", "final"):
            with self.subTest(phase=phase), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                self.write_plan_handoff(root)
                if phase == "wave":
                    relative = self.write_wave_review(root)
                    validate = lambda: check_handoffs.validate_wave(root, review=relative)
                else:
                    self.write_state(root, "ship", "active")
                    self.write_final_review(root)
                    relative = ".project/review/FINAL.md"
                    validate = lambda: check_handoffs.validate_final(root)
                intent = root / ".project/intent/INTENT.md"
                intent.write_bytes(
                    intent.read_text(encoding="utf-8")
                    .replace(
                        "1. The demo command prints hello.",
                        "1. At a store with a due review:\n"
                        "   - The board lists the store.\n"
                        "   - The dashboard shows a badge.",
                    )
                    .encode("utf-8")
                )
                review = root / relative
                original = review.read_text(encoding="utf-8")
                review.write_bytes(
                    original.replace(
                        "### SC1 — The demo command prints hello.",
                        f"### SC1 — {joined}",
                    ).encode("utf-8")
                )
                self.assertEqual(validate()["verdict"], "pass")
                # Issue #392: the `- ` markers of the sub-bullets are not part of
                # the compared text; every word is.
                review.write_bytes(
                    original.replace(
                        "### SC1 — The demo command prints hello.",
                        "### SC1 — At a store with a due review: The board lists the store. "
                        "The dashboard shows a badge.",
                    ).encode("utf-8")
                )
                self.assertEqual(validate()["verdict"], "pass")
                for changed in (
                    "At a store with a due review: The board lists the store. "
                    "The dashboard shows a banner.",
                    "At a store with a due review: The board lists the store.",
                    "At a store with a due review: The dashboard shows a badge. "
                    "The board lists the store.",
                ):
                    with self.subTest(changed=changed):
                        review.write_bytes(
                            original.replace(
                                "### SC1 — The demo command prints hello.", f"### SC1 — {changed}"
                            ).encode("utf-8")
                        )
                        with self.assertRaisesRegex(
                            check_handoffs.HandoffError, "SC1 heading text differs from INTENT.md"
                        ):
                            validate()

    def test_reviews_compare_a_hyphen_inside_an_intent_criterion_line(self) -> None:
        # Only the `- ` markers of sub-bullet lines are optional. A minus sign
        # inside a line is part of the criterion.
        cases = (
            (
                "1. The balance is credit - debit:\n   - for a store\n   - for a region",
                (
                    "The balance is credit - debit: - for a store - for a region",
                    "The balance is credit - debit: for a store for a region",
                ),
                (
                    "The balance is credit debit: for a store for a region",
                    "The balance is credit debit: - for a store - for a region",
                ),
            ),
            ("1. The balance is credit - debit.", ("The balance is credit - debit.",),
             ("The balance is credit debit.",)),
            # Without its marker this sub-bullet would read as criterion 2.
            ("1. The steps:\n   -  2. run the demo", ("The steps: - 2. run the demo",),
             ("The steps: run the demo",)),
        )
        for phase in ("wave", "final"):
            for source, accepted, rejected in cases:
                with self.subTest(phase=phase, source=source), tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    self.write_plan_handoff(root)
                    if phase == "wave":
                        relative = self.write_wave_review(root)
                        validate = lambda: check_handoffs.validate_wave(root, review=relative)
                    else:
                        self.write_state(root, "ship", "active")
                        self.write_final_review(root)
                        relative = ".project/review/FINAL.md"
                        validate = lambda: check_handoffs.validate_final(root)
                    intent = root / ".project/intent/INTENT.md"
                    intent.write_bytes(intent.read_text(encoding="utf-8").replace(
                        "1. The demo command prints hello.", source
                    ).encode("utf-8"))
                    review = root / relative
                    original = review.read_text(encoding="utf-8")
                    for heading in accepted:
                        review.write_bytes(original.replace(
                            "### SC1 — The demo command prints hello.", f"### SC1 — {heading}"
                        ).encode("utf-8"))
                        self.assertEqual(validate()["verdict"], "pass", heading)
                    for heading in rejected:
                        review.write_bytes(original.replace(
                            "### SC1 — The demo command prints hello.", f"### SC1 — {heading}"
                        ).encode("utf-8"))
                        with self.assertRaisesRegex(
                            check_handoffs.HandoffError, "SC1 heading text differs from INTENT.md"
                        ):
                            validate()

    def test_wave_binds_a_quote_to_the_criterion_with_the_same_hyphens(self) -> None:
        # Two acceptance criteria differ only by a minus sign. The quote of
        # the second one must stay the second one, at the gate and in the
        # finding groups that fix tasks are made from.
        from scripts import review_findings

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_plan_handoff(root)
            relative = self.write_wave_review(root, verdict="blocked")
            self.write_coverage_task(
                root, "T001", "- SC1", acceptance="1. Render `a b`\n2. Render `a - b`"
            )
            review = root / relative
            original = review.read_text(encoding="utf-8").replace(
                "## T001 — Demo task T001: pass", "## T001 — Demo task T001: fail"
            )
            old = "- ✅ The demo command prints hello. — ran hello.py"
            review.write_bytes(original.replace(
                old,
                "- ❌ Render `a - b` — found: prints `a b`, src/app.py:3\n"
                "- ✅ Render `a b` — prints `a b` as accepted",
            ).encode("utf-8"))
            self.assertEqual(check_handoffs.validate_wave(root, review=relative)["verdict"], "blocked")
            (group,) = review_findings.compute(root, ".project", 1, 1)["groups"]
            self.assertEqual((group["locator"], group["criterion"]), ("t001_ac2", "Render `a - b`"))
            self.write_coverage_task(root, "T001", "- SC1", acceptance="1. Render `a - b`")
            task_text = (root / ".project/tasks/T001-demo.md").read_text(encoding="utf-8")
            self.assertEqual(
                check_handoffs.task_review_observation("Render `a - b` — none", task_text), "none"
            )
            self.assertEqual(
                check_handoffs.task_review_observation("Render `a b` — none", task_text),
                "Render `a b` — none",
            )

    def test_wave_checks_evidence_after_task_criterion_quoted_without_list_markers(self) -> None:
        # Issue #392: a wrapped criterion is stored with the `- ` markers of its
        # sub-bullets. A quote without them is still the quoted criterion, so
        # the evidence after it gets the same checks.
        stored = "The demo command: - prints hello - exits with 0"
        bare = "The demo command: prints hello exits with 0"
        for verdict, marker in (("pass", "✅"), ("fail", "❌")):
            with self.subTest(verdict=verdict), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                self.write_plan_handoff(root)
                relative = self.write_wave_review(root)
                self.write_coverage_task(
                    root, "T001", "- SC1",
                    acceptance="1. The demo command:\n   - prints hello\n   - exits with 0",
                )
                review = root / relative
                original = review.read_text(encoding="utf-8").replace(
                    "## T001 — Demo task T001: pass", f"## T001 — Demo task T001: {verdict}"
                )
                if verdict == "fail":
                    original = original.replace("Wave verdict: pass", "Wave verdict: blocked")
                old = "- ✅ The demo command prints hello. — ran hello.py"
                for quote in (stored, bare):
                    with self.subTest(quote=quote):
                        review.write_bytes(original.replace(
                            old, f"- {marker} {quote} — ran hello.py; exit 0"
                        ).encode("utf-8"))
                        result = check_handoffs.validate_wave(root, review=relative)
                        self.assertEqual(result["verdict"], "pass" if verdict == "pass" else "blocked")
                        for evidence in ("none", ""):
                            review.write_bytes(original.replace(
                                old, f"- {marker} {quote} — {evidence}"
                            ).encode("utf-8"))
                            with self.assertRaisesRegex(check_handoffs.HandoffError, "is empty"):
                                check_handoffs.validate_wave(root, review=relative)
                task_text = (root / ".project/tasks/T001-demo.md").read_text(encoding="utf-8")
                for changed in (
                    "The demo command: prints hello exits with 1",
                    "The demo command: prints hello",
                    "The demo command: exits with 0 prints hello",
                ):
                    with self.subTest(changed=changed):
                        self.assertEqual(
                            check_handoffs.task_review_observation(f"{changed} — none", task_text),
                            f"{changed} — none",
                        )

    def test_task_review_observation_prefers_the_exact_and_longest_quote(self) -> None:
        for acceptance, item, evidence in (
            ("1. Returns\n   - 5 items\n2. Returns 5 items", "Returns 5 items — ran it", "ran it"),
            ("1. Prints hello\n2. Prints hello — and exits 0", "Prints hello — and exits 0 — ran it", "ran it"),
            ("1. Prints hello\n2. Prints hello — and exits 0", "Prints hello — and exits 0", ""),
        ):
            with self.subTest(item=item), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                self.write_coverage_task(root, "T001", "- SC1", acceptance=acceptance)
                task_text = (root / ".project/tasks/T001-demo.md").read_text(encoding="utf-8")
                self.assertEqual(check_handoffs.task_review_observation(item, task_text), evidence)

    def test_wave_checks_evidence_after_exact_quoted_task_criterion(self) -> None:
        for verdict, marker in (("pass", "✅"), ("fail", "❌")):
            with self.subTest(verdict=verdict), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                self.write_plan_handoff(root)
                relative = self.write_wave_review(root)
                criterion = "AC1 — `hello.py <integer>` prints the signed integer."
                self.write_coverage_task(
                    root, "T001", "- SC1",
                    acceptance="1. AC1 — `hello.py <integer>` prints\n   the signed integer.",
                )
                review = root / relative
                original = review.read_text(encoding="utf-8").replace(
                    "## T001 — Demo task T001: pass", f"## T001 — Demo task T001: {verdict}"
                )
                if verdict == "fail":
                    original = original.replace("Wave verdict: pass", "Wave verdict: blocked")
                old = "- ✅ The demo command prints hello. — ran hello.py"
                review.write_bytes(original.replace(old, f"- {marker} {criterion} — ran hello.py 7; stdout 7").encode("utf-8"))
                result = check_handoffs.validate_wave(root, review=relative)
                self.assertEqual(result["verdict"], "pass" if verdict == "pass" else "blocked")
                for evidence in ("<observed result>", "none", ""):
                    with self.subTest(evidence=evidence):
                        review.write_bytes(original.replace(old, f"- {marker} {criterion} — {evidence}").encode("utf-8"))
                        with self.assertRaises(check_handoffs.HandoffError):
                            check_handoffs.validate_wave(root, review=relative)
                review.write_bytes(original.replace(
                    old,
                    f"- {marker} AC1 — `other.py <integer>` prints the signed integer. — <observed result>",
                ).encode("utf-8"))
                with self.assertRaisesRegex(check_handoffs.HandoffError, "placeholder"):
                    check_handoffs.validate_wave(root, review=relative)

    def test_wave_command_checks_evidence_when_a_task_repeats_a_criterion_number(self) -> None:
        # Issue #374: landed task bytes are frozen, so a repeated number must
        # not stop the review gate. The plan gate still rejects the number.
        script = Path(__file__).resolve().parents[1] / "scripts/check_handoffs.py"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_plan_handoff(root)
            self.write_coverage_task(
                root, "T001", "- SC1",
                acceptance=(
                    "1. The demo command prints hello.\n"
                    "2. The demo keeps its log.\n"
                    "2. The demo exits zero."
                ),
            )

            def run(phase: str, *arguments: str) -> subprocess.CompletedProcess:
                return subprocess.run(
                    [sys.executable, "-B", str(script), phase, "--repo", str(root), *arguments],
                    capture_output=True, encoding="utf-8", errors="replace",
                )

            planned = run("plan")
            self.assertNotEqual(planned.returncode, 0, planned.stdout)
            self.assertIn("repeated numbered item 2", planned.stderr)

            relative = self.write_wave_review(root)
            review = root / relative
            old = "- ✅ The demo command prints hello. — ran hello.py"
            observed = (
                f"{old}\n"
                "- ✅ The demo keeps its log. — log has 3 lines\n"
                "- ✅ The demo exits zero. — exit status 0"
            )
            original = review.read_text(encoding="utf-8")
            review.write_bytes(original.replace(old, observed).encode("utf-8"))
            passed = run("wave", "--review", relative)
            self.assertEqual(passed.returncode, 0, passed.stderr)
            for criterion in ("The demo keeps its log.", "The demo exits zero."):
                for evidence, reason in (
                    (criterion, "evidence is empty"),
                    (f"{criterion} — none", "evidence is empty"),
                    (f"{criterion} — <observed result>", "placeholder"),
                ):
                    with self.subTest(evidence=evidence):
                        review.write_bytes(
                            original.replace(old, f"{observed}\n- ✅ {evidence}").encode("utf-8")
                        )
                        failed = run("wave", "--review", relative)
                        self.assertNotEqual(failed.returncode, 0, failed.stdout)
                        self.assertIn(f"{relative.rsplit('/', 1)[1]} task T001", failed.stderr)
                        self.assertIn(reason, failed.stderr)

    def test_wave_requires_every_claim_accounted_for(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_plan_handoff(root)
            relative = self.write_wave_review(root)
            self.write_coverage_task(
                root, "T001", "- SC1",
                acceptance="1. First claim holds.\n2. Second claim holds.",
            )
            task_path = root / ".project/tasks/T001-demo.md"
            task_path.write_bytes(task_path.read_text(encoding="utf-8").replace(
                "## Acceptance criteria\n\n1. First claim holds.\n2. Second claim holds.",
                "## Acceptance criteria\n\n1. First claim holds.\n2. Second claim holds."
                "\n\n## Interface contract\n\n- `render(name)` returns the greeting.",
            ).encode("utf-8"))
            review = root / relative

            # Id citations cover every claim, including the interface bullet,
            # and one observation may cover several identified claims.
            review.write_bytes(review.read_text(encoding="utf-8").replace(
                "- ✅ The demo command prints hello. — ran hello.py",
                "- ✅ T001/AC1, T001/AC2 — both hold in one run of the suite\n"
                "- ✅ T001/IF1 — render observed",
            ).encode("utf-8"))
            result = check_handoffs.validate_wave(root, review=relative)
            self.assertEqual(result["verdict"], "pass")

            # An authorized disposition accounts for a claim without proving
            # it, but only by citing a numbered INTENT Correction (#477).
            intent = root / ".project/intent/INTENT.md"
            intent.write_bytes(intent.read_text(encoding="utf-8").replace(
                "## Success criteria",
                "## Corrections\n\n- C1 2026-10-26: \"AC2 is deferred out of scope\"\n\n"
                "## Success criteria",
            ).encode("utf-8"))
            review.write_bytes(review.read_text(encoding="utf-8").replace(
                "- ✅ T001/AC1, T001/AC2 — both hold in one run of the suite",
                "- ✅ T001/AC1 — observed\n"
                "- T001/AC2 — disposition: owner ruling 2026-10-26 (C1): out of scope",
            ).encode("utf-8"))
            self.assertEqual(
                check_handoffs.validate_wave(root, review=relative)["verdict"], "pass"
            )
            # A correction that does not exist cannot authorize anything.
            review.write_bytes(review.read_text(encoding="utf-8").replace(
                "(C1): out of scope", "(C9): out of scope"
            ).encode("utf-8"))
            with self.assertRaisesRegex(
                check_handoffs.HandoffError, "C9.*does not define"
            ):
                check_handoffs.validate_wave(root, review=relative)
            review.write_bytes(review.read_text(encoding="utf-8").replace(
                "owner ruling 2026-10-26 (C9): out of scope",
                "deferred by 2026-10-26 owner ruling: out of scope",
            ).encode("utf-8"))
            with self.assertRaisesRegex(
                check_handoffs.HandoffError, "cites no INTENT Correction"
            ):
                check_handoffs.validate_wave(root, review=relative)

            # A disposition without a dated authority and a reason accounts
            # for nothing.
            authorized = (
                "- T001/AC2 — disposition: deferred by 2026-10-26 owner ruling: out of scope"
            )
            for unauthorized in (
                "- T001/AC2 — disposition: skipped",
                "- T001/AC2 — disposition: owner ruling: out of scope",
                "- T001/AC2 — disposition: 2026-10-26: out of scope",
                "- T001/AC2 — disposition: owner 2026-10-26: ",
                "Narrative T001/AC2 disposition: owner 2026-10-26: out of scope",
            ):
                with self.subTest(unauthorized=unauthorized):
                    review.write_bytes(review.read_text(encoding="utf-8").replace(
                        authorized, unauthorized
                    ).encode("utf-8"))
                    with self.assertRaisesRegex(check_handoffs.HandoffError, r"T001/AC2"):
                        check_handoffs.validate_wave(root, review=relative)
                    review.write_bytes(review.read_text(encoding="utf-8").replace(
                        unauthorized, authorized
                    ).encode("utf-8"))

            # Dropping every reference to the second acceptance claim fails,
            # naming its stable id.
            review.write_bytes(review.read_text(encoding="utf-8").replace(
                "- ✅ T001/AC1 — observed\n"
                "- T001/AC2 — disposition: deferred by 2026-10-26 owner ruling: out of scope",
                "- ✅ First claim holds. — observed\n",
            ).encode("utf-8"))
            with self.assertRaisesRegex(
                check_handoffs.HandoffError, r"T001/AC2"
            ):
                check_handoffs.validate_wave(root, review=relative)

    def test_wave_validates_excluded_by_against_corrections(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_plan_handoff(root)
            intent = root / ".project/intent/INTENT.md"
            intent.write_bytes(intent.read_text(encoding="utf-8").replace(
                "## Success criteria",
                "## Corrections\n\n- C1 2026-10-26: \"the slow-path output is excluded\"\n\n"
                "## Success criteria",
            ).encode("utf-8"))
            relative = self.write_wave_review(root)
            review = root / relative
            old = "- {marker} hello.py output"
            marker_line = "- ✅ hello.py output"

            # A passing SC may exclude a subclaim by an existing correction.
            review.write_bytes(review.read_text(encoding="utf-8").replace(
                marker_line,
                marker_line + "\n- Excluded by C1: the slow-path output",
            ).encode("utf-8"))
            self.assertEqual(
                check_handoffs.validate_wave(root, review=relative)["verdict"], "pass"
            )

            # An exclusion citing a correction that does not exist fails.
            review.write_bytes(review.read_text(encoding="utf-8").replace(
                "- Excluded by C1: the slow-path output",
                "- Excluded by C7: the slow-path output",
            ).encode("utf-8"))
            with self.assertRaisesRegex(
                check_handoffs.HandoffError, "C7.*does not define"
            ):
                check_handoffs.validate_wave(root, review=relative)

            # An exclusion on a failing SC is a contradiction, not retained scope.
            review.write_bytes(review.read_text(encoding="utf-8").replace(
                "- Excluded by C7: the slow-path output",
                "- Excluded by C1: the slow-path output",
            ).replace(
                "### SC1 — The demo command prints hello.: pass",
                "### SC1 — The demo command prints hello.: fail",
            ).replace(
                "- ✅ hello.py output",
                "- ❌ hello.py output — prints goodbye instead",
            ).replace("Wave verdict: pass", "Wave verdict: blocked").encode("utf-8"))
            with self.assertRaisesRegex(
                check_handoffs.HandoffError, "retained scope, not a failure"
            ):
                check_handoffs.validate_wave(root, review=relative)

    def test_corrections_require_numbered_append_only_ids(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_plan_handoff(root)
            intent = root / ".project/intent/INTENT.md"
            original = intent.read_text(encoding="utf-8")

            def corrections_with(section: str) -> None:
                intent.write_bytes(original.replace("## Success criteria", section).encode("utf-8"))

            corrections_with(
                "## Corrections\n\n- 2026-10-26: \"old-format ruling\"\n\n## Success criteria"
            )
            with self.assertRaisesRegex(
                check_handoffs.HandoffError, "not numbered"
            ):
                check_handoffs.validate_wave(root, review=self.write_wave_review(root))
            with self.assertRaisesRegex(
                check_handoffs.HandoffError, "not numbered"
            ):
                check_handoffs.validate_intent(root)

            corrections_with(
                "## Corrections\n\n- C1 2026-10-26: \"first\"\n"
                "- C1 2026-10-27: \"duplicate\"\n\n## Success criteria"
            )
            with self.assertRaisesRegex(
                check_handoffs.HandoffError, "repeats C1"
            ):
                check_handoffs.validate_wave(root, review=self.write_wave_review(root))

            corrections_with(
                "## Corrections\n\n- C1 2026-10-26: \"first\"\n"
                "- C3 2026-10-27: \"skip\"\n\n## Success criteria"
            )
            with self.assertRaisesRegex(
                check_handoffs.HandoffError, "contiguous"
            ):
                check_handoffs.validate_wave(root, review=self.write_wave_review(root))

    def test_effective_contract_separates_retained_scope_from_deferrals(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_plan_handoff(root)
            intent = root / ".project/intent/INTENT.md"
            intent.write_bytes(intent.read_text(encoding="utf-8").replace(
                "## Success criteria",
                "## Corrections\n\n- C1 2026-10-26: \"the slow-path output is excluded\"\n\n"
                "## Success criteria",
            ).encode("utf-8"))
            relative = self.write_wave_review(root)
            review = root / relative
            review.write_bytes(review.read_text(encoding="utf-8").replace(
                "- ✅ hello.py output",
                "- ✅ hello.py output\n- Excluded by C1: the slow-path output",
            ).replace(
                "- ✅ The demo command prints hello. — ran hello.py",
                "- ✅ T001/AC1 — observed\n"
                "- T001/AC2 — disposition: owner ruling 2026-10-26 (C1): out of scope",
            ).encode("utf-8"))

            result = check_handoffs.effective_contract(root)

            self.assertEqual(result["corrections"], {"C1": '2026-10-26: "the slow-path output is excluded"'})
            states = {entry["criterion"]: entry["state"] for entry in result["criteria"]}
            self.assertEqual(states, {"SC1": "retained-scope", "SC2": "original-claim"})
            sc1 = next(entry for entry in result["criteria"] if entry["criterion"] == "SC1")
            self.assertEqual(sc1["excluded"][0]["correction"], "C1")
            self.assertEqual(sc1["excluded"][0]["subclaim"], "the slow-path output")
            (disposition,) = result["dispositions"]
            self.assertEqual(disposition["claims"], ["T001/AC2"])
            self.assertEqual(disposition["corrections"], ["C1"])
            self.assertEqual(disposition["state"], "deferred")

            # Only the latest cycle of a wave feeds the view, and entries a
            # correction does not authorize never appear in it.
            later = root / ".project/review/wave-1.cycle2.md"
            later.write_bytes(
                (root / ".project/review/wave-1.cycle1.md").read_text(encoding="utf-8")
                .replace("Cycle: 1", "Cycle: 2")
                .replace("- Excluded by C1: the slow-path output", "")
                .replace(
                    "- T001/AC2 — disposition: owner ruling 2026-10-26 (C1): out of scope",
                    "- T001/AC2 — disposition: owner ruling 2026-10-26 (C9): out of scope",
                )
                .encode("utf-8")
            )
            result = check_handoffs.effective_contract(root)
            states = {entry["criterion"]: entry["state"] for entry in result["criteria"]}
            self.assertEqual(states, {"SC1": "original-claim", "SC2": "original-claim"})
            self.assertEqual(result["dispositions"], [])

            # A legacy disposition citing no correction, and an exclusion
            # hidden in a comment, are not effective either.
            latest = root / ".project/review/wave-1.cycle3.md"
            latest.write_bytes(
                later.read_text(encoding="utf-8")
                .replace("Cycle: 2", "Cycle: 3")
                .replace(
                    "- ✅ hello.py output",
                    "- ✅ hello.py output\n<!-- - Excluded by C1: the slow-path output -->",
                )
                .replace(
                    "- T001/AC2 — disposition: owner ruling 2026-10-26 (C9): out of scope",
                    "- T001/AC2 — disposition: deferred by 2026-10-26 owner ruling: out of scope",
                )
                .encode("utf-8")
            )
            result = check_handoffs.effective_contract(root)
            states = {entry["criterion"]: entry["state"] for entry in result["criteria"]}
            self.assertEqual(states, {"SC1": "original-claim", "SC2": "original-claim"})
            self.assertEqual(result["dispositions"], [])

    def test_wave_rejects_placeholder_task_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_plan_handoff(root)
            relative = self.write_wave_review(root)
            review = root / relative
            review.write_bytes(
                review.read_text(encoding="utf-8").replace(
                    "- ✅ The demo command prints hello. — ran hello.py",
                    "- ✅ none",
                ).encode("utf-8"),
            )

            with self.assertRaisesRegex(check_handoffs.HandoffError, "is empty"):
                check_handoffs.validate_wave(root, review=relative)

    def test_wave_requires_evidence_under_each_owned_sc(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_plan_handoff(root)
            relative = self.write_wave_review(root)
            review = root / relative
            review.write_bytes(
                review.read_text(encoding="utf-8").replace(
                    "- ✅ hello.py output\n", ""
                ).encode("utf-8"),
            )

            with self.assertRaisesRegex(
                check_handoffs.HandoffError, "SC1 lacks pass evidence"
            ):
                check_handoffs.validate_wave(root, review=relative)

    def test_wave_format_errors_say_what_the_gate_expects(self) -> None:
        # Issue #392: each message names the rule the reviewer must follow.
        t001 = "## T001 — Demo task T001: pass\n\n- ✅ The demo command prints hello. — ran hello.py\n\n"
        t002 = "## T002 — Demo task T002: pass\n\n- ✅ The demo test suite is green. — unittest OK\n\n"
        blocked = ("Wave verdict: pass", "Wave verdict: blocked")
        order = "must review exactly T001, T002 in task id order"
        sc1 = "### SC1 — The demo command prints hello.: pass\n- ✅ hello.py output\n"
        sc2 = "### SC2 — The demo test suite is green.: pass\n- ✅ unittest\n"
        cases = (
            # Issue #437: completion compares SC headings by position, so the gate does too.
            (
                "SC sections out of ascending order",
                [(sc1 + sc2, sc2 + sc1)],
                "Intent coverage must cover exactly SC1, SC2 in ascending SC order",
            ),
            (
                "SC heading with an ASCII hyphen",
                [("### SC2 — The demo", "### SC2 - The demo")],
                "has an invalid Intent coverage heading: ### SC2 - The demo test suite is "
                "green.: pass; use `### SCn — <criterion>: pass` or `: fail` with an em dash (—)",
            ),
            (
                "SC verdict without a space after the colon",
                [("green.: pass", "green.:pass")],
                "has an invalid Intent coverage heading: ### SC2 — The demo test suite is green.:pass; "
                "use `### SCn — <criterion>: pass` or `: fail` with an em dash (—)",
            ),
            (
                "SC heading with trailing whitespace",
                [("green.: pass", "green.: pass ")],
                "has an invalid Intent coverage heading: ### SC2 — The demo test suite is green.: pass; "
                "use `### SCn — <criterion>: pass` or `: fail` with an em dash (—)",
            ),
            (
                "indented SC heading",
                [("### SC2 — The demo", " ### SC2 — The demo")],
                "has an invalid Intent coverage heading: ### SC2 — The demo test suite is green.: pass; "
                "use `### SCn — <criterion>: pass` or `: fail` with an em dash (—)",
            ),
            ("sections in PLAN table order", [(t001 + t002, t002 + t001)], order),
            ("blocked review, sections out of order", [blocked, (t001 + t002, t002 + t001)], order),
            ("blocked review, unknown task", [blocked, ("## T002 — Demo", "## T009 — Demo")], order),
            (
                "heading is not the task title",
                [("## T001 — Demo task T001: pass", "## T001 — The demo task: pass")],
                "title for T001 differs from task file; expected the exact `title:` value: Demo task T001",
            ),
            (
                "SC evidence without the marker prefix",
                [("- ✅ hello.py output", "- hello.py output ✅")],
                "SC1 lacks pass evidence; add a line that starts with `- ✅ ` under its heading",
            ),
            (
                "failed task described without a marker line",
                [blocked, (t001, "## T001 — Demo task T001: fail\n\nBlocking findings:\n- prints goodbye, hello.py:3\n\n")],
                "task T001 lacks fail evidence; add a line that starts with `- ❌ ` under its heading",
            ),
            (
                "literal HTML outside backticks",
                [("— ran hello.py", "— the output has <b>hello</b>")],
                "task T001 pass evidence still contains the placeholder <b>; replace it with the "
                "real value. A value cannot be only a placeholder; literal text such as an HTML "
                "tag must be inside a sentence, in backticks",
            ),
        )
        for label, edits, message in cases:
            with self.subTest(label), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                self.write_plan_handoff(root)
                relative = self.write_wave_review(root)
                review = root / relative
                text = review.read_text(encoding="utf-8")
                for old, new in edits:
                    self.assertIn(old, text)
                    text = text.replace(old, new)
                review.write_bytes(text.encode("utf-8"))
                with self.assertRaises(check_handoffs.HandoffError) as failure:
                    check_handoffs.validate_wave(root, review=relative)
                self.assertEqual(str(failure.exception), f"wave-1.cycle1.md {message}")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_plan_handoff(root)
            relative = self.write_wave_review(root)
            review = root / relative
            review.write_bytes(review.read_text(encoding="utf-8").replace(
                "— ran hello.py", "— the output has `<b>hello</b>`"
            ).encode("utf-8"))
            self.assertEqual(check_handoffs.validate_wave(root, review=relative)["verdict"], "pass")

    def test_wave_rejects_pass_while_an_owned_sc_failed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_plan_handoff(root)
            relative = self.write_wave_review(root, sc1="fail", verdict="pass")

            with self.assertRaises(check_handoffs.HandoffError) as failure:
                check_handoffs.validate_wave(root, review=relative)
            self.assertIn("owned SC failed", str(failure.exception))

    def test_wave_rejects_a_missing_owned_sc(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_plan_handoff(root)
            relative = self.write_wave_review(root)
            review = root / relative
            review.write_bytes(
                review.read_text(encoding="utf-8").replace("### SC2 —", "### SC9 —").encode("utf-8"),
            )

            with self.assertRaises(check_handoffs.HandoffError) as failure:
                check_handoffs.validate_wave(root, review=relative)
            self.assertIn("exactly SC1, SC2", str(failure.exception))

    def test_wave_rejects_a_noncanonical_review_path(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_plan_handoff(root)
            relative = self.write_wave_review(root)

            with self.assertRaisesRegex(
                check_handoffs.HandoffError, "wave review must be the canonical path"
            ):
                check_handoffs.validate_wave(root, review="/" + relative)

    def test_wave_accepts_windows_separators_in_the_review_path(self) -> None:
        # Issue #470: a native Windows spelling of the same canonical path
        # validates; separators are normalized at the CLI boundary and every
        # other restriction applies unchanged.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_plan_handoff(root)
            relative = self.write_wave_review(root)
            backslashed = relative.replace("/", "\\")

            result = check_handoffs.validate_wave(root, review=backslashed)

            self.assertEqual(result["wave"], 1)
            # The other restrictions still refuse: traversal, absolute, and
            # noncanonical depth all keep their canonical-path error.
            for hostile in (
                ".project\\review\\..\\review\\wave-1.cycle1.md",
                "\\\\.project\\review\\wave-1.cycle1.md",
                "review\\wave-1.cycle1.md",
            ):
                with self.subTest(path=hostile), self.assertRaisesRegex(
                    check_handoffs.HandoffError,
                    "unrecognized wave review file|wave review must be the canonical path",
                ):
                    check_handoffs.validate_wave(root, review=hostile)

    def test_wave_rejects_the_wrong_task_standing_in(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_plan_handoff(root)
            relative = self.write_wave_review(root)
            review = root / relative
            review.write_bytes(
                review.read_text(encoding="utf-8").replace(
                    "## T002 — Demo task T002: pass",
                    "## T003 — Demo task T003: pass",
                ).encode("utf-8"),
            )

            with self.assertRaisesRegex(
                check_handoffs.HandoffError, "must review exactly T001, T002"
            ):
                check_handoffs.validate_wave(root, review=relative)

    def test_wave_still_checks_structure_when_it_owns_no_criteria(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_plan_handoff(root)
            self.write_plan_coverage(
                root,
                rows="| SC1 | T003 | AC1 |\n| SC2 | T003 | AC2 |\n",
                task_rows=(
                    "| T001 | Demo task T001 | — | src/app.py |\n"
                    "| T002 | Demo task T002 | — | tests/test_app.py |\n"
                    "\n## Wave 2 — coverage\n\n"
                    "Goal: Cover intent.\n"
                    "Review depth: full\n\n"
                    "| Task | Title | Deps | Files |\n"
                    "|------|-------|------|-------|\n"
                    "| T003 | Demo task T003 | — | docs/result.md |\n"
                ),
            )
            self.write_coverage_task(root, "T001", "- None")
            self.write_coverage_task(root, "T002", "- None")
            self.write_coverage_task(
                root,
                "T003",
                "- SC1\n- SC2",
                acceptance=(
                    "1. The demo command prints hello.\n"
                    "2. The demo test suite is green."
                ),
                verify="python3 docs/result.md",
                wave=2,
                files="docs/result.md",
            )
            relative = self.write_wave_review(root)
            review = root / relative
            review.write_bytes(
                review.read_text(encoding="utf-8").replace(
                    "Tasks reviewed: 2", "Tasks reviewed: 1"
                ).encode("utf-8"),
            )

            with self.assertRaisesRegex(
                check_handoffs.HandoffError, "Tasks reviewed does not match Wave 1"
            ):
                check_handoffs.validate_wave(root, review=relative)

    def write_final_review(
        self,
        root: Path,
        *,
        verdict: str = "pass",
        sc1: str = "met",
        check: str = "`python3 hello.py`",
        observed: str = "hello",
        surface: str = "",
        project_dir: str = ".project",
    ) -> None:
        if not (root / ".git").exists():
            git(root, "init", "-q", "-b", "gsd-path/M001")
            git(root, "config", "user.email", "test@example.test")
            git(root, "config", "user.name", "Test")
            git(root, "add", ".")
            git(root, "commit", "-q", "-m", "reviewed product")
        reviewed_head = git_output(root, "rev-parse", "HEAD")
        surface = f"\n- **Surface**: {surface}" if surface else ""
        self.write(
            root,
            f"{project_dir}/review/FINAL.md",
            f"""# Final Review — demo

Reviewed HEAD: {reviewed_head}
Overall verdict: {verdict}

## Success criteria

### SC1 — The demo command prints hello.

- **Verdict**: {sc1}
- **Check**: {check}
- **Observed**: {observed}{surface}
- **Reference**: hello.py:1
- **Finding**: none
- **Fix direction**: none

### SC2 — The demo test suite is green.

- **Verdict**: met
- **Check**: `python3 -m unittest`
- **Observed**: OK
- **Reference**: tests/test_app.py
- **Finding**: none
- **Fix direction**: none
""",
        )
        self.write(
            root,
            f"{project_dir}/review/final-gap-1.md",
            f"""# Gap Review — 1: project verify

Reviewed HEAD: {reviewed_head}
Gap verdict: pass
Risk: Project verify
Waves checked: 1

## Checked evidence
- **Check**: `python3 -m unittest`
- **Observed**: OK
- **Reference**: tests/test_app.py

## Finding
- **Found**: Project verify passed.
- **Fix direction**: none
""",
        )

    def test_final_requires_a_verdict_per_intent_criterion(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_state(root, "ship", "active")
            self.write_intent_criteria(root)
            self.write_final_review(root)

            result = check_handoffs.validate_final(root)

            self.assertEqual(result["criteria"], ["SC1", "SC2"])
            self.assertEqual(result["verdict"], "pass")

    def test_final_requires_a_surface_criterion_to_name_its_surface(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_state(root, "ship", "active")
            self.write_intent_criteria(root, surfaces="Demo web app")
            self.write_plan_coverage(root, surface_contract=SURFACE_CONTRACT)
            self.write_final_review(root)

            with self.assertRaises(check_handoffs.HandoffError) as failure:
                check_handoffs.validate_final(root)
            self.assertIn("SC1 is missing Surface", str(failure.exception))

    def test_final_rejects_a_surface_criterion_walked_on_another_surface(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_state(root, "ship", "active")
            self.write_intent_criteria(root, surfaces="Demo web app")
            self.write_plan_coverage(root, surface_contract=SURFACE_CONTRACT)
            self.write_final_review(root, surface="Some other screen")

            with self.assertRaises(check_handoffs.HandoffError) as failure:
                check_handoffs.validate_final(root)
            self.assertIn("SC1 Surface must name Demo web app", str(failure.exception))

    def test_final_preserves_embedded_surface_delimiters(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_state(root, "ship", "active")
            self.write_intent_criteria(root, surfaces="CLI `count.py`")
            self.write_plan_coverage(root, surface_contract=SURFACE_CONTRACT.replace("Demo web app", "CLI `count.py`"))
            self.write_final_review(root, surface="CLI `count.py`")

            result = check_handoffs.validate_final(root)

            self.assertEqual(result["verdict"], "pass")

    def test_final_accepts_a_walked_surface_criterion(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_state(root, "ship", "active")
            self.write_intent_criteria(root, surfaces="Demo web app")
            self.write_plan_coverage(root, surface_contract=SURFACE_CONTRACT)
            self.write_final_review(root, surface="Demo web app")

            result = check_handoffs.validate_final(root)

            self.assertEqual(result["verdict"], "pass")

    def test_final_accepts_embedded_angle_brackets_in_surface_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_state(root, "ship", "active")
            self.write_intent_criteria(root, surfaces="Demo web app")
            self.write_plan_coverage(root, surface_contract=SURFACE_CONTRACT)
            self.write_final_review(
                root,
                check="tool < request.json",
                observed="the <empty> state renders the starter card",
                surface="Demo web app",
            )

            result = check_handoffs.validate_final(root)

            self.assertEqual(result["verdict"], "pass")

    def test_final_accepts_multiline_observed_sub_bullets(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_state(root, "ship", "active")
            self.write_intent_criteria(root, surfaces="Demo web app")
            self.write_plan_coverage(root, surface_contract=SURFACE_CONTRACT)
            self.write_final_review(root, surface="Demo web app")
            final_path = root / ".project/review/FINAL.md"
            text = final_path.read_text(encoding="utf-8")
            text = text.replace(
                "- **Observed**: hello",
                """- **Observed**:
  - Both deactivations notified.
  - In the DB, rows stayed listed.""",
                1,
            )
            final_path.write_text(text, encoding="utf-8")

            result = check_handoffs.validate_final(root)

            self.assertEqual(result["verdict"], "pass")
            block = re.search(
                r"### SC1 — The demo command prints hello\.(.*)(?=### SC2)",
                text,
                re.DOTALL,
            )
            self.assertIsNotNone(block)
            observed = check_handoffs._raw_source_field(block.group(1), "Observed", "FINAL.md SC1")
            self.assertIn("Both deactivations notified.", observed)
            self.assertIn("In the DB, rows stayed listed.", observed)

    def test_final_rejects_a_surface_criterion_without_a_walked_check(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_state(root, "ship", "active")
            self.write_intent_criteria(root, surfaces="Demo web app")
            self.write_plan_coverage(root, surface_contract=SURFACE_CONTRACT)
            self.write_final_review(root, surface="Demo web app", check="none")

            with self.assertRaises(check_handoffs.HandoffError) as failure:
                check_handoffs.validate_final(root)
            self.assertIn("lacks the walked Check", str(failure.exception))

    def test_final_rejects_absence_values_for_surface_evidence(self) -> None:
        cases = (
            ("Check", "n/a", "hello"),
            ("Observed", "`python3 hello.py`", "null"),
        )
        for field, check, observed in cases:
            with self.subTest(field=field):
                with tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    self.write_state(root, "ship", "active")
                    self.write_intent_criteria(root, surfaces="Demo web app")
                    self.write_plan_coverage(root, surface_contract=SURFACE_CONTRACT)
                    self.write_final_review(
                        root,
                        check=check,
                        observed=observed,
                        surface="Demo web app",
                    )

                    with self.assertRaises(check_handoffs.HandoffError) as failure:
                        check_handoffs.validate_final(root)
                    self.assertIn(
                        f"FINAL.md SC1 surface {field} is empty",
                        str(failure.exception),
                    )

    def test_final_rejects_quoted_absence_values_for_surface_evidence(self) -> None:
        cases = (
            ("Check", '"none"', "hello", "lacks the walked Check"),
            ("Observed", "`python3 hello.py`", "'null'", "surface Observed is empty"),
            ("Check", "`n/a`", "hello", "surface Check is empty"),
        )
        for field, check, observed, message in cases:
            with self.subTest(field=field, value=check if field == "Check" else observed):
                with tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    self.write_state(root, "ship", "active")
                    self.write_intent_criteria(root, surfaces="Demo web app")
                    self.write_plan_coverage(root, surface_contract=SURFACE_CONTRACT)
                    self.write_final_review(
                        root,
                        check=check,
                        observed=observed,
                        surface="Demo web app",
                    )

                    with self.assertRaises(check_handoffs.HandoffError) as failure:
                        check_handoffs.validate_final(root)
                    self.assertIn(message, str(failure.exception))

    def test_surface_values_reject_nested_quoted_placeholders_and_absence(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_plan_handoff(root)
            self.write_intent_criteria(root, surfaces="Demo web app")
            self.write_plan_coverage(
                root,
                surface_contract=SURFACE_CONTRACT.replace(
                    "Entry: `/demo`",
                    'Entry: " <the route, screen, or command a person opens> "',
                ),
            )

            with self.assertRaises(check_handoffs.HandoffError) as failure:
                check_handoffs.validate_plan(root)
            self.assertIn(
                "surface Entry is still a placeholder",
                str(failure.exception),
            )

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_state(root, "ship", "active")
            self.write_intent_criteria(root, surfaces="Demo web app")
            self.write_plan_coverage(root, surface_contract=SURFACE_CONTRACT)
            self.write_final_review(
                root,
                observed='" \'null\' "',
                surface="Demo web app",
            )

            with self.assertRaises(check_handoffs.HandoffError) as failure:
                check_handoffs.validate_final(root)
            self.assertIn("surface Observed is empty", str(failure.exception))

    def test_final_rejects_pass_without_a_check_or_reference(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_state(root, "ship", "active")
            self.write_intent_criteria(root)
            self.write_final_review(root, check="none")
            final = root / ".project/review/FINAL.md"
            final.write_bytes(
                final.read_text(encoding="utf-8").replace(
                    "- **Reference**: hello.py:1",
                    "- **Reference**: none",
                ).encode("utf-8"),
            )

            with self.assertRaises(check_handoffs.HandoffError) as failure:
                check_handoffs.validate_final(root)
            self.assertIn("SC1 lacks a Check or Reference", str(failure.exception))

    def test_final_requires_evidence_for_a_blocked_criterion(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_state(root, "ship", "active")
            self.write_intent_criteria(root)
            self.write_final_review(root, verdict="blocked", sc1="not-met")

            with self.assertRaisesRegex(
                check_handoffs.HandoffError,
                "not-met verdict requires a Finding and Fix direction",
            ):
                check_handoffs.validate_final(root)

    def test_final_allows_a_blocked_gap_when_all_criteria_are_met(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_state(root, "ship", "active")
            self.write_intent_criteria(root)
            self.write_final_review(root, verdict="blocked")
            gap = root / ".project/review/final-gap-1.md"
            gap.write_bytes(
                gap.read_text(encoding="utf-8")
                .replace("Gap verdict: pass", "Gap verdict: blocked")
                .replace(
                    "- **Fix direction**: none",
                    "- **Fix direction**: Repair the integration and rerun the gap.",
                ).encode("utf-8"),
            )

            result = check_handoffs.validate_final(root)

            self.assertEqual("blocked", result["verdict"])

    def test_final_requires_one_observed_field(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_state(root, "ship", "active")
            self.write_intent_criteria(root)
            self.write_final_review(root)
            final = root / ".project/review/FINAL.md"
            final.write_bytes(
                final.read_text(encoding="utf-8").replace(
                    "- **Observed**: hello\n", ""
                ).encode("utf-8"),
            )

            with self.assertRaisesRegex(
                check_handoffs.HandoffError, "FINAL.md SC1 is missing Observed"
            ):
                check_handoffs.validate_final(root)

    def test_final_binds_each_heading_to_the_intent_criterion(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_state(root, "ship", "active")
            self.write_intent_criteria(root)
            self.write_final_review(root)
            final = root / ".project/review/FINAL.md"
            final.write_bytes(
                final.read_text(encoding="utf-8").replace(
                    "### SC1 — The demo command prints hello.",
                    "### SC1 — Something easier passes.",
                ).encode("utf-8"),
            )

            with self.assertRaisesRegex(
                check_handoffs.HandoffError, "SC1 heading text differs from INTENT.md"
            ):
                check_handoffs.validate_final(root)

    def test_final_rejects_a_duplicate_evidence_field(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_state(root, "ship", "active")
            self.write_intent_criteria(root)
            self.write_final_review(root)
            final = root / ".project/review/FINAL.md"
            final.write_bytes(
                final.read_text(encoding="utf-8").replace(
                    "- **Finding**: none\n",
                    "- **Finding**: none\n- **Finding**: none\n",
                    1,
                ).encode("utf-8"),
            )

            with self.assertRaisesRegex(
                check_handoffs.HandoffError, "FINAL.md SC1 repeats Finding"
            ):
                check_handoffs.validate_final(root)

    def test_final_rejects_repeated_review_metadata_before_archiving(self) -> None:
        for name in ("FINAL.md", "final-gap-1.md"):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                self.write_state(root, "ship", "active")
                self.write_intent_criteria(root)
                self.write_final_review(root)
                artifact = root / ".project/review" / name
                text = artifact.read_text(encoding="utf-8")
                header = next(line for line in text.splitlines()
                              if line.startswith("Reviewed HEAD:"))
                artifact.write_bytes((text + "\n## Recorded output\n\n" + header + "\n").encode("utf-8"))
                with self.assertRaisesRegex(check_handoffs.HandoffError,
                                            "repeats Reviewed HEAD"):
                    check_handoffs.validate_final(root)

    def test_final_rejects_a_stale_reviewed_head(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_state(root, "ship", "active")
            self.write_intent_criteria(root)
            self.write_final_review(root)
            self.write(root, "product.txt", "later\n")
            git(root, "add", "product.txt")
            git(root, "commit", "-q", "-m", "later product")

            with self.assertRaisesRegex(
                check_handoffs.HandoffError, "is not the current HEAD"
            ):
                check_handoffs.validate_final(root)

    def test_final_validates_numbered_gap_reviews(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_state(root, "ship", "active")
            self.write_intent_criteria(root)
            self.write_final_review(root)
            reviewed_head = git_output(root, "rev-parse", "HEAD")
            self.write(
                root,
                ".project/review/final-gap-1.md",
                f"""# Gap Review — 1: project verify

Reviewed HEAD: {reviewed_head}
Gap verdict: pass
Risk: Project verify
Waves checked: 1

## Checked evidence
- **Check**: `python3 -m unittest`
- **Observed**: OK
- **Reference**: tests/test_app.py

## Finding
- **Found**: Project verify passed.
- **Fix direction**: none
""",
            )

            result = check_handoffs.validate_final(root)
            self.assertEqual(result["gaps"], [1])

            gap = root / ".project/review/final-gap-1.md"
            gap.write_bytes(
                gap.read_text(encoding="utf-8").replace(reviewed_head, "b" * 40).encode("utf-8"),
            )
            with self.assertRaises(check_handoffs.HandoffError) as failure:
                check_handoffs.validate_final(root)
            self.assertIn("Reviewed HEAD differs", str(failure.exception))

    def test_final_rejects_a_gap_heading_with_the_wrong_number(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_state(root, "ship", "active")
            self.write_intent_criteria(root)
            self.write_final_review(root)
            gap = root / ".project/review/final-gap-1.md"
            gap.write_bytes(
                gap.read_text(encoding="utf-8").replace(
                    "# Gap Review — 1:", "# Gap Review — 2:"
                ).encode("utf-8"),
            )

            with self.assertRaises(check_handoffs.HandoffError) as failure:
                check_handoffs.validate_final(root)
            self.assertIn("heading does not match", str(failure.exception))

    def test_final_rejects_a_gap_heading_risk_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_state(root, "ship", "active")
            self.write_intent_criteria(root)
            self.write_final_review(root)
            gap = root / ".project/review/final-gap-1.md"
            gap.write_bytes(
                gap.read_text(encoding="utf-8").replace(
                    "Risk: Project verify", "Risk: release packaging"
                ).encode("utf-8"),
            )

            with self.assertRaisesRegex(
                check_handoffs.HandoffError,
                "heading risk does not match Risk field",
            ):
                check_handoffs.validate_final(root)


class SpecReachProbeTests(unittest.TestCase):
    """Spec-reach probes: Edge coverage, Prohibitions, Held-out checks, honest verifier."""

    write = HandoffValidationTests.write
    write_state = HandoffValidationTests.write_state
    write_intent_criteria = HandoffValidationTests.write_intent_criteria
    write_plan_coverage = HandoffValidationTests.write_plan_coverage
    write_coverage_task = HandoffValidationTests.write_coverage_task
    write_plan_handoff = HandoffValidationTests.write_plan_handoff
    write_final_review = HandoffValidationTests.write_final_review

    EDGE_HEAD = (
        "## Edge coverage\n\n"
        "| Edge | Criterion | Category | Disposition | Detail |\n"
        "|------|-----------|----------|-------------|--------|\n"
    )
    PROHIBITION_HEAD = (
        "## Prohibitions\n\n"
        "| Prohibition | Criterion | Must not | Disposition | Detail |\n"
        "|-------------|-----------|----------|-------------|--------|\n"
    )
    VALID_EDGES = (
        "| E1 | SC1 | boundary | held-out | the start date is inclusive |\n"
        "| E2 | SC1 | empty | dismissed | input is always a non-empty list |\n"
        "| E3 | SC2 | none | dismissed | static copy, no data shape |\n"
    )
    VALID_PROHIBITIONS = (
        "| N1 | SC2 | shame the user | judgment | wording is neutral, no guilt |\n"
        "| N2 | SC1 | none | dismissed | nothing else applies |\n"
    )

    def append_intent(self, root: Path, *sections: str) -> None:
        path = root / ".project/intent/INTENT.md"
        text = path.read_text(encoding="utf-8").rstrip("\n") + "\n\n"
        path.write_bytes((text + "\n".join(sections)).encode("utf-8"))

    def edges(self, rows: str) -> str:
        return self.EDGE_HEAD + rows

    def prohibitions(self, rows: str) -> str:
        return self.PROHIBITION_HEAD + rows

    def intent_root(self, root: Path, *sections: str) -> None:
        self.write_intent_criteria(root)
        if sections:
            self.append_intent(root, *sections)

    def assert_intent_error(self, root: Path, pattern: str) -> None:
        with self.assertRaisesRegex(check_handoffs.HandoffError, pattern):
            check_handoffs.validate_intent(root)

    # Intent

    def test_intent_without_probe_sections_is_absent(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.intent_root(root)

            result = check_handoffs.validate_intent(root)

            self.assertEqual(result["edge_coverage"], "absent")
            self.assertEqual(result["prohibitions"], "absent")

    def test_intent_accepts_valid_probe_tables(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.intent_root(
                root,
                self.edges(self.VALID_EDGES),
                self.prohibitions(self.VALID_PROHIBITIONS),
            )

            result = check_handoffs.validate_intent(root)

            self.assertEqual(result["held_out"], ["E1"])
            self.assertEqual(result["judgment"], ["N1"])
            self.assertEqual(result["edge_coverage"], 3)
            self.assertEqual(result["prohibitions"], 2)
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(
                    check_handoffs.main(["intent", "--repo", str(root)]), 0
                )

    def test_intent_rejects_a_criterion_the_edge_walk_skips(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.intent_root(
                root,
                self.edges(
                    "| E1 | SC1 | boundary | held-out | the start date is inclusive |\n"
                ),
            )
            self.assert_intent_error(root, "does not walk SC2")

    def test_intent_rejects_an_unknown_edge_category(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.intent_root(
                root,
                self.edges(
                    "| E1 | SC1 | vibes | held-out | some ruling |\n"
                    "| E2 | SC2 | none | dismissed | static |\n"
                ),
            )
            self.assert_intent_error(root, "unknown category")

    def test_intent_rejects_category_none_that_is_not_dismissed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.intent_root(
                root,
                self.edges(
                    "| E1 | SC1 | none | held-out | some ruling |\n"
                    "| E2 | SC2 | none | dismissed | static |\n"
                ),
            )
            self.assert_intent_error(root, "category none must be dismissed")

    def test_intent_rejects_a_held_out_row_without_detail(self) -> None:
        for detail in ("none", ""):
            with self.subTest(detail=detail), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                self.intent_root(
                    root,
                    self.edges(
                        f"| E1 | SC1 | boundary | held-out | {detail} |\n"
                        "| E2 | SC2 | none | dismissed | static |\n"
                    ),
                )
                self.assert_intent_error(root, "Detail")

    def test_intent_rejects_a_disposition_naming_an_unknown_criterion(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.intent_root(
                root,
                self.edges(
                    "| E1 | SC1 | boundary | criterion SC9 | stated there |\n"
                    "| E2 | SC2 | none | dismissed | static |\n"
                ),
            )
            self.assert_intent_error(root, "unknown SC9")

    def test_intent_rejects_noncontiguous_edge_ids(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.intent_root(
                root,
                self.edges(
                    "| E1 | SC1 | boundary | held-out | the start date is inclusive |\n"
                    "| E3 | SC2 | none | dismissed | static |\n"
                ),
            )
            self.assert_intent_error(root, "contiguous")

    def test_intent_rejects_the_template_placeholder_edge_row(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.intent_root(
                root,
                self.edges(
                    "| E1 | SC1 | <category> | <disposition> | <detail> |\n"
                    "| E2 | SC2 | none | dismissed | static |\n"
                ),
            )
            self.assert_intent_error(root, "unknown category")

    def test_intent_accepts_a_single_all_dismissed_prohibition(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.intent_root(
                root,
                self.prohibitions(
                    "| N1 | all | none | dismissed | library, nobody touches it |\n"
                ),
            )

            result = check_handoffs.validate_intent(root)

            self.assertEqual(result["prohibitions"], 1)
            self.assertEqual(result["judgment"], [])

    def test_intent_rejects_criterion_all_with_judgment(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.intent_root(
                root,
                self.prohibitions(
                    "| N1 | all | shame the user | judgment | wording is neutral |\n"
                ),
            )
            self.assert_intent_error(root, "criterion all must be dismissed")

    def test_intent_rejects_a_placeholder_must_not(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.intent_root(
                root,
                self.prohibitions(
                    "| N1 | SC1 | <what it must never become> | judgment | wording is neutral |\n"
                    "| N2 | SC2 | none | dismissed | nothing applies |\n"
                ),
            )
            self.assert_intent_error(root, "Must not")

    # Intent: further probe rules

    def test_intent_prohibitions_must_walk_every_criterion(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.intent_root(
                root,
                self.prohibitions(
                    "| N1 | SC1 | shame the user | judgment | wording is neutral |\n"
                ),
            )
            self.assert_intent_error(root, "does not walk SC2")

    def test_intent_rejects_an_invalid_prohibition_disposition(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.intent_root(
                root,
                self.prohibitions(
                    "| N1 | SC1 | shame the user | held-out | wording is neutral |\n"
                    "| N2 | SC2 | none | dismissed | nothing applies |\n"
                ),
            )
            self.assert_intent_error(
                root, "disposition must be criterion SCn, judgment, or dismissed"
            )

    def test_intent_rejects_an_exact_duplicate_edge_row(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.intent_root(
                root,
                self.edges(
                    "| E1 | SC1 | empty | dismissed | always non-empty |\n"
                    "| E2 | SC1 | empty | dismissed | always non-empty |\n"
                    "| E3 | SC2 | none | dismissed | static |\n"
                ),
            )
            self.assert_intent_error(root, "repeats an earlier row")

    def test_intent_accepts_same_criterion_and_category_with_different_rulings(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.intent_root(
                root,
                self.edges(
                    "| E1 | SC1 | boundary | dismissed | lower bound is fixed |\n"
                    "| E2 | SC1 | boundary | held-out | the upper bound is inclusive |\n"
                    "| E3 | SC1 | boundary | dismissed | no other bound applies |\n"
                    "| E4 | SC2 | none | dismissed | static |\n"
                ),
            )

            result = check_handoffs.validate_intent(root)

            self.assertEqual(result["edge_coverage"], 4)
            self.assertEqual(result["held_out"], ["E2"])

    def test_intent_rejects_category_none_mixed_with_a_real_category(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.intent_root(
                root,
                self.edges(
                    "| E1 | SC1 | none | dismissed | static |\n"
                    "| E2 | SC1 | empty | dismissed | always non-empty |\n"
                    "| E3 | SC2 | none | dismissed | static |\n"
                ),
            )
            self.assert_intent_error(root, "mixes category none")

    def test_intent_rejects_a_probe_section_without_rows(self) -> None:
        cases = {
            "edge header only": (self.EDGE_HEAD, "Edge coverage has no rows"),
            "prohibition header only": (self.PROHIBITION_HEAD, "Prohibitions has no rows"),
            "edge comment only": (
                "## Edge coverage\n\n<!-- | E1 | SC1 | boundary | held-out | x | -->\n",
                "Edge coverage has no rows",
            ),
            "prohibition comment only": (
                "## Prohibitions\n\n"
                "<!-- | N1 | SC1 | x | judgment | y | -->\n",
                "Prohibitions has no rows",
            ),
        }
        for name, (section, pattern) in cases.items():
            with self.subTest(name), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                self.intent_root(root, section)
                self.assert_intent_error(root, pattern)

    def test_intent_rejects_a_near_miss_probe_heading(self) -> None:
        table = self.EDGE_HEAD + self.VALID_EDGES
        prohibition_table = self.PROHIBITION_HEAD + self.VALID_PROHIBITIONS
        cases = {
            "wrong case": table.replace("## Edge coverage", "## Edge Coverage"),
            "wrong level": table.replace("## Edge coverage", "### Edge coverage"),
            "suffix": prohibition_table.replace(
                "## Prohibitions", "## Prohibitions (draft)"
            ),
        }
        for name, section in cases.items():
            with self.subTest(name), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                self.intent_root(root, section)
                self.assert_intent_error(root, "must be exactly")

    def test_intent_rejects_a_repeated_probe_heading(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            table = self.edges(self.VALID_EDGES)
            self.intent_root(root, table, table)
            self.assert_intent_error(root, "repeats ## Edge coverage")

    def test_intent_ignores_a_probe_heading_inside_a_comment(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.intent_root(
                root, "<!--\n" + self.edges(self.VALID_EDGES) + "\n-->\n"
            )

            result = check_handoffs.validate_intent(root)

            self.assertEqual(result["edge_coverage"], "absent")

    def test_intent_rejects_a_row_missing_its_leading_pipe(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.intent_root(
                root,
                self.edges(
                    "| E1 | SC1 | boundary | held-out | the start date is inclusive |\n"
                    "E2 | SC1 | empty | dismissed | x |\n"
                    "| E3 | SC2 | none | dismissed | static |\n"
                ),
            )
            self.assert_intent_error(root, r"must start with \|")

    def test_intent_rejects_all_alongside_another_prohibition_row(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.intent_root(
                root,
                self.prohibitions(
                    "| N1 | all | none | dismissed | nobody touches it |\n"
                    "| N2 | SC1 | shame the user | judgment | wording is neutral |\n"
                ),
            )
            self.assert_intent_error(root, "criterion all must be the only row")

    def test_intent_rejects_all_whose_must_not_is_not_none(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.intent_root(
                root,
                self.prohibitions(
                    "| N1 | all | shame the user | dismissed | nobody touches it |\n"
                ),
            )
            self.assert_intent_error(root, "criterion all must be the only row")

    def test_intent_rejects_placeholders_in_dismissed_and_criterion_rows(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.intent_root(
                root,
                self.prohibitions(
                    "| N1 | SC1 | <placeholder> | dismissed | nothing applies |\n"
                    "| N2 | SC2 | none | dismissed | nothing applies |\n"
                ),
            )
            self.assert_intent_error(root, "Must not still contains the placeholder")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.intent_root(
                root,
                self.edges(
                    "| E1 | SC1 | boundary | criterion SC2 | <placeholder> |\n"
                    "| E2 | SC2 | none | dismissed | static |\n"
                ),
            )
            self.assert_intent_error(root, "Detail still contains the placeholder")

    def test_intent_parses_backticked_cells(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.intent_root(
                root,
                self.edges(
                    "| `E1` | `SC1` | boundary | held-out | x |\n"
                    "| `E2` | `SC2` | none | dismissed | static |\n"
                ),
            )

            result = check_handoffs.validate_intent(root)

            self.assertEqual(result["edge_coverage"], 2)
            self.assertEqual(result["held_out"], ["E1"])

    # Plan

    HELD_OUT_TABLE = (
        "\n## Held-out checks\n\n"
        "| Edge | Task | Test |\n"
        "|------|------|------|\n"
        "{rows}"
    )

    def plan_root(
        self,
        root: Path,
        *,
        check_rows: str = "| E1 | T001 | tests/test_heldout.py |\n",
        edges: str = "",
        files: str = "src/app.py\n  - tests/test_heldout.py",
        verify: str = "python3 src/app.py && python3 tests/test_heldout.py",
        acceptance: str = (
            "1. The demo command prints hello.\n"
            "2. E1: the start date is inclusive."
        ),
        with_section: bool = True,
    ) -> None:
        self.write_state(root, "plan", "active")
        self.write_intent_criteria(root)
        self.append_intent(root, self.edges(edges or self.VALID_EDGES))
        self.write_plan_coverage(root)
        plan = root / ".project/plan/PLAN.md"
        if with_section:
            plan.write_bytes(
                (
                    plan.read_text(encoding="utf-8")
                    + self.HELD_OUT_TABLE.format(rows=check_rows)
                ).encode("utf-8")
            )
        self.write_coverage_task(
            root, "T001", "- SC1", acceptance=acceptance, verify=verify, files=files
        )
        self.write_coverage_task(
            root, "T002", "- SC2", acceptance="1. The demo test suite is green."
        )

    def test_plan_rejects_a_missing_held_out_checks_section(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.plan_root(root, with_section=False)
            with self.assertRaisesRegex(check_handoffs.HandoffError, "omits held-out E1"):
                check_handoffs.validate_plan(root)

    def test_plan_rejects_a_check_for_a_dismissed_edge(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.plan_root(
                root,
                check_rows=(
                    "| E1 | T001 | tests/test_heldout.py |\n"
                    "| E2 | T001 | tests/test_heldout.py |\n"
                ),
            )
            with self.assertRaisesRegex(check_handoffs.HandoffError, "not held-out"):
                check_handoffs.validate_plan(root)

    def test_plan_rejects_a_test_outside_the_task_files(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.plan_root(root, files="src/app.py")
            with self.assertRaisesRegex(
                check_handoffs.HandoffError, "is not listed in T001 files"
            ):
                check_handoffs.validate_plan(root)

    def test_plan_rejects_a_verify_that_skips_the_held_out_test(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.plan_root(root, verify="python3 src/app.py")
            with self.assertRaisesRegex(
                check_handoffs.HandoffError, "must run held-out test"
            ):
                check_handoffs.validate_plan(root)

    def test_plan_rejects_acceptance_that_omits_the_held_out_edge(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.plan_root(root, acceptance="1. The demo command prints hello.")
            with self.assertRaisesRegex(
                check_handoffs.HandoffError, "must state held-out E1"
            ):
                check_handoffs.validate_plan(root)

    def test_plan_accepts_a_wired_held_out_check(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.plan_root(root)

            result = check_handoffs.validate_plan(root)

            self.assertEqual(result["held_out"], {"E1": "T001"})

    def test_plan_rejects_a_held_out_row_naming_an_unknown_task(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.plan_root(root, check_rows="| E1 | T009 | tests/test_heldout.py |\n")
            with self.assertRaisesRegex(check_handoffs.HandoffError, "names unknown T009"):
                check_handoffs.validate_plan(root)

    def test_plan_rejects_a_test_that_is_a_directory_prefix_of_another_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.plan_root(
                root,
                check_rows="| E1 | T001 | tests/heldout |\n",
                files="src/app.py\n  - tests/heldout\n  - tests/heldout/case.py",
                verify="python3 src/app.py && python3 tests/heldout",
            )
            with self.assertRaisesRegex(check_handoffs.HandoffError, "names a directory"):
                check_handoffs.validate_plan(root)

    def test_plan_rejects_a_test_only_named_in_a_verify_comment(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.plan_root(
                root,
                files="src/app.py\n  - tests/other.py\n  - tests/test_heldout.py",
                verify="python3 -m unittest tests/other.py # tests/test_heldout.py",
            )
            with self.assertRaisesRegex(
                check_handoffs.HandoffError, "must run held-out test"
            ):
                check_handoffs.validate_plan(root)

    def test_plan_rejects_an_edge_id_only_inside_an_acceptance_comment(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.plan_root(
                root,
                acceptance=(
                    "1. The demo command prints hello.\n"
                    "2. The start date is inclusive. <!-- E1 -->"
                ),
            )
            with self.assertRaisesRegex(
                check_handoffs.HandoffError, "must state held-out E1"
            ):
                check_handoffs.validate_plan(root)

    def test_plan_accepts_a_pytest_node_id_in_the_test_cell(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.plan_root(
                root,
                check_rows="| E1 | T001 | tests/test_heldout.py::test_e1 |\n",
                verify="pytest tests/test_heldout.py::test_e1",
            )

            result = check_handoffs.validate_plan(root)

            self.assertEqual(result["held_out"], {"E1": "T001"})

    def test_plan_rejects_a_held_out_edge_assigned_to_a_task_that_does_not_own_it(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.plan_root(root, check_rows="| E1 | T002 | tests/test_app.py |\n")
            with self.assertRaisesRegex(check_handoffs.HandoffError, "does not own"):
                check_handoffs.validate_plan(root)

    # Final

    def final_root(
        self, root: Path, *sections: str, verdict: str = "pass", sc1: str = "met",
        observed: str = "hello",
    ) -> None:
        self.write_state(root, "ship", "active")
        self.write_intent_criteria(root)
        self.append_intent(root, *sections)
        self.write_final_review(root, verdict=verdict, sc1=sc1, observed=observed)

    def sc1_held_out(self) -> str:
        return self.edges(
            "| E1 | SC1 | boundary | held-out | the start date is inclusive |\n"
            "| E2 | SC2 | none | dismissed | static |\n"
        )

    def test_final_rejects_met_without_cited_held_out_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.final_root(root, self.sc1_held_out())
            with self.assertRaisesRegex(
                check_handoffs.HandoffError, "met without cited evidence for E1"
            ):
                check_handoffs.validate_final(root)

    def test_final_accepts_met_when_observed_cites_the_edge(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.final_root(
                root, self.sc1_held_out(), observed="E1 held: the start date is inclusive"
            )

            result = check_handoffs.validate_final(root)

            self.assertEqual(result["verdict"], "pass")

    def test_final_accepts_unverifiable_for_a_tagged_criterion(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.final_root(
                root, self.sc1_held_out(), verdict="blocked", sc1="unverifiable"
            )
            final = root / ".project/review/FINAL.md"
            text = final.read_text(encoding="utf-8")
            head, tail = text.split("### SC2", 1)
            head = head.replace(
                "- **Finding**: none",
                "- **Finding**: The inclusive start date could not be exercised.",
            ).replace(
                "- **Fix direction**: none",
                "- **Fix direction**: Provide a fixture and rerun the held-out test.",
            )
            final.write_bytes((head + "### SC2" + tail).encode("utf-8"))

            result = check_handoffs.validate_final(root)

            self.assertEqual(result["verdict"], "blocked")

    def test_final_requires_a_judgment_prohibition_to_be_cited(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.final_root(
                root,
                self.prohibitions(
                    "| N1 | SC2 | shame the user | judgment | wording is neutral |\n"
                    "| N2 | SC1 | none | dismissed | nothing applies |\n"
                ),
            )
            with self.assertRaisesRegex(check_handoffs.HandoffError, "N1"):
                check_handoffs.validate_final(root)

    def test_final_accepts_untagged_criteria_without_citations(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.final_root(
                root,
                self.edges(
                    "| E1 | SC1 | none | dismissed | static |\n"
                    "| E2 | SC2 | none | dismissed | static |\n"
                ),
                self.prohibitions(
                    "| N1 | all | none | dismissed | nobody touches it |\n"
                ),
            )

            result = check_handoffs.validate_final(root)

            self.assertEqual(result["verdict"], "pass")

    def test_cites_matches_whole_tags_only(self) -> None:
        self.assertFalse(check_handoffs._cites("checked E10 only", "E1"))
        self.assertFalse(check_handoffs._cites("checked SE1 only", "E1"))
        self.assertTrue(check_handoffs._cites("E1: held", "E1"))
        self.assertTrue(check_handoffs._cites("held (E1)", "E1"))

    def test_cites_rejects_ids_inside_paths_and_longer_names(self) -> None:
        for text, tag in (
            ("see tests/E1.py", "E1"),
            ("see E2E/x.py", "E2"),
            ("see x-E1", "E1"),
            ("see E1_a", "E1"),
        ):
            with self.subTest(text=text):
                self.assertFalse(check_handoffs._cites(text, tag))

    def test_cites_accepts_ids_ending_a_sentence_or_followed_by_a_colon(self) -> None:
        for text in ("It held for E1.", "held (E1)", "E1: held"):
            with self.subTest(text=text):
                self.assertTrue(check_handoffs._cites(text, "E1"))


if __name__ == "__main__":
    unittest.main()
