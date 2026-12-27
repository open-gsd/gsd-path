"""Dispatch driver: wave reviews and the repair tasks they create."""
import argparse
import json
import shlex
import shutil
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

from scripts import dispatch_driver
from tests.test_pipeline_state import run_git
from tests.test_dispatch_driver import PROJECT_ROOT, DispatchDriverCase


class DispatchDriverReviewTests(DispatchDriverCase):
    def test_review_brief_scopes_acceptance_and_rechecks(self) -> None:
        # The emitted brief is the public instruction interface delivered to the child.
        options = argparse.Namespace(role_brief=Path("reviewer.md"),
                                     template=Path("wave-review.md"), repair_evidence=None)
        state = dict(wave=1, cycle=1, task_id="review_wave_1_cycle_1",
                     worktree=str(self.root), branch="review", base="a" * 40,
                     relative=".project/review/wave-1.cycle1.md")
        for lens in (None, "contract", "adversarial"):
            with self.subTest(lens=lens):
                state["lens"] = lens
                brief = dispatch_driver.review_brief(state, options, self.root, [], False, None)
                self.assertIn("Block only on a named unmet requirement or missing required evidence.", brief)
                self.assertIn("Do not search for improvements or expand the agreed contract.", brief)
                self.assertNotIn("Re-check repaired failures and affected passes only.", brief)
                retry = dispatch_driver.review_brief(
                    state, options, self.root, [], False, self.root / "previous.md")
                self.assertIn("Re-check repaired failures and affected passes only.", retry)
                self.assertIn("Reuse settled evidence for unaffected criteria.", retry)

    def test_review_full_collects_validates_and_checkpoints_a_pass(self) -> None:
        root = self.root
        self.fixture(root)
        self.assertEqual(self.round(root, "--wait", "60")["status"], "done")
        head = self.head(root)
        receipt = self.review(root, "--wait", "60", default_resources=True)
        self.assertEqual(receipt["status"], "pass", receipt)
        self.assertEqual(receipt["depth"], "full")
        # The reviewers get the commit of the start record; the record of the review follows it.
        self.assertEqual(receipt["base"], run_git(root, "rev-parse", "HEAD^").stdout.strip())
        self.assertEqual(head, run_git(root, "rev-parse", "HEAD~2").stdout.strip())
        self.assertEqual(receipt["lenses"]["canonical"]["verdict"], "pass")
        self.assertFalse(receipt["panel_required"])
        review = root / ".project/review/wave-1.cycle1.md"
        self.assertIn("Wave verdict: pass", review.read_text(encoding="utf-8"))
        self.assertEqual(self.subjects(root)[0], "build: record wave 1 cycle 1 review")
        self.assertEqual(run_git(root, "status", "--porcelain").stdout, "")
        self.assertEqual(self.branches(root), ["gsd-path/M001"])
        again = self.review(root, "--wait", "60", default_resources=True)
        self.assertEqual(again["status"], "pass", again)
        self.assertIsNone(again["checkpoint"])

    def test_review_blocked_groups_findings_and_leaves_the_file_for_the_fix_checkpoint(self) -> None:
        root = self.root
        self.fixture(root)
        self.assertEqual(self.round(root, "--wait", "60")["status"], "done")
        head = self.head(root)
        receipt = self.review(root, "--wait", "60", verdict="blocked")
        self.assertEqual(receipt["status"], "blocked", receipt)
        self.assertEqual(receipt["lenses"]["canonical"]["verdict"], "blocked")
        findings = receipt["findings"]
        self.assertEqual(findings.get("status", "ok"), "ok", findings)
        self.assertTrue(findings["fix_batches"], findings)
        self.assert_only_started(root, head)
        self.assertIn(".project/review/wave-1.cycle1.md", run_git(root, "status", "--porcelain", "-uall").stdout)
        self.assertEqual(self.branches(root), ["gsd-path/M001"])

    def test_review_deep_runs_both_lenses(self) -> None:
        root = self.root
        self.fixture(root)
        plan = root / ".project/plan/PLAN.md"
        plan.write_bytes(plan.read_text(encoding="utf-8").replace("Review depth: full", "Review depth: deep", 1).encode("utf-8"))
        run_git(root, "commit", "-qam", "plan: deep review")
        self.assertEqual(self.round(root, "--wait", "60")["status"], "done")
        receipt = self.review(root, "--wait", "60")
        self.assertEqual(receipt["status"], "pass", receipt)
        self.assertEqual(sorted(receipt["lenses"]), ["adversarial", "contract"])
        for lens in ("contract", "adversarial"):
            self.assertIn(f"Lens: {lens}", (root / f".project/review/wave-1.cycle1.{lens}.md").read_text(encoding="utf-8"))
        self.assertEqual(self.branches(root), ["gsd-path/M001"])

    def test_review_resumes_only_missing_deep_lens(self) -> None:
        root = self.root
        self.fixture(root)
        plan = root / ".project/plan/PLAN.md"
        plan.write_bytes(plan.read_text(encoding="utf-8").replace("Review depth: full", "Review depth: deep", 1).encode("utf-8"))
        run_git(root, "commit", "-qam", "plan: deep review")
        self.assertEqual(self.round(root, "--wait", "60")["status"], "done")
        options = argparse.Namespace(project_dir=".project", wave=1, cycle=1, wait=None,
                                     repair_evidence=None,
                                     role_brief=PROJECT_ROOT / "skills/gsd-path-build/references/reviewer.md",
                                     template=PROJECT_ROOT / "skills/gsd-path-build/templates/wave-review.md",
                                     child_command=f"{sys.executable} {root / 'fake_reviewer.py'}",
                                     child_timeout=None)
        review = dispatch_driver.Review(root, options)
        with self.holding_wrappers(), mock.patch.object(review, "settle"):
            self.assertEqual(review.run()["status"], "in-flight")
        states = review.current_states(["contract", "adversarial"])
        for state in states.values():
            while not Path(state["_path"]).with_name("exit.json").is_file():
                time.sleep(dispatch_driver.POLL_SECONDS)
        adversarial = states["adversarial"]
        sidecar = Path(adversarial["worktree"])
        dispatch_driver.isolation.clean_verify(root, sidecar, adversarial["base"], adversarial["branch"])
        dispatch_driver.isolation.retire(root, sidecar, adversarial["branch"], False)
        shutil.rmtree(Path(adversarial["_path"]).parent.parent)
        contract_path = Path(states["contract"]["_path"])
        contract_pid = states["contract"]["pid"]
        receipt = self.review(root, "--wait", "60")
        self.assertEqual(receipt["status"], "pass", receipt)
        self.assertEqual(sorted(receipt["lenses"]), ["adversarial", "contract"])
        self.assertEqual(json.loads(contract_path.read_text(encoding="utf-8"))["pid"], contract_pid)
        self.assertEqual(len(list(contract_path.parent.parent.glob("attempt-*"))), 1)
        self.assertEqual(self.branches(root), ["gsd-path/M001"])

    def test_review_recovers_validated_collection_after_interruption(self) -> None:
        root = self.root
        self.fixture(root)
        self.assertEqual(self.round(root, "--wait", "60")["status"], "done")
        self.assertEqual(self.review(root, "--wait", "60")["status"], "pass")
        states = dispatch_driver.latest_states(dispatch_driver.records_root(root) / "reviews")
        state = states[0]
        dispatch_driver.update_state(state, outcome=None, cleanup_complete=False)
        receipt = self.review(root, "--wait", "60")
        self.assertEqual(receipt["status"], "pass", receipt)
        self.assertFalse(receipt["blocked"])
        self.assertIsNone(receipt["checkpoint"])
        canonical = root / state["relative"]
        canonical.write_bytes((canonical.read_text(encoding="utf-8") + "changed after validation\n").encode("utf-8"))
        dispatch_driver.update_state(state, outcome=None, cleanup_complete=False)
        receipt = self.review(root, "--wait", "60")
        self.assertEqual(receipt["status"], "blocked", receipt)
        self.assertEqual(receipt["blocked"][0]["reason"], "reviewer wrote no review file")

    def test_review_rejects_changed_inputs_after_pass(self) -> None:
        root = self.root
        self.fixture(root)
        self.assertEqual(self.round(root, "--wait", "60")["status"], "done")
        self.assertEqual(self.review(root, "--wait", "60")["status"], "pass")
        intent = root / ".project/intent/INTENT.md"
        intent.write_bytes((intent.read_text(encoding="utf-8") + "Additional acceptance criterion.\n").encode("utf-8"))
        for committed in (False, True):
            with self.subTest(committed=committed):
                if committed:
                    run_git(root, "commit", "-qam", "intent: add criterion")
                head = self.head(root)
                receipt = self.review(root, "--wait", "60")
                self.assertEqual(receipt["status"], "blocked", receipt)
                self.assertEqual(receipt["blocked"][0]["reason"],
                                 "inputs changed after the review base; run a new cycle")
                self.assertEqual(receipt["blocked"][0]["helper"], "dispatch_driver.py review")
                self.assertTrue(any(item["kind"] == "helper-failure" for
                                    item in receipt["findings"]["structural_blockers"]))
                self.assertFalse(receipt.get("checkpoint"))
                self.assertEqual(self.head(root), head)

    def test_review_rechecks_inputs_before_checkpoint(self) -> None:
        root = self.root.resolve()
        self.fixture(root)
        self.assertEqual(self.round(root, "--wait", "60")["status"], "done")
        self.assertEqual(self.review(root, "--wait", "60")["status"], "pass")
        head = self.head(root)
        options = argparse.Namespace(project_dir=".project", wave=1, cycle=1, wait=None)
        review = dispatch_driver.Review(root, options)
        conclude = review.conclude

        def change_inputs_and_conclude():
            intent = root / ".project/intent/INTENT.md"
            intent.write_bytes((intent.read_text(encoding="utf-8") + "Additional acceptance criterion.\n").encode("utf-8"))
            conclude()

        with mock.patch.object(review, "conclude", side_effect=change_inputs_and_conclude):
            receipt = review.run()
        self.assertEqual(receipt["status"], "blocked", receipt)
        self.assertEqual(receipt["reason"], "inputs changed after the review base; run a new cycle")
        self.assertTrue(any(item["kind"] == "helper-failure" for
                            item in receipt["findings"]["structural_blockers"]))
        self.assertEqual(self.head(root), head)

    def test_review_rejects_unrelated_commit_after_pass(self) -> None:
        root = self.root
        self.fixture(root)
        self.assertEqual(self.round(root, "--wait", "60")["status"], "done")
        self.assertEqual(self.review(root, "--wait", "60")["status"], "pass")
        run_git(root, "commit", "--allow-empty", "-m", "unrelated checkpoint")
        head = self.head(root)
        receipt = self.review(root, "--wait", "60")
        self.assertEqual(receipt["status"], "blocked", receipt)
        self.assertEqual(receipt["blocked"][0]["reason"],
                         "inputs changed after the review base; run a new cycle")
        self.assertEqual(self.head(root), head)

    def test_review_rejects_changed_or_missing_collected_artifact(self) -> None:
        root = self.root
        self.fixture(root)
        self.assertEqual(self.round(root, "--wait", "60")["status"], "done")
        self.assertEqual(self.review(root, "--wait", "60")["status"], "pass")
        head = self.head(root)
        canonical = root / ".project/review/wave-1.cycle1.md"
        for mutation in ("edit", "delete"):
            with self.subTest(mutation=mutation):
                if mutation == "edit":
                    canonical.write_bytes((canonical.read_text(encoding="utf-8") + "Changed after collection.\n").encode("utf-8"))
                else:
                    canonical.unlink()
                receipt = self.review(root, "--wait", "60")
                self.assertEqual(receipt["status"], "blocked", receipt)
                self.assertEqual(receipt["blocked"][0]["reason"],
                                 "canonical review artifact changed after collection")
                self.assertEqual(receipt["blocked"][0]["helper"], "isolation.py collect-artifact")
                self.assertTrue(any(item["kind"] == "helper-failure"
                                    for item in receipt["findings"]["structural_blockers"]))
                self.assertFalse(receipt.get("checkpoint"))
                self.assertEqual(self.head(root), head)


