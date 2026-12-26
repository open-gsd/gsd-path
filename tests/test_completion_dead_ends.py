"""A finished and reviewed build can always complete (#584, #603, #614, #620).

Each test drives the real commands: tasks land through `dispatch_driver.py
round`, reviews pass `check_handoffs.py wave` before they are committed, and
`dispatch_driver.py complete` decides.
"""

import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

from scripts import archive_milestone, discussion_validate, pipeline_state
from tests import test_handoffs
from tests.test_dispatch_driver import PROJECT_ROOT, DispatchDriverCase, run_git

HANDOFFS = PROJECT_ROOT / "scripts/check_handoffs.py"
PIPELINE = PROJECT_ROOT / "scripts/pipeline_state.py"
ARCHIVE = PROJECT_ROOT / "scripts/archive_milestone.py"
SC1 = "The demo command prints hello."
SC2 = "The demo test suite is green."
VERSION_TITLE = "Teach the app the fresh version name <v>.<n> and print it"
RULING = "- Withdrawn — 2026-12-11: owner ruling: drop this task\n"


class CompletionCase(DispatchDriverCase):
    def fixture(self, root: Path, **options) -> str:
        """The driver fixture, with the synthesis that an archive needs."""
        synthesis = root / ".project/research/SYNTHESIS.md"
        synthesis.parent.mkdir(parents=True)
        synthesis.write_bytes(b"# Synthesis\n")
        return super().fixture(root, **options)

    def edit(self, relative: str, *changes: tuple) -> Path:
        path = self.root / relative
        text = path.read_text(encoding="utf-8")
        for old, new in changes:
            self.assertIn(old, text)
            text = text.replace(old, new, 1)
        path.write_bytes(text.encode("utf-8"))
        return path

    def commit(self, subject: str) -> None:
        run_git(self.root, "add", "-A")
        run_git(self.root, "commit", "-qm", subject)

    def cli(self, script: Path, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-B", str(script), *args, "--repo", str(self.root)],
            capture_output=True, encoding="utf-8", errors="replace",
        )

    def state(self) -> str:
        state, _, _ = pipeline_state.load_state(self.root)
        return f"{state.phase}/{state.status}"

    def title(self, task: str) -> str:
        text = (self.root / f".project/tasks/{task}-demo.md").read_text(encoding="utf-8")
        return re.search(r"(?m)^title: (.+)$", text).group(1)

    def write_review(self, cycle: int, tasks: tuple = ("T001", "T002"), *, wave: int = 1,
                     verdict: str = "pass", criteria: tuple = (("SC1", SC1), ("SC2", SC2))) -> str:
        """Write one wave review file. A blocked review fails its last task."""
        lines = [f"# Review — wave {wave}, cycle {cycle}", "", f"Wave verdict: {verdict}", f"Cycle: {cycle}",
                 "Depth: full", f"Tasks reviewed: {len(tasks)}", ""]
        accepted = {"T001": SC1, "T002": SC2}
        for task in tasks:
            failed = verdict == "blocked" and task == tasks[-1]
            lines += [f"## {task} — {self.title(task)}: {'fail' if failed else 'pass'}", "",
                      f"- {'❌' if failed else '✅'} {accepted[task]} — recorded Verify output", ""]
        lines += ["## Intent coverage", ""]
        for name, text in criteria:
            lines += [f"### {name} — {text}: pass", "- ✅ recorded Verify output", ""]
        relative = f".project/review/wave-{wave}.cycle{cycle}.md"
        (self.root / relative).parent.mkdir(exist_ok=True)
        (self.root / relative).write_bytes("\n".join(lines).encode("utf-8"))
        return relative

    def gate(self, relative: str) -> subprocess.CompletedProcess:
        return self.cli(HANDOFFS, "wave", "--review", relative)

    def pass_gate(self, relative: str) -> None:
        result = self.gate(relative)
        self.assertEqual(result.returncode, 0, result.stderr)

    def land(self, *waves: int) -> None:
        for wave in waves or (1,):
            receipt = self.round(self.root, "--wait", "60", wave=wave)
            self.assertEqual(receipt["status"], "done", receipt)

    def assert_completes(self, cycles: list) -> None:
        """Completion passes, and so does each archive step that reads the reviews again."""
        receipt = self.driver(self.root, "complete")
        self.assertEqual(receipt["status"], "done", receipt)
        self.assertEqual(receipt["review_cycles"], cycles)
        self.assertEqual(self.state(), "ship/active")
        head = self.head(self.root)
        final = f"# Final Review — demo\n\nReviewed HEAD: {head}\nOverall verdict: pass\n\n## Success criteria\n"
        for name, text in (("SC1", SC1), ("SC2", SC2)):
            final += (f"\n### {name} — {text}\n\n- **Verdict**: met\n- **Check**: `python3 -m unittest`\n"
                      "- **Observed**: focused tests passed\n- **Reference**: tests\n- **Finding**: none\n"
                      "- **Fix direction**: none\n")
        gap = (f"# Gap Review — 1: project Verify command\n\nReviewed HEAD: {head}\nGap verdict: pass\n"
               "Risk: project Verify command\nWaves checked: 1\n\n## Checked evidence\n\n"
               "- **Check**: `python3 -m unittest`\n- **Observed**: project verification passed.\n"
               "- **Reference**: `tests/test_app.py`\n\n## Finding\n\n"
               "- **Found**: The project Verify command passed at the reviewed HEAD.\n- **Fix direction**: none\n")
        for name, text in (("FINAL.md", final), ("final-gap-1.md", gap)):
            (self.root / ".project/review" / name).write_bytes(text.encode("utf-8"))
        for step in (("prepare", "--slug", "demo"), ("render-manifest",), ("preflight",)):
            result = self.cli(ARCHIVE, *step)
            self.assertEqual(result.returncode, 0, f"{step[0]}: {result.stderr}")

    def assert_refused(self, reason: str) -> None:
        receipt = self.driver(self.root, "complete")
        self.assertEqual(receipt["status"], "blocked", receipt)
        self.assertIn(reason, receipt["blocked"][0]["reason"])
        self.assertEqual(self.state(), "build/active")

    def withdraw(self, task: str = "T002", ruling: str = RULING) -> None:
        """Withdraw a task as the plan contract says: T001 takes over its criterion."""
        path = self.root / f".project/tasks/{task}-demo.md"
        text = re.sub(r"(?m)^status: \S+$", "status: withdrawn", path.read_text(encoding="utf-8"), count=1)
        path.write_bytes((text.replace("- SC2", "- None", 1).rstrip("\n") + "\n" + ruling).encode("utf-8"))

    def own_both_criteria(self) -> None:
        self.edit(".project/tasks/T001-demo.md", ("- SC1", "- SC1\n- SC2"))
        self.edit(".project/plan/PLAN.md", ("| SC2 | T002 |", "| SC2 | T001 |"))


