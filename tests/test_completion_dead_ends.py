"""A finished and reviewed build can always complete (#584, #603, #614, #620).

Each test drives the real commands: tasks land through `dispatch_driver.py
round`, reviews pass `check_handoffs.py wave` before they are committed, and
`dispatch_driver.py complete` decides.
"""

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

from scripts import pipeline_state
from tests import test_handoffs
from tests.test_dispatch_driver import PROJECT_ROOT, DispatchDriverCase, dispatch_driver, run_git

HANDOFFS = PROJECT_ROOT / "scripts/check_handoffs.py"
PIPELINE = PROJECT_ROOT / "scripts/pipeline_state.py"
ARCHIVE = PROJECT_ROOT / "scripts/archive_milestone.py"
SC1 = "The demo command prints hello."
SC2 = "The demo test suite is green."
VERSION_TITLE = "Teach the app the fresh version name <v>.<n> and print it"
RULING = "- Withdrawn — 2026-12-11: owner ruling: drop this task\n"


def lose_and_restore_review(root):
    reports = ".project/review/wave-1.cycle1*.md"
    run_git(root, "rm", "--", reports)
    run_git(root, "commit", "-qm", "lose review reports")
    run_git(root, "checkout", "HEAD^", "--", reports)
    run_git(root, "commit", "-qm", "restore review reports")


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
        self.archive()

    def write_final_reviews(self) -> None:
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

    def archive(self) -> None:
        self.write_final_reviews()
        for step in (("prepare", "--slug", "demo"), ("render-manifest",), ("preflight",)):
            result = self.cli(ARCHIVE, *step)
            self.assertEqual(result.returncode, 0, f"{step[0]}: {result.stderr}")

    def assert_refused(self, reason: str) -> str:
        receipt = self.driver(self.root, "complete")
        self.assertEqual(receipt["status"], "blocked", receipt)
        self.assertIn(reason, receipt["blocked"][0]["reason"])
        self.assertEqual(self.state(), "build/active")
        return receipt["blocked"][0]["reason"]

    def follow(self, refusal: str) -> None:
        """Run the command that a refusal names."""
        review = re.search(r"`dispatch_driver.py review --repo \S+ --wave (\d+) --cycle (\d+) ", refusal)
        if review:
            receipt = self.review(self.root, "--wait", "60", wave=int(review[1]), cycle=int(review[2]))
            self.assertEqual(receipt["status"], "pass", receipt)
            return
        command = re.search(r"`(git [^`]+)`", refusal)
        self.assertIsNotNone(command, refusal)
        for part in command[1].split(" && "):
            run_git(self.root, *part.split()[1:])
        self.commit("build: follow the refusal")

    def go_back(self, commit: str) -> None:
        """The project as it was at a commit, without the review records of what came later."""
        run_git(self.root, "reset", "-q", "--hard", commit)
        run_git(self.root, "clean", "-qfd")
        shutil.rmtree(dispatch_driver.records_root(self.root) / "reviews", ignore_errors=True)
        for line in run_git(self.root, "worktree", "list", "--porcelain").stdout.split("\n\n")[1:-1]:
            path, _head, branch = line.splitlines()[:3]
            if branch.startswith("branch refs/heads/gsd-path-verify/"):  # the sidecar of a refused review
                run_git(self.root, "worktree", "remove", "--force", path.split(" ", 1)[1])
                run_git(self.root, "branch", "-qD", branch.split("refs/heads/", 1)[1])

    def withdraw(self, task: str = "T002", ruling: str = RULING) -> None:
        """Withdraw a task as the plan contract says: T001 takes over its criterion."""
        path = self.root / f".project/tasks/{task}-demo.md"
        text = re.sub(r"(?m)^status: \S+$", "status: withdrawn", path.read_text(encoding="utf-8"), count=1)
        path.write_bytes((text.replace("- SC2", "- None", 1).rstrip("\n") + "\n" + ruling).encode("utf-8"))

    def own_both_criteria(self) -> None:
        self.edit(".project/tasks/T001-demo.md", ("- SC1", "- SC1\n- SC2"))
        self.edit(".project/plan/PLAN.md", ("| SC2 | T002 |", "| SC2 | T001 |"))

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

    def land_for_fix_review(self):
        self.fixture(self.root)
        self.edit(".project/plan/PLAN.md", ("Review depth: full", "Review depth: deep"),
                  ("## Config", "## Config\n- fix_review_depth: full"))
        self.commit("plan: allow full fix review")
        self.land()


