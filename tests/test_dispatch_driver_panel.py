"""Dispatch driver: review panels and recovery after a review."""
import argparse
import json
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from scripts import dispatch_driver
from tests.test_completion_dead_ends import lose_and_restore_review
from tests.test_pipeline_state import run_git
from tests.test_dispatch_driver import BASH, PROJECT_ROOT, DispatchDriverCase


class DispatchDriverPanelTests(DispatchDriverCase):
    def panel_options(self) -> argparse.Namespace:
        return argparse.Namespace(project_dir=".project", wave=1, cycle=1, wait=60,
                                  advertised="gpt-6-astra,claude-opus", parent_slug="gemini-pro",
                                  child_command=f"{sys.executable} {self.root / 'fake_panelist.py'} {{model}}",
                                  role_brief=PROJECT_ROOT / "skills/gsd-path-build/references/reviewer.md",
                                  template=PROJECT_ROOT / "skills/gsd-path-build/templates/wave-panel.md",
                                  child_timeout=None)

    def test_panel_resumes_missing_family_and_pending_cleanup(self) -> None:
        root = self.root
        self.fixture(root)
        self.set_panel(root, "gpt,claude")
        self.assertEqual(self.round(root, "--wait", "60")["status"], "done")
        self.assertEqual(self.review(root, "--wait", "60")["status"], "pass")
        options = self.panel_options()
        with self.holding_wrappers(), \
                mock.patch.object(dispatch_driver.isolation, "retire",
                                  side_effect=dispatch_driver.isolation.IsolationError("cleanup failed")):
            panel = dispatch_driver.Panel(root, options)
            receipt = panel.run()
        self.assertEqual(receipt["status"], "blocked", receipt)
        self.assertEqual({item["helper"] for item in receipt["blocked"]}, {"isolation.py retire"})
        self.assertNotIn("merge", receipt)
        roster = dispatch_driver.load_state(panel.root / "wave-1-cycle-1/roster.json")
        self.assertEqual(set(roster["families"]), {"gpt", "claude"})
        state = panel.states()["gpt"]
        dispatch_driver.isolation.retire(root, Path(state["worktree"]), state["branch"], False)
        shutil.rmtree(panel.root / state["task_id"])
        (root / state["relative"]).unlink()
        receipt = self.panel(root, "--wait", "60", advertised="claude-opus")
        self.assertEqual(receipt["status"], "pass", receipt)
        self.assertEqual(set(receipt["families"]), {"gpt", "claude"})
        self.assertFalse(any(item.get("cleanup_pending") for item in panel.states().values()))
        self.assertEqual(self.branches(root), ["gsd-path/M001"])

    def test_blocked_review_panel_does_not_checkpoint(self) -> None:
        for mode, advertised in (("gpt", "gpt-6-astra,claude-opus"), ("detected", "claude-opus")):
            with self.subTest(mode=mode):
                root = self.root / mode
                root.mkdir()
                self.fixture(root)
                self.set_panel(root, mode)
                self.assertEqual(self.round(root, "--wait", "60")["status"], "done")
                self.assertEqual(self.review(root, "--wait", "60", verdict="blocked")["status"], "blocked")
                head = self.head(root)
                receipt = self.panel(root, "--wait", "60", advertised=advertised)
                self.assertEqual(receipt["review_verdict"], "blocked", receipt)
                self.assertIsNone(receipt["checkpoint"])
                self.assertEqual(self.head(root), head)
                artifact = root / (receipt.get("panel") or ".project/review/wave-1.cycle1.panel.skipped.json")
                before = artifact.read_bytes()
                again = self.panel(root, "--wait", "60", advertised=advertised)
                self.assertEqual(again["status"], receipt["status"], again)
                self.assertEqual(again["review_verdict"], "blocked", again)
                self.assertIsNone(again["checkpoint"])
                self.assertEqual(artifact.read_bytes(), before)
                self.assertEqual(self.head(root), head)

    def test_review_blocks_on_a_wave_name_that_the_pinned_runtime_refuses(self) -> None:
        # Another version: its rule also refuses a name that the installed rule accepts.
        runtime = self.root / "pinned-runtime"
        shutil.copytree(PROJECT_ROOT / "scripts", runtime, ignore=shutil.ignore_patterns("__pycache__", "dev"))
        archive = runtime / "archive_milestone.py"
        source = archive.read_text(encoding="utf-8")
        rule = "def canonical_wave_files(reviews: Path) -> Sequence[WaveArtifact]:\n"
        self.assertEqual(source.count(rule), 1)
        archive.write_bytes(source.replace(
            rule, rule + '    if (reviews / "pinned-only.md").exists():\n'
                         '        raise ArchiveError("pinned version refuses pinned-only.md")\n').encode("utf-8"))
        for name, reason in (("pinned-only.md", "pinned version refuses pinned-only.md"),
                             ("wave-1.cycle1.notes.md", "canonical wave artifacts must be real")):
            with self.subTest(name=name):
                root = self.root / name
                root.mkdir()
                self.fixture(root)
                self.assertEqual(self.round(root, "--wait", "60")["status"], "done")
                (root / ".gsd-path").mkdir()
                (root / ".gsd-path/runtime.json").write_text("{}", encoding="utf-8")
                (root / ".gsd-path/status_runtime.py").write_text(f"print({str(runtime)!r})\n", encoding="utf-8")
                (root / ".project/review").mkdir(exist_ok=True)
                (root / ".project/review" / name).write_text("note\n", encoding="utf-8")
                run_git(root, "add", "-f", ".gsd-path", ".project/review")
                run_git(root, "commit", "-qm", "fixture: pinned runtime")

                receipt = self.review(root, "--wait", "60")

                self.assertEqual(receipt["status"], "blocked", receipt)
                self.assertIn(reason, receipt["blocked"][-1]["reason"])
                self.assertEqual(receipt["blocked"][-1]["helper"], "check_handoffs.py wave")
                states = dispatch_driver.latest_states(dispatch_driver.records_root(root) / "reviews")
                self.assertEqual([state["outcome"] for state in states], ["blocked"])
                self.assertFalse((root / ".project/review/wave-1.cycle1.md").exists())

    def collected_panel(self) -> list:
        """Two collected families and a passed review; return the family paths in review/."""
        self.fixture(self.root)
        self.set_panel(self.root, "gpt,claude")
        self.assertEqual(self.round(self.root, "--wait", "60")["status"], "done")
        self.assertEqual(self.review(self.root, "--wait", "60")["status"], "pass")
        return [self.root / f".project/review/wave-1.cycle1.panel.{family}.md" for family in ("claude", "gpt")]

    def assert_panel_lands(self, families: list) -> None:
        receipt = self.panel(self.root, "--wait", "60")
        self.assertEqual(receipt["status"], "pass", receipt)
        self.assertEqual(set(receipt["families"]), {"gpt", "claude"})
        merged = run_git(self.root, "show", f"HEAD:{receipt['panel']}").stdout
        self.assertIn("Family: gpt", merged)
        self.assertIn("Family: claude", merged)
        self.assertEqual([path.exists() for path in families], [False, False])
        self.assertEqual(run_git(self.root, "status", "--porcelain").stdout, "")

    def test_panel_reruns_after_a_failed_checkpoint(self) -> None:
        families = self.collected_panel()
        head = self.head(self.root)
        with self.holding_wrappers(), \
                mock.patch.object(dispatch_driver.isolation, "checkpoint",
                                  side_effect=dispatch_driver.isolation.IsolationError("commit failed")):
            failed = dispatch_driver.Panel(self.root, self.panel_options()).run()
        self.assertEqual((failed["status"], failed["blocked"][-1]["reason"]), ("blocked", "commit failed"), failed)
        self.assertEqual(self.head(self.root), head)
        self.assert_panel_lands(families)

    def test_panel_reruns_after_a_partial_family_delete(self) -> None:
        families = self.collected_panel()
        unlink, removed = Path.unlink, []

        def fail_second(path: Path, *args, **kwargs) -> None:
            if path in families:
                if removed:
                    raise PermissionError("file is in use")
                removed.append(path)
            unlink(path, *args, **kwargs)

        with self.holding_wrappers(), mock.patch.object(Path, "unlink", fail_second):
            failed = dispatch_driver.Panel(self.root, self.panel_options()).run()
        self.assertEqual(failed["status"], "blocked", failed)
        self.assertIn("file is in use", failed["blocked"][-1]["reason"])
        self.assertEqual(sum(path.exists() for path in families), 1)
        self.assert_panel_lands(families)

    def test_panel_rerun_refuses_a_changed_or_missing_family_review(self) -> None:
        families = self.collected_panel()
        with self.holding_wrappers(), \
                mock.patch.object(dispatch_driver.isolation, "checkpoint",
                                  side_effect=dispatch_driver.isolation.IsolationError("commit failed")):
            panel = dispatch_driver.Panel(self.root, self.panel_options())
            self.assertEqual(panel.run()["status"], "blocked")
        head = self.head(self.root)
        merged = self.root / ".project/review/wave-1.cycle1.panel.md"
        before = merged.read_bytes()
        saved = Path(panel.states()["gpt"]["_path"]).with_name(families[1].name)
        original = saved.read_bytes()

        def refused(path: Path) -> None:
            receipt = self.panel(self.root, "--wait", "60")
            self.assertEqual(receipt["status"], "blocked", receipt)
            self.assertEqual(receipt["blocked"][-1]["reason"], "collected panel review is missing or changed")
            self.assertEqual(receipt["blocked"][-1]["path"], str(path))
            self.assertEqual(merged.read_bytes(), before)
            self.assertEqual(self.head(self.root), head)

        families[1].write_bytes(original + b"old review\n")  # a valid saved copy does not hide it
        refused(families[1])
        families[1].unlink()
        saved.write_bytes(original + b"old review\n")
        refused(saved)
        saved.unlink()
        refused(saved)
        saved.write_bytes(original)
        self.assert_panel_lands(families)

    def test_fix_tasks_preserves_verify_lines_and_skips_carried_batches(self) -> None:
        root = self.root
        self.fixture(root)
        task = next((root / ".project/tasks").glob("T001-*.md"))
        task.write_bytes(task.read_text(encoding="utf-8").replace("python3 src/app.py", "python3 src/app.py # check A").encode("utf-8"))
        run_git(root, "commit", "-qam", "fixture: trailing verify comment")
        self.assertEqual(self.round(root, "--wait", "60")["status"], "done")
        self.assertEqual(self.review(root, "--wait", "60", verdict="blocked")["status"], "blocked")
        findings = dispatch_driver.review_findings.compute(root, ".project", 1, 1)
        for group in findings["groups"]:
            group["tasks"] = ["T001", "T002"]
        findings["fix_batches"][0]["files"] = ["src/app.py", "tests/test_app.py"]
        options = argparse.Namespace(project_dir=".project", wave=1, cycle=1)
        with mock.patch.object(dispatch_driver.review_findings, "compute", return_value=findings):
            receipt = dispatch_driver.fix_tasks(root, options)
        self.assertEqual(receipt["status"], "created", receipt)
        command = dispatch_driver._common.task_verify_command((root / receipt["created"][0]["path"]).read_text(encoding="utf-8"))
        texts = dispatch_driver.contracts._task_texts(root, ".project")
        self.assertEqual(command.splitlines(), ["set -e", *[line for source in ("T001", "T002") for line in
            ("(", dispatch_driver._common.task_verify_command(texts[source]), ")")]])
        # A source Verify ending in `exit 0` ends only its own subshell; the next one still runs.
        probe = subprocess.run([BASH, "-c", "set -e\n(\ntrue; exit 0\n)\n(\nexit 7\n)"], capture_output=True)
        self.assertEqual(probe.returncode, 7)
        (root / "tests/test_app.py").write_bytes("raise SystemExit(7)\n".encode("utf-8"))
        result = subprocess.run([BASH, "-c", command], cwd=root, capture_output=True, encoding="utf-8", errors="replace")
        self.assertEqual(result.returncode, 7, result)
        options.cycle = 2
        plan = (root / ".project/plan/PLAN.md").read_bytes()
        with mock.patch.object(dispatch_driver.review_findings, "compute", return_value=findings):
            carried = dispatch_driver.fix_tasks(root, options)
        self.assertEqual(carried["status"], "none", carried)
        self.assertEqual(carried["carried"], findings["fix_batches"])
        self.assertEqual(carried["created"], [])
        self.assertEqual((root / ".project/plan/PLAN.md").read_bytes(), plan)

    def test_fix_tasks_repairs_a_finding_that_repeats_after_its_fix_landed(self) -> None:
        root = self.root
        self.fixture(root)
        self.assertEqual(self.round(root, "--wait", "60")["status"], "done")
        self.assertEqual(self.review(root, "--wait", "60", verdict="blocked")["status"], "blocked")
        first = self.driver(root, "fix-tasks", "--wave", "1", "--cycle", "1")
        self.assertEqual([item["task"] for item in first["created"]], ["T003"], first)
        self.assertEqual(self.round(root, "--wait", "60", wave=2)["status"], "done")
        self.assertEqual(self.review(root, "--wait", "60", verdict="blocked", cycle=2)["status"], "blocked")
        repeat = self.driver(root, "fix-tasks", "--wave", "1", "--cycle", "2")
        self.assertEqual(repeat["status"], "created", repeat)
        self.assertEqual(repeat["carried"], [])
        self.assertEqual([(item["task"], item["wave"]) for item in repeat["created"]], [("T004", 3)])
        # The repeat builds on the landed repair T003, so repair-evidence can link the two.
        self.assertEqual(repeat["created"][0]["deps"], ["T001", "T003"])
        self.assertEqual(dispatch_driver.isolation.task_frontmatter(
            (root / repeat["created"][0]["path"]).read_text(encoding="utf-8"))[0]["deps"], ["T001", "T003"])
        self.assertEqual(dispatch_driver.build_state.ready(str(root))["repair_for_wave"], 1)