class CompletionDeadEndTests(CompletionCase):
    def test_landed_title_with_angle_bracket_text_completes(self) -> None:
        # Issue #603: the title of a landed task cannot change any more.
        self.fixture(self.root)
        self.edit(".project/tasks/T001-demo.md", ("title: Demo task T001", f"title: {VERSION_TITLE}"))
        self.commit("plan: title an older plan gate accepted")
        self.land()
        self.pass_gate(self.write_review(1))
        self.commit("build: record wave 1 cycle 1 review")
        self.assert_completes([1])

    def test_withdrawn_task_beside_a_live_task_completes(self) -> None:
        # Issue #614: one review file must pass both the wave gate and completion.
        self.fixture(self.root)
        self.own_both_criteria()
        self.withdraw()
        self.commit("plan: withdraw T002")
        self.land()
        self.pass_gate(self.write_review(1, ("T001",)))
        self.commit("build: record wave 1 cycle 1 review")
        self.assert_completes([1])

    def test_earlier_review_of_a_task_withdrawn_later_completes(self) -> None:
        # Issue #614: cycle 1 reviewed T002 before the owner withdrew it.
        self.fixture(self.root)
        self.own_both_criteria()
        self.edit(".project/tasks/T002-demo.md", ("- SC2", "- None"))
        self.commit("plan: T001 owns both criteria")
        self.land()
        self.pass_gate(self.write_review(1, verdict="blocked"))
        self.commit("build: record wave 1 cycle 1 review")
        self.withdraw()
        self.commit("build: withdraw T002")
        self.pass_gate(self.write_review(2, ("T001",)))
        self.commit("build: record wave 1 cycle 2 review")
        self.assert_completes([2])

    def test_wave_of_only_withdrawn_tasks_completes(self) -> None:
        # Issue #614: such a wave has no work, so no review of it can exist.
        self.fixture(self.root, wave_t002=2)
        self.own_both_criteria()
        self.withdraw()
        self.commit("plan: withdraw T002")
        self.land()
        self.pass_gate(self.write_review(1, ("T001",)))
        self.commit("build: record wave 1 cycle 1 review")
        self.assertEqual(self.gate(self.write_review(1, ("T002",), wave=2, criteria=())).returncode, 1)
        (self.root / ".project/review/wave-2.cycle1.md").unlink()
        self.assert_completes([1])

    def test_superseded_review_with_tasks_out_of_order_completes(self) -> None:
        # Issue #620: a review file cannot be edited; the next cycle corrects it.
        self.fixture(self.root)
        self.land()
        self.assertIn("in task id order", self.gate(self.write_review(1, ("T002", "T001"))).stderr)
        self.commit("build: record wave 1 cycle 1 review")
        self.pass_gate(self.write_review(2))
        self.commit("build: record wave 1 cycle 2 review")
        self.assert_completes([2])

    def test_new_cycle_the_driver_asks_for_after_a_pass_completes(self) -> None:
        # The driver answers changed inputs after a pass with "run a new cycle".
        self.fixture(self.root)
        self.land()
        self.assertEqual(self.review(self.root, "--wait", "60")["status"], "pass")
        run_git(self.root, "commit", "--allow-empty", "-qm", "unrelated checkpoint")
        again = self.review(self.root, "--wait", "60")
        self.assertIn("run a new cycle", again["blocked"][0]["reason"])
        self.assertEqual(self.review(self.root, "--wait", "60", cycle=2)["status"], "pass")
        self.assert_completes([2])