class CompletionDeadEndTests(CompletionCase):
    def review_repair(self):
        first = self.review(self.root, "--wait", "60", verdict="blocked")
        repair = self.driver(self.root, "fix-tasks", "--wave", "1", "--cycle", "1")
        self.land(2)
        second = self.review(self.root, "--wait", "60", cycle=2)
        self.assertEqual((second["status"], list(second["lenses"])), ("pass", ["canonical"]), second)
        lose_and_restore_review(self.root)
        return first, repair

    def test_restored_review_keeps_its_repair(self):
        self.fixture(self.root)
        self.land()
        self.review_repair()
        retry = self.driver(self.root, "fix-tasks", "--wave", "1", "--cycle", "1")
        self.assertEqual((retry["status"], [r["task"] for r in retry["existing"]]), ("exists", ["T003"]))
        self.assert_completes([2])

    def test_full_review_can_pass_after_deep_fix_and_archive(self):
        self.land_for_fix_review()
        first, repair = self.review_repair()
        self.assertEqual((first["status"], set(first["lenses"])), ("blocked", {"contract", "adversarial"}), first)
        self.assertEqual(dispatch_driver.review_findings.compute(self.root, ".project", 1, 2)["depth"], "full")
        self.pass_gate(".project/review/wave-1.cycle2.md")
        lenses = [f".project/review/wave-1.cycle1.{lens}.md" for lens in first["lenses"]]
        for missing in (*lenses, repair["created"][0]["path"], ".project/plan/PLAN.md"):
            with self.subTest(missing=missing):
                if missing.endswith("PLAN.md"):
                    self.edit(missing, ("- fix_review_depth: full\n", ""))
                else:
                    (self.root / missing).unlink()
                findings = dispatch_driver.review_findings.compute(self.root, ".project", 1, 2)
                self.assertEqual(findings["lens_verdicts"], {"contract": None, "adversarial": None})
                self.assertIn("requires contract and adversarial", self.gate(".project/review/wave-1.cycle2.md").stderr)
                run_git(self.root, "restore", "--", missing)
        states = dispatch_driver.latest_states(dispatch_driver.records_root(self.root) / "reviews")
        brief = next(Path(s["_path"]).with_name("brief.md") for s in states if s["cycle"] == 2)
        self.assertTrue(all(Path(lens).name in brief.read_text(encoding="utf-8") for lens in lenses))
        panel = self.panel(self.root, "--cycle", "2")
        self.assertEqual((panel["depth"], panel["status"]), ("full", "off"), panel)
        self.assert_completes([2])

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
        # Issue #614: cycle 1 reviewed T002 before the owner withdrew it. T002 had
        # landed, so the next cycle says what is in the code now.
        self.fixture(self.root)
        self.own_both_criteria()
        self.edit(".project/tasks/T002-demo.md", ("- SC2", "- None"))
        self.commit("plan: T001 owns both criteria")
        self.land()
        self.pass_gate(self.write_review(1, verdict="blocked"))
        self.commit("build: record wave 1 cycle 1 review")
        self.withdraw()
        self.commit("build: withdraw T002")
        self.pass_gate(self.write_review(2))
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
        self.commit("build: review work that does not exist")
        self.follow(self.assert_refused("Wave 2 has only withdrawn tasks that never landed"))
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