class DispatchDriverReviewRepairTests(DispatchDriverCase):
    def test_review_cleanup_failures_report_findings_and_resume(self) -> None:
        for helper in ("clean_verify", "retire"):
            with self.subTest(helper=helper):
                root = (self.root / helper).resolve()
                root.mkdir()
                self.fixture(root)
                plan = root / ".project/plan/PLAN.md"
                plan.write_bytes(plan.read_text(encoding="utf-8").replace("Review depth: full", "Review depth: deep", 1).encode("utf-8"))
                run_git(root, "commit", "-qam", "plan: deep review")
                self.assertEqual(self.round(root, "--wait", "60")["status"], "done")
                head = self.head(root)
                options = argparse.Namespace(project_dir=".project", wave=1, cycle=1, wait=60,
                                             repair_evidence=None,
                                             role_brief=PROJECT_ROOT / "skills/gsd-path-build/references/reviewer.md",
                                             template=PROJECT_ROOT / "skills/gsd-path-build/templates/wave-review.md",
                                             child_command=f"{sys.executable} {root / 'fake_reviewer.py'}",
                                             child_timeout=None)
                with self.holding_wrappers(), \
                        mock.patch.object(dispatch_driver.isolation, helper,
                                          side_effect=dispatch_driver.isolation.IsolationError("cleanup failed")):
                    receipt = dispatch_driver.Review(root, options).run()
                self.assertEqual(receipt["status"], "blocked", receipt)
                self.assertEqual(sorted(receipt["lenses"]), ["adversarial", "contract"])
                self.assertEqual(len(receipt["blocked"]), 2)
                self.assertTrue(all(item["helper"] == "isolation.py retire" for item in receipt["blocked"]))
                self.assertTrue(any(item["kind"] == "helper-failure" and
                                    item["detail"] == "isolation.py retire: cleanup failed"
                                    for item in receipt["findings"]["structural_blockers"]))
                self.assert_only_started(root, head)
                records = dispatch_driver.records_root(root) / "reviews"
                for state in dispatch_driver.latest_states(records):
                    self.assertEqual(state["outcome"], "collected")
                    self.assertTrue(state["cleanup_pending"])
                    self.assertEqual(state["cleanup_error"], "cleanup failed")
                    self.assertTrue(Path(state["worktree"]).is_dir())
                receipt = self.review(root, "--wait", "60")
                self.assertEqual(receipt["status"], "pass", receipt)
                self.assertFalse(receipt["blocked"])
                for state in dispatch_driver.latest_states(records):
                    self.assertTrue(state["cleanup_complete"])
                    self.assertFalse(state["cleanup_pending"])
                    self.assertIsNone(state["cleanup_error"])
                    self.assertFalse(Path(state["worktree"]).exists())
                self.assertEqual(self.branches(root), ["gsd-path/M001"])

    def test_review_requires_previous_cycle_evidence(self) -> None:
        root = self.root
        self.fixture(root)
        self.assertEqual(self.round(root, "--wait", "60")["status"], "done")
        receipt = self.review(root, "--wait", "60", cycle=2)
        self.assertEqual(receipt["status"], "blocked", receipt)
        self.assertIn(f"previous cycle review is missing: {root.resolve() / '.project/review/wave-1.cycle1.md'}; "
                      "run `dispatch_driver.py review ", receipt["blocked"][0]["reason"])
        self.assertIn(" --cycle 1 ", receipt["blocked"][0]["reason"])
        self.assertEqual(self.branches(root), ["gsd-path/M001"])

    def test_review_refuses_verify_only_and_unlanded_waves(self) -> None:
        root = self.root
        self.fixture(root, wave_t002=2)
        plan = root / ".project/plan/PLAN.md"
        text = plan.read_text(encoding="utf-8")
        head_block = text.index("## Wave 2")
        plan.write_bytes((text[:head_block] + text[head_block:].replace("Review depth: full", "Review depth: verify-only", 1)).encode("utf-8"))
        run_git(root, "commit", "-qam", "plan: verify-only wave 2")
        receipt = self.review(root, wave=2)
        self.assertEqual(receipt["status"], "not-applicable")
        self.assertIn("verify-only", receipt["reason"])
        receipt = self.review(root, wave=1)
        self.assertEqual(receipt["status"], "blocked")
        self.assertIn("no proven landing", receipt["blocked"][0]["reason"])

    def test_review_without_wait_returns_in_flight_then_settles(self) -> None:
        root = self.root
        self.fixture(root)
        self.assertEqual(self.round(root, "--wait", "60")["status"], "done")
        receipt = self.review(root)
        self.assertIn(receipt["status"], ("in-flight", "pass"), receipt)
        if receipt["status"] == "in-flight":
            self.assertEqual([item["task_id"] for item in receipt["in_flight"]], ["review_wave_1_cycle_1"])
        receipt = self.review(root, "--wait", "60")
        self.assertEqual(receipt["status"], "pass", receipt)

    def test_advance_rereads_a_result_recorded_after_the_child_died(self) -> None:
        path = self.root / "state.json"
        state = {"task_id": "x", "pid": 999999, "finished_at": None, "outcome": None, "_path": str(path)}
        dispatch_driver.save_state(path, {"task_id": "x", "pid": 999999})
        dispatch_driver.save_state(path.with_name("exit.json"), {"finished_at": "now", "exit_code": 0})
        collected = []
        with mock.patch.object(dispatch_driver, "process_alive", return_value=True):
            self.assertFalse(dispatch_driver.advance(state, collected.append))
        with mock.patch.object(dispatch_driver, "process_alive", return_value=False):
            self.assertTrue(dispatch_driver.advance(state, collected.append))
        self.assertEqual(collected, [state])
        self.assertEqual(state["exit_code"], 0)

    def test_advance_blocks_an_orphaned_child(self) -> None:
        path = self.root / "state.json"
        state = {"task_id": "x", "pid": 999999, "finished_at": None, "outcome": None, "_path": str(path)}
        dispatch_driver.save_state(path, {"task_id": "x", "pid": 999999})
        with mock.patch.object(dispatch_driver, "process_alive", return_value=False):
            self.assertTrue(dispatch_driver.advance(state, self.fail))
        self.assertEqual(state["outcome"], "blocked")
        self.assertEqual(dispatch_driver.load_state(path)["reason"], dispatch_driver.ORPHANED)

    def test_round_rereads_exit_recorded_during_liveness_check(self) -> None:
        self.fixture(self.root)
        current = dispatch_driver.Round(self.root, argparse.Namespace(project_dir=".project", wave=1))
        path = current.root / "T001" / "attempt-1" / "state.json"
        state = {"task_id": "T001", "wave": 1, "pid": 999999, "outcome": None,
                 "finished_at": None, "worktree": str(self.root), "mode": "serial",
                 "base": self.head(self.root), "task_file": ".project/tasks/T001-demo.md"}
        dispatch_driver.save_state(path, state)
        (path.parent / "stdout").write_bytes(b"")
        (path.parent / "stderr").write_bytes(b"child failed")

        def exited(pid):
            dispatch_driver.save_state(path.with_name("exit.json"),
                                       {"finished_at": "now", "exit_code": 7})
            return False

        with mock.patch.object(dispatch_driver, "process_alive", side_effect=exited):
            self.assertFalse(current.settle())
        self.assertEqual(current.receipt["blocked"][0]["reason"], "child exited 7")
        persisted = dispatch_driver.read_attempt(path)
        self.assertEqual(persisted["exit_code"], 7)
        self.assertEqual(current.receipt["blocked"][0]["stderr_tail"], "child failed")

    def test_review_invalid_artifact_blocks_before_collection_and_keeps_the_sidecar(self) -> None:
        root = self.root
        self.fixture(root)
        self.assertEqual(self.round(root, "--wait", "60")["status"], "done")
        receipt = self.review(root, "--wait", "60", verdict="garbage")
        self.assertEqual(receipt["status"], "blocked", receipt)
        self.assertEqual(receipt["blocked"][0]["helper"], "check_handoffs.py wave")
        self.assertFalse((root / ".project/review/wave-1.cycle1.md").exists())
        self.assertIn("gsd-path-verify/wave-1-cycle-1", self.branches(root))
        self.assertTrue(receipt["findings"]["structural_blockers"], receipt["findings"])

    def test_fix_tasks_writes_one_task_per_batch_and_the_next_round_lands_it(self) -> None:
        root = self.root
        trace = root.parent / "t001-verify-runs"  # one line for each run of T001's Verify
        verify_t001 = f"python3 src/app.py && echo ran >> {shlex.quote(trace.as_posix())}"
        self.fixture(root, verify_t001=verify_t001)
        self.assertEqual(self.round(root, "--wait", "60")["status"], "done")
        self.assertEqual(self.review(root, "--wait", "60", verdict="blocked")["status"], "blocked")
        receipt = self.driver(root, "fix-tasks", "--wave", "1", "--cycle", "1")
        self.assertEqual(receipt["status"], "created", receipt)
        self.assertEqual([item["task"] for item in receipt["created"]], ["T003"])
        self.assertEqual(receipt["created"][0]["deps"], ["T001"])
        self.assertEqual(receipt["created"][0]["files"], ["src/app.py"])
        text = (root / receipt["created"][0]["path"]).read_text(encoding="utf-8")
        self.assertIn("Criterion: The demo command prints hello.", text)
        self.assertIn("— found: wrong output, src/app.py:1", text)
        self.assertEqual(text.count("1. The demo command prints hello."), 1)
        self.assertNotIn("2. The demo command prints hello.", text)
        self.assertEqual(dispatch_driver._common.task_verify_command(text), f"set -e\n(\n{verify_t001}\n)")
        self.assertNotIn("supersedes", dispatch_driver.isolation.task_frontmatter(text)[0])
        self.assertEqual(receipt["plan_wave"], 2)
        self.assertIn("## Wave 2 — fix wave 1 cycle 1 review findings", (root / ".project/plan/PLAN.md").read_text(encoding="utf-8"))
        self.assertEqual(self.subjects(root)[0], "build: record wave 1 cycle 1 review and fix tasks")
        head = self.head(root)
        plan = (root / ".project/plan/PLAN.md").read_bytes()
        repeated = self.driver(root, "fix-tasks", "--wave", "1", "--cycle", "1")
        self.assertEqual(repeated["status"], "exists", repeated)
        self.assertEqual(repeated["existing"][0]["task"], "T003")
        self.assertEqual(repeated["existing"][0]["locators"], receipt["created"][0]["locators"])
        self.assertEqual(self.head(root), head)
        self.assertEqual((root / ".project/plan/PLAN.md").read_bytes(), plan)
        plan_path = root / ".project/plan/PLAN.md"
        original = plan.decode()
        start = original.index("## Wave 2")
        end = original.index("## Intent coverage", start)
        for damaged in (original[:start] + original[end:],
                        "\n".join(line for line in original.split("\n") if not line.startswith("| T003 |"))):
            plan_path.write_bytes(damaged.encode("utf-8"))
            repair = root / receipt["created"][0]["path"]
            repair.write_bytes((repair.read_text(encoding="utf-8") + "- 2026-09-07 — repair inventory interrupted\n").encode("utf-8"))
            repaired = self.driver(root, "fix-tasks", "--wave", "1", "--cycle", "1")
            self.assertEqual(repaired["status"], "created", repaired)
            self.assertEqual(repaired["created"], [])
            self.assertEqual([item["task"] for item in repaired["existing"]], ["T003"])
            self.assertEqual(plan_path.read_text(encoding="utf-8"), original)
            self.assertEqual([step["exit_code"] for step in repaired["steps"]
                              if step["script"] == "check_task_briefs.py"], [0])
            self.assertIsNotNone(repaired["checkpoint"])
            self.assertEqual(run_git(root, "status", "--porcelain").stdout, "")
        self.assertEqual(self.round(root, "--wait", "60")["status"], "done")  # wave 1 has nothing left
        again = self.round(root, "--wait", "60", wave=2)
        self.assertEqual(again["status"], "done", again)
        self.assertEqual([item["task"] for item in again["landed"]], ["T003"])
        landed_text = (root / receipt["created"][0]["path"]).read_text(encoding="utf-8")
        self.assertIn("status: done", landed_text)
        # The fix task's own Verify runs T001's command in a subshell; the landing ran it one time, not two.
        self.assertEqual(trace.read_text(encoding="utf-8").splitlines(), ["ran", "ran"])  # wave 1, then the fix
        self.assertNotIn("regression Verify", landed_text)

    def test_fix_tasks_lint_explicitly_selects_its_plan_track(self) -> None:
        self.fixture(self.root)
        self.assertEqual(self.round(self.root, "--wait", "60")["status"], "done")
        self.assertEqual(self.review(self.root, "--wait", "60", verdict="blocked")["status"], "blocked")
        calls = []
        run = subprocess.run

        def record_lint(command, *args, **kwargs):
            if any(Path(str(part)).name == "check_task_briefs.py" for part in command):
                calls.append(command)
            return run(command, *args, **kwargs)

        options = argparse.Namespace(project_dir=".project", wave=1, cycle=1)
        with mock.patch.object(dispatch_driver.subprocess, "run", side_effect=record_lint):
            receipt = dispatch_driver.fix_tasks(self.root, options)
        self.assertEqual(receipt["status"], "created", receipt)
        self.assertEqual(len(calls), 1, calls)
        self.assertIn("--project-dir", calls[0])
        self.assertEqual(calls[0][calls[0].index("--project-dir") + 1], options.project_dir)
        lint_steps = [step for step in receipt["steps"] if step["script"] == "check_task_briefs.py"]
        self.assertEqual([step["exit_code"] for step in lint_steps], [0])

    def test_fix_tasks_lints_with_the_selected_runtime_copy(self) -> None:
        self.fixture(self.root)
        self.assertEqual(self.round(self.root, "--wait", "60")["status"], "done")
        self.assertEqual(self.review(self.root, "--wait", "60", verdict="blocked")["status"], "blocked")
        runtime = self.root.parent / "runtime"
        runtime.mkdir()
        marker = self.root.parent / "runtime-lint-ran"
        (runtime / "check_task_briefs.py").write_bytes(
            f"from pathlib import Path\nPath({str(marker)!r}).write_text('ran')\n"
            "import sys\nsys.exit(1)\n".encode("utf-8")
        )
        options = argparse.Namespace(project_dir=".project", wave=1, cycle=1)
        with mock.patch.object(dispatch_driver, "_RUNTIME_ROOT", runtime):
            receipt = dispatch_driver.fix_tasks(self.root, options)
        self.assertTrue(marker.is_file())
        self.assertEqual(receipt["blocked"][0]["reason"], "fix task briefs failed lint", receipt)


if __name__ == "__main__":
    unittest.main()