class CompletionStillRefusesTests(CompletionCase):
    """The real faults that no later gate would catch."""

    def test_review_faults(self) -> None:
        both = ("T001", "T002")
        blocked_then_pass = ((1, both, "blocked"), (2, both, "pass"))
        order = "tasks and titles do not match its wave task files in order"
        cases = (
            ("unreviewed live task", ((1, both, "blocked"), (2, ("T001",), "pass")), (), order),
            ("missing cycle", ((2, both, "pass"),), (), "review cycles for wave 1 are not contiguous"),
            ("blocked last cycle", ((1, both, "pass"), (2, both, "blocked")), (), "wave 1 is still unfinished"),
            ("edited task", blocked_then_pass, ("1", "## T001 —", "## T009 —"), f"wave-1.cycle1.md {order}"),
            ("edited cycle", blocked_then_pass, ("1", "Cycle: 1", "Cycle: 2"), "Cycle field does not match"),
            ("edited evidence", blocked_then_pass, ("1", "- ❌ ", "- "), "lacks non-placeholder evidence"),
            ("edited verdict", blocked_then_pass, ("2", "T002: pass", "T002: fail"), "lacks non-placeholder evidence"),
        )
        self.fixture(self.root)
        self.land()
        for name, cycles, change, reason in cases:
            with self.subTest(name):
                for old in (self.root / ".project/review").glob("wave-*"):
                    old.unlink()
                last = [self.write_review(cycle, tasks, verdict=verdict) for cycle, tasks, verdict in cycles][-1]
                if change:
                    cycle, before, after = change
                    self.edit(f".project/review/wave-1.cycle{cycle}.md", (before, after))
                self.commit(name)
                self.assert_refused(reason)
                if name in ("unreviewed live task", "missing cycle", "edited verdict"):
                    self.assertEqual(self.gate(last).returncode, 1)
                if name == "blocked last cycle":
                    with self.assertRaisesRegex(archive_milestone.ArchiveError, "wave 1 did not pass"):
                        discussion_validate.review_cycle_counts(self.root / ".project")

    def test_unreviewed_live_wave_beside_a_withdrawn_task(self) -> None:
        self.fixture(self.root)
        self.own_both_criteria()
        self.withdraw()
        self.commit("plan: withdraw T002")
        self.land()
        self.assert_refused("review cycle waves do not match PLAN.md")

    def test_withdrawal_without_the_words_of_the_owner(self) -> None:
        for wave in (1, 2):
            with self.subTest(wave=wave), tempfile.TemporaryDirectory() as directory:
                self.root = Path(directory).resolve() / "repo"
                self.root.mkdir()
                self.fixture(self.root, wave_t002=wave)
                self.own_both_criteria()
                self.edit(".project/tasks/T002-demo.md", ("- SC2", "- None"))
                self.commit("plan: T001 owns both criteria")
                self.land()
                self.write_review(1, ("T001",))
                self.withdraw(ruling="- dropped by the orchestrator\n")
                self.commit("build: withdraw T002 without a ruling")
                if wave == 1:
                    self.assertIn("withdrawn without an owner citation",
                                  self.gate(".project/review/wave-1.cycle1.md").stderr)
                self.assert_refused("T002 is withdrawn without an owner citation")

    def test_unfilled_template_title(self) -> None:
        change = ("title: Demo task T001", "title: <imperative, specific>")
        self.fixture(self.root)
        self.edit(".project/tasks/T001-demo.md", change)
        self.commit("plan: title an older plan gate accepted")
        refused = self.round(self.root, "--wait", "60")
        self.assertIn("T001 title still contains the placeholder <imperative, specific>", json.dumps(refused))
        self.edit(".project/tasks/T001-demo.md", change[::-1])
        self.commit("plan: correct the title")
        self.land()
        self.edit(".project/tasks/T001-demo.md", change)
        self.write_review(1)
        self.commit("build: record wave 1 cycle 1 review")
        self.assert_refused("T001: done but no landing commit proves it")
        with self.assertRaisesRegex(archive_milestone.ArchiveError, "T001-demo.md has an incomplete title"):
            discussion_validate.review_cycle_counts(self.root / ".project")