class DispatchDriverRecoveryTests(DispatchDriverCase):
    def state_cli(self, root: Path, *args: str) -> dict:
        completed = subprocess.run(
            [sys.executable, "-B", str(PROJECT_ROOT / "scripts/pipeline_state.py"), *args, "--repo", str(root)],
            capture_output=True, encoding="utf-8", errors="replace")
        self.assertEqual(completed.returncode, 0, completed.stderr)
        return json.loads(completed.stdout)

    def move(self, root: Path, phase: str, status: str, event: str) -> dict:
        current = self.state_cli(root, "validate")["state"]
        return self.state_cli(
            root, "transition", "--expect-phase", current["phase"], "--expect-status", current["status"],
            "--expect-branch", current["branch"], "--expect-archive", "null",
            "--set-phase", phase, "--set-status", status, "--event", event)

    def test_deep_fix_depth_after_recovery(self):
        self.test_fix_tasks_after_recovery_ignores_repairs_of_the_replaced_review(deep=True)

    def test_fix_tasks_after_recovery_ignores_repairs_of_the_replaced_review(self, deep=False) -> None:
        root = self.root
        self.fixture(root)
        if deep:
            plan = root / ".project/plan/PLAN.md"
            plan.write_text(plan.read_text(encoding="utf-8").replace("Review depth: full", "Review depth: deep")
                            .replace("## Config", "## Config\n- fix_review_depth: full"), encoding="utf-8")
            run_git(root, "commit", "-qam", "plan: allow full fix review")
        self.assertEqual(self.round(root, "--wait", "60")["status"], "done")
        self.assertEqual(self.review(root, "--wait", "60", verdict="blocked")["status"], "blocked")
        self.assertEqual(self.driver(root, "fix-tasks", "--wave", "1", "--cycle", "1")["created"][0]["task"], "T003")
        self.assertEqual(self.round(root, "--wait", "60", wave=2)["status"], "done")
        # A plan repair changes wave 1, so its review is set aside and wave 1 is reviewed again from cycle 1.
        self.recover_wave(root, "Goal: ", "Goal: after repair, ")
        self.check_replacement(root, deep)

    def recover_wave(self, root, old, new):
        self.move(root, "build", "blocked", "wave 1 plan defect")
        run_git(root, "commit", "-qam", "build: checkpoint blocked build")
        self.move(root, "plan", "active", "build plan repair requested")
        self.state_cli(root, "prepare-build-recovery")
        plan = root / ".project/plan/PLAN.md"
        plan.write_bytes(plan.read_text(encoding="utf-8").replace(old, new, 1).encode("utf-8"))
        self.state_cli(root, "approve", "--kind", "plan", "--expected-head", self.head(root))
        self.move(root, "build", "active", "build started")
        run_git(root, "commit", "-qam", "build: resume after plan repair")

    def check_replacement(self, root, deep):
        plan = root / ".project/plan/PLAN.md"
        review = root / (".project/review/wave-1.cycle1.contract.md" if deep else ".project/review/wave-1.cycle1.md")
        self.assertFalse(review.exists())
        reviewed = self.review(root, "--wait", "60", verdict="blocked")
        self.assertIn("Wave verdict: blocked", review.read_text(encoding="utf-8") if review.exists() else str(reviewed))
        if deep:
            self.assertEqual(dispatch_driver.review_findings.compute(root, ".project", 1, 2)["depth"], "deep")
            run_git(root, "add", ".project/review")
            self.recover_wave(root, "max_review_cycles: 3", "max_review_cycles: 4")
            lose_and_restore_review(root)
            self.assertEqual(dispatch_driver.review_findings.compute(root, ".project", 1, 2)["depth"], "deep")
            reviewed_head = self.head(root)
        receipt = self.driver(root, "fix-tasks", "--wave", "1", "--cycle", "1")
        self.assertEqual(receipt["status"], "created", receipt)
        self.assertEqual(receipt["existing"], [])
        self.assertEqual([(item["task"], item["wave"]) for item in receipt["created"]], [("T004", 3)])
        if deep:
            lose_and_restore_review(root)
        self.assertEqual(dispatch_driver.review_findings.compute(root, ".project", 1, 2)["depth"], "full")
        text = plan.read_text(encoding="utf-8")
        self.assertIn("## Wave 2 — fix wave 1 cycle 1 review findings", text)
        self.assertIn("## Wave 3 — fix wave 1 cycle 1 review findings", text)
        self.assertNotIn("T004", text[text.index("## Wave 2"):text.index("## Wave 3")])
        repeated = self.driver(root, "fix-tasks", "--wave", "1", "--cycle", "1")
        self.assertEqual(repeated["status"], "exists", repeated)
        self.assertEqual([item["task"] for item in repeated["existing"]], ["T004"])
        if deep:
            archive = ".project/archive/demo"
            run_git(root, "restore", "--source", reviewed_head, "--staged", "--worktree", "--", ".project")
            (root / archive).mkdir(parents=True)
            run_git(root, "mv", ".project/review", ".project/tasks", ".project/plan", archive)
            run_git(root, "commit", "-qm", "archive: move milestone")
            (root / archive / "review/FINAL.md").write_text(f"Reviewed HEAD: {reviewed_head}\n", encoding="utf-8")
            with self.assertRaisesRegex(dispatch_driver.contracts.HandoffError, "requires contract and adversarial"):
                dispatch_driver.contracts.wave_review(root, archive, 1, cycle=2, archived=True)

    def test_fix_tasks_after_recovery_keeps_a_new_repair_that_reuses_a_deleted_name(self) -> None:
        root = self.root
        self.fixture(root)
        self.assertEqual(self.round(root, "--wait", "60")["status"], "done")
        self.assertEqual(self.review(root, "--wait", "60", verdict="blocked")["status"], "blocked")
        old = self.driver(root, "fix-tasks", "--wave", "1", "--cycle", "1")["created"][0]
        self.assertEqual((old["task"], old["wave"]), ("T003", 2))
        self.assertEqual(run_git(root, "status", "--porcelain").stdout, "")
        self.move(root, "build", "blocked", "wave 1 plan defect")
        run_git(root, "commit", "-qam", "build: checkpoint blocked build")
        self.move(root, "plan", "active", "build plan repair requested")
        self.state_cli(root, "prepare-build-recovery")
        # The plan repair changes wave 1 and deletes the obsolete pending repair with its wave.
        plan = root / ".project/plan/PLAN.md"
        text = plan.read_text(encoding="utf-8").replace("Goal: ", "Goal: after repair, ", 1)
        heading = "## Wave 2 — fix wave 1 cycle 1 review findings"
        start = text.index(heading)
        plan.write_bytes((text[:start] + text[text.index("## ", start + len(heading)):]).encode("utf-8"))
        (root / old["path"]).unlink()
        run_git(root, "add", "-A")
        self.state_cli(root, "approve", "--kind", "plan", "--expected-head", self.head(root))
        self.move(root, "build", "active", "build started")
        run_git(root, "commit", "-qam", "build: resume after plan repair")
        self.assertEqual(run_git(root, "ls-files", old["path"]).stdout, "")
        self.assertEqual(self.review(root, "--wait", "60", verdict="blocked")["status"], "blocked")
        receipt = self.driver(root, "fix-tasks", "--wave", "1", "--cycle", "1")
        self.assertEqual([(item["task"], item["path"], item["wave"]) for item in receipt["created"]],
                         [("T003", old["path"], 2)], receipt)
        repeated = self.driver(root, "fix-tasks", "--wave", "1", "--cycle", "1")
        self.assertEqual(repeated["status"], "exists", repeated)
        self.assertEqual(repeated["created"], [])
        self.assertEqual([item["task"] for item in repeated["existing"]], ["T003"])
        self.assertEqual(sorted(path.name for path in (root / ".project/tasks").glob("*-fix-wave-*.md")),
                         [Path(old["path"]).name])
        self.assertEqual(plan.read_text(encoding="utf-8").count(heading), 1)

    def test_panel_named_family_runs_merges_and_checkpoints_with_the_review(self) -> None:
        root = self.root
        self.fixture(root)
        self.set_panel(root, "gpt")
        self.assertEqual(self.round(root, "--wait", "60")["status"], "done")
        review = self.review(root, "--wait", "60")
        self.assertEqual(review["status"], "pass", review)
        self.assertTrue(review["panel_required"])
        self.assertIsNone(review.get("checkpoint"))
        receipt = self.panel(root, "--wait", "60", default_resources=True)
        self.assertEqual(receipt["status"], "pass", receipt)
        self.assertEqual(receipt["families"]["gpt"]["slug"], "gpt-6-astra")
        self.assertFalse((root / ".project/review/wave-1.cycle1.panel.gpt.md").exists())
        self.assertTrue((root / receipt["panel"]).is_file())
        self.assertEqual(self.subjects(root)[0], "build: record wave 1 cycle 1 review")
        self.assertEqual(run_git(root, "status", "--porcelain").stdout, "")
        self.assertEqual(self.branches(root), ["gsd-path/M001"])

    def test_panel_detected_without_cross_model_families_writes_the_skipped_receipt(self) -> None:
        root = self.root
        self.fixture(root)
        self.set_panel(root, "detected")
        self.assertEqual(self.round(root, "--wait", "60")["status"], "done")
        self.assertEqual(self.review(root, "--wait", "60")["status"], "pass")
        receipt = self.panel(root, "--wait", "60", advertised="claude-opus")
        self.assertEqual(receipt["status"], "skipped", receipt)
        skipped = root / ".project/review/wave-1.cycle1.panel.skipped.json"
        self.assertEqual(json.loads(skipped.read_text(encoding="utf-8"))["status"], "skipped")
        self.assertEqual(self.subjects(root)[0], "build: record wave 1 cycle 1 review")

    def test_panel_blocks_when_inputs_changed_after_the_review_base(self) -> None:
        root = self.root
        self.fixture(root)
        self.set_panel(root, "gpt")
        self.assertEqual(self.round(root, "--wait", "60")["status"], "done")
        self.assertEqual(self.review(root, "--wait", "60")["status"], "pass")
        head = self.head(root)
        with (root / ".project/intent/INTENT.md").open("a") as handle:
            handle.write("\n7. An unreviewed criterion.\n")
        receipt = self.panel(root, "--wait", "60")
        self.assertEqual(receipt["status"], "blocked", receipt)
        self.assertIn("inputs changed after the review base", receipt["blocked"][0]["reason"])
        self.assertEqual(self.head(root), head)
        self.assertIsNone(receipt.get("checkpoint"))
        self.assertFalse((root / ".project/review/wave-1.cycle1.panel.md").exists())

    def test_panel_skipped_retry_blocks_after_a_post_review_intent_commit(self) -> None:
        root = self.root
        self.fixture(root)
        self.set_panel(root, "detected")
        self.assertEqual(self.round(root, "--wait", "60")["status"], "done")
        self.assertEqual(self.review(root, "--wait", "60")["status"], "pass")
        skipped = root / ".project/review/wave-1.cycle1.panel.skipped.json"
        saved = json.dumps({"status": "skipped", "mode": "detected", "selected": []})
        skipped.write_bytes(saved.encode("utf-8"))
        with (root / ".project/intent/INTENT.md").open("a") as handle:
            handle.write("\n7. An unreviewed criterion.\n")
        run_git(root, "add", ".project/intent/INTENT.md")
        run_git(root, "commit", "-m", "intent: add criterion after review")
        head = self.head(root)
        receipt = self.panel(root, "--wait", "60", advertised="claude-opus")
        self.assertEqual(receipt["status"], "blocked", receipt)
        self.assertEqual(receipt["blocked"][0]["reason"],
                         "inputs changed after the review base; run a new cycle")
        self.assertIsNone(receipt.get("checkpoint"))
        self.assertEqual(self.head(root), head)
        self.assertEqual(skipped.read_text(encoding="utf-8"), saved)

    def test_panel_rejects_a_null_skipped_receipt(self) -> None:
        root = self.root
        self.fixture(root)
        self.set_panel(root, "detected")
        self.assertEqual(self.round(root, "--wait", "60")["status"], "done")
        self.assertEqual(self.review(root, "--wait", "60")["status"], "pass")
        head = self.head(root)
        skipped = root / ".project/review/wave-1.cycle1.panel.skipped.json"
        skipped.write_bytes("null".encode("utf-8"))
        receipt = self.panel(root, "--wait", "60", advertised="claude-opus")
        self.assertEqual(receipt["status"], "blocked", receipt)
        self.assertEqual(receipt["blocked"][0]["reason"],
                         "panel skipped receipt exists but is not a skipped receipt")
        self.assertIsNone(receipt.get("checkpoint"))
        self.assertEqual(self.head(root), head)
        self.assertEqual(skipped.read_text(encoding="utf-8"), "null")

    def test_panel_reuses_a_valid_skipped_receipt_after_an_interrupted_checkpoint(self) -> None:
        root = self.root
        self.fixture(root)
        self.set_panel(root, "detected")
        self.assertEqual(self.round(root, "--wait", "60")["status"], "done")
        self.assertEqual(self.review(root, "--wait", "60")["status"], "pass")
        skipped = root / ".project/review/wave-1.cycle1.panel.skipped.json"
        skipped.write_bytes(json.dumps({"status": "skipped", "mode": "detected", "selected": []}).encode("utf-8"))
        receipt = self.panel(root, "--wait", "60", advertised="claude-opus")
        self.assertEqual(receipt["status"], "skipped", receipt)
        self.assertEqual(self.subjects(root)[0], "build: record wave 1 cycle 1 review")


if __name__ == "__main__":
    unittest.main()