class PlanGateTitleTests(CompletionCase):
    """Issue #603: refuse a bad title while it can still be corrected."""

    def plan(self, title: str, state: tuple = ("plan", "active"), status: str = "pending") -> str:
        self.edit(".project/tasks/T001-demo.md", (self.title("T001"), title))
        task = self.root / ".project/tasks/T001-demo.md"
        task.write_bytes(re.sub(r"(?m)^status: \S+$", f"status: {status}", task.read_text(encoding="utf-8"),
                                count=1).encode("utf-8"))
        test_handoffs.HandoffValidationTests().write_state(self.root, *state)
        result = self.cli(HANDOFFS, "plan")
        self.assertEqual(result.returncode, 1 if result.stderr else 0, result.stderr)
        return result.stderr

    def test_title_is_checked_before_the_landing_only(self) -> None:
        self.fixture(self.root)
        self.assertIn("T001 title still contains the placeholder <v>", self.plan(VERSION_TITLE))
        self.assertEqual(self.plan("Teach the app the fresh version name `<v>.<n>` and print it"), "")
        # A plan that an older version approved keeps running, and a landed title cannot change.
        self.assertEqual(self.plan(VERSION_TITLE, ("build", "active")), "")
        self.assertEqual(self.plan(VERSION_TITLE, ("plan", "active"), "done"), "")
        self.assertIn("T001 title still contains the placeholder", self.plan("<imperative, specific>"))


class CompletionAfterPlanRepairTests(CompletionCase):
    """Issue #584: a build recovery sets cycle 1 aside and the new review is cycle 2."""

    def pipeline(self, *args: str) -> dict:
        result = self.cli(PIPELINE, *args)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def move(self, phase: str, status: str, event: str) -> None:
        state = self.pipeline("validate")["state"]
        self.pipeline("transition", "--expect-phase", state["phase"], "--expect-status", state["status"],
                      "--expect-branch", state["branch"], "--expect-archive", "null",
                      "--set-phase", phase, "--set-status", status, "--event", event)

    def repair(self) -> Path:
        """Land and pass wave 1, repair the plan so its review is stale, and resume the build."""
        self.fixture(self.root)
        self.land()
        self.pass_gate(self.write_review(1))
        self.commit("build: record wave 1 cycle 1 review")
        self.move("build", "blocked", "plan defect requires repair")
        self.commit("build: checkpoint blocked build")
        base = self.head(self.root)
        self.move("plan", "active", "build plan repair requested")
        backup = Path(self.pipeline("prepare-build-recovery")["path"])
        self.edit(".project/plan/PLAN.md", ("- review_panel: off", "- review_panel: off\n- finding_skeptics: off"))
        approved = self.pipeline("approve", "--kind", "plan", "--expected-head", base)
        self.assertEqual([item["wave"] for item in approved["recovery_reviews"]["review_again"]], [1])
        self.move("build", "active", "build started")
        self.commit("build: start repaired milestone")
        return backup

    def test_re_review_numbered_after_the_set_aside_cycle_completes(self) -> None:
        self.repair()
        self.pass_gate(self.write_review(2))
        self.commit("build: record wave 1 cycle 2 review")
        self.assert_completes([2])

    def test_set_aside_cycle_copied_back_completes(self) -> None:
        backup = self.repair()
        self.pass_gate(self.write_review(2))
        (self.root / ".project/review/wave-1.cycle1.md").write_bytes((backup / "wave-1.cycle1.md").read_bytes())
        self.commit("build: record wave 1 cycle 2 review")
        self.assert_completes([2])

    def test_edited_or_missing_set_aside_cycle_is_refused(self) -> None:
        kept = self.repair() / "wave-1.cycle1.md"
        self.pass_gate(self.write_review(2))
        original = kept.read_bytes()
        kept.write_bytes(original + b"One more line.\n")
        self.assertIn("not contiguous", self.gate(".project/review/wave-1.cycle2.md").stderr)
        self.commit("build: record wave 1 cycle 2 review")
        self.assert_refused("review cycles for wave 1 are not contiguous")
        kept.unlink()
        self.commit("delete the set-aside review")
        self.assert_refused("review cycles for wave 1 are not contiguous")
        kept.write_bytes(original)
        self.commit("restore the set-aside review")
        self.assert_completes([2])

    def test_re_review_numbered_from_one_completes(self) -> None:
        self.repair()
        self.pass_gate(self.write_review(1))
        self.commit("build: record wave 1 cycle 1 review")
        self.assert_completes([1])
