"""Dispatch driver: what a landing and `finish` prove."""
import io
import itertools
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from scripts import dispatch_driver, pipeline_state, state_checkpoint
from tests import test_handoffs
from tests.test_pipeline_state import run_git
from tests.test_dispatch_driver import PROJECT_ROOT, DispatchDriverCase


class DispatchDriverEarlierVerifyTests(DispatchDriverCase):
    def add_prepare(self, command: str) -> None:
        plan = self.root / ".project/plan/PLAN.md"
        plan.write_bytes(plan.read_bytes().replace(b"## Config", f"Project prepare: `{command}`\n\n## Config".encode()))
        run_git(self.root, "commit", "-qam", "plan: prepare Verify sidecars")

    def test_project_prepare_once_before_own_and_inherited_verify(self) -> None:
        root = self.root
        self.fixture(root, wave_t002=2, files_t002="src/app.py",
                     verify_t001="test -f ready && python3 src/app.py",
                     verify_t002="test -f ready && test -f src/app.py")
        command = "mkdir once && touch ready && echo prepared"
        self.add_prepare(command)
        for wave in (1, 2):
            receipt = self.round(root, "--wait", "60", wave=wave)
            self.assertEqual(receipt["status"], "done", receipt["blocked"])
            landed = receipt["landed"][0]
            self.assertEqual(landed["verify"]["prepare"], {
                "command": command, "exit_code": 0, "stdout": "prepared\n", "stderr": ""})
            self.assertFalse((root / "ready").exists())
        self.assertEqual([(r["tasks"], r["exit_code"]) for r in landed["regressions"]], [(["T001"], 0)])

    def test_project_prepare_failure_stops_before_verify(self) -> None:
        root = self.root
        trace = root.parent / "ran"
        self.fixture(root, wave_t002=2, verify_t001=f"cat src/app.py > {shlex.quote(trace.as_posix())}")
        self.add_prepare("echo offline >&2 && exit 1")
        self.hand_dispatch_serial(root, "print('hello')\n")
        for action in ("verify", "finish"):
            receipt = self.driver(root, action, "--task-id", "T001")
            self.assertFalse(trace.exists())
            self.assertRegex(receipt["reason"], r"^Project prepare failed in .+: offline$")
        saved = next(dispatch_driver.records_root(root).glob("T001/*/verify.json"))
        evidence = json.loads(saved.read_text(encoding="utf-8"))
        self.assertEqual(evidence["regressions"], [])
        self.assertEqual(evidence["prepare"], {
            "command": "echo offline >&2 && exit 1", "exit_code": 1, "stdout": "", "stderr": "offline\n"})

    def test_parallel_project_prepare_is_optional(self) -> None:
        root = self.root
        self.fixture(root)
        landed = self.round(root, "--wait", "60")["landed"]
        self.assertEqual(len(landed), 2)
        for item in landed:
            self.assertEqual(set(item["verify"]), {
                "exit_code", "stdout", "stderr", "base", "location", "worktree", "cwd", "evidence"})

    def test_parallel_project_prepare_runs_for_both_landings(self) -> None:
        self.fixture(self.root, verify_t001="test -f ready && test -f src/app.py")
        self.add_prepare("touch ready")
        receipt = self.round(self.root, "--wait", "60")
        self.assertEqual(receipt["status"], "done", receipt["blocked"])
        self.assertEqual([item["verify"]["prepare"]["exit_code"] for item in receipt["landed"]], [0, 0])

    @unittest.skipIf(os.name == "nt", "symlink creation requires privileges")
    def test_project_prepare_refuses_links(self) -> None:
        self.fixture(self.root, wave_t002=2)
        self.add_prepare("ln -s src linked")
        receipt = self.round(self.root, "--wait", "60")
        self.assertEqual(receipt["status"], "blocked")
        self.assertIn("link-like", receipt["blocked"][0]["reason"])
        self.assertEqual(receipt["blocked"][0]["execution"]["prepare"]["exit_code"], 0)

    def share_app_contract(self, root: Path) -> None:
        """Both tasks name `src/app.py`, which only T001 creates, in their Interface contract."""
        for name in ("T001-demo.md", "T002-demo.md"):
            task = root / ".project/tasks" / name
            task.write_bytes(task.read_text(encoding="utf-8").replace(
                "## Interface contract\n\n- None",
                "## Interface contract\n\n- `src/app.py` prints the greeting.", 1).encode("utf-8"))
        run_git(root, "commit", "-qam", "plan: share the interface contract")
        self.assertFalse((root / "src/app.py").exists())

    def brief_lint(self, receipt: dict) -> dict:
        return next(step for step in receipt["steps"] if step["script"] == "check_task_briefs.py")

    def test_round_lint_accepts_the_dependency_supplied_contract_path_approval_accepts(self) -> None:
        # Issue #354: plan approval accepted this plan and the dispatch lint rejected it.
        root = self.root
        self.fixture(root, deps_t002="[T001]", wave_t002=2)
        self.share_app_contract(root)
        state_checkpoint._validate_plan_briefs(root, "plan", ".project")
        receipt = self.round(root, "--wait", "60")
        self.assertEqual(self.brief_lint(receipt)["exit_code"], 0, receipt)
        self.assertEqual(receipt["status"], "done", receipt)
        self.assertEqual([item["task"] for item in receipt["landed"]], ["T001"])

    def test_round_lint_rejects_a_contract_path_no_dependency_supplies_as_approval_does(self) -> None:
        root = self.root
        self.fixture(root, wave_t002=2)
        self.share_app_contract(root)
        missing = "T002: ## Interface contract names a path missing at the layer base: src/app.py"
        with self.assertRaises(pipeline_state.PipelineStateError) as refused:
            state_checkpoint._validate_plan_briefs(root, "plan", ".project")
        self.assertIn(missing, str(refused.exception))
        receipt = self.round(root, "--wait", "60")
        self.assertEqual(receipt["status"], "blocked", receipt)
        self.assertEqual(self.brief_lint(receipt)["exit_code"], 1, receipt)
        self.assertIn(missing, self.brief_lint(receipt)["stderr"])
        self.assertEqual(receipt["dispatched"], [])

    def later_wave_fixture(self, root: Path, verify_t002: str, files_t002: str = "src/app.py") -> tuple:
        """T001 in wave 1 and T002 in wave 2. Each run of T001's Verify adds one line to the trace file."""
        trace = root.parent / "t001-verify-runs"
        verify_t001 = f"python3 src/app.py && echo ran >> {shlex.quote(trace.as_posix())}"
        self.fixture(root, wave_t002=2, files_t002=files_t002, verify_t001=verify_t001,
                     verify_t002=(verify_t002 or "{t001}").replace("{t001}", verify_t001))
        self.assertEqual(self.round(root, "--wait", "60")["status"], "done")
        self.assertEqual(trace.read_text(encoding="utf-8").splitlines(), ["ran"])  # the wave 1 landing
        return trace, verify_t001

    def test_later_wave_task_that_breaks_an_earlier_verify_is_blocked_and_names_it(self) -> None:
        root = self.root
        self.later_wave_fixture(root, "test -f src/app.py")
        head = self.head(root)
        # The wave 2 coder leaves src/app.py in place but makes it exit 1: T002's Verify passes, T001's fails.
        receipt = self.round(root, "--wait", "60", wave=2, mode="badverify")
        self.assertEqual(receipt["status"], "blocked", receipt)
        blocked = receipt["blocked"][0]
        self.assertEqual(blocked["task_id"], "T002")
        self.assertEqual(blocked["reason"], "regression Verify of T001 failed in the isolate")
        self.assertEqual(blocked["execution"]["exit_code"], 0)
        self.assertEqual([(item["tasks"], item["exit_code"]) for item in blocked["regressions"]],
                         [(["T001"], 1)])
        self.assertEqual(self.head(root), head)
        text = (root / ".project/tasks/T002-demo.md").read_text(encoding="utf-8")
        self.assertNotIn("status: done", text)
        self.assertIn("orchestrator Verify (sidecar gsd-path-verify/task-t002-verify): pass, exit 0", text)
        self.assertIn("orchestrator regression Verify of T001 (sidecar gsd-path-verify/task-t002-verify): "
                      "fail, exit 1", text)
        ledger = (root / ".project/build/verify-ledger.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(ledger), 1)  # the wave 1 landing only

    def supersede(self, root: Path, task_id: str, earlier: str) -> None:
        """Commit `supersedes: [<earlier>]` in the pending task, as an approved plan has it."""
        task = root / f".project/tasks/{task_id}-demo.md"
        task.write_bytes(task.read_text(encoding="utf-8").replace(
            "files:\n", f"supersedes: [{earlier}]\nfiles:\n").encode("utf-8"))
        run_git(root, "commit", "-qam", f"plan: {task_id} supersedes {earlier}")

    def test_later_wave_task_that_supersedes_the_earlier_task_lands_without_its_verify(self) -> None:
        root = self.root
        trace, _ = self.later_wave_fixture(root, "test -f src/app.py")
        self.supersede(root, "T002", "T001")
        # The same coder as in the blocked test above: src/app.py now exits 1, so T001's Verify would fail.
        receipt = self.round(root, "--wait", "60", wave=2, mode="badverify")
        self.assertEqual(receipt["status"], "done", receipt)
        landed = receipt["landed"][0]
        self.assertEqual(landed["task"], "T002")
        self.assertEqual(trace.read_text(encoding="utf-8").splitlines(), ["ran"])  # T001's Verify did not run
        self.assertEqual(landed["regressions"], [])
        self.assertEqual(landed["retired"], [{"task": "T001", "superseded_by": "T002"}])
        evidence = json.loads(Path(landed["verify"]["evidence"]).read_text(encoding="utf-8"))
        self.assertEqual(evidence["retired"], landed["retired"])
        text = (root / ".project/tasks/T002-demo.md").read_text(encoding="utf-8")
        self.assertIn("orchestrator Verify (sidecar gsd-path-verify/task-t002-verify): pass, exit 0", text)
        self.assertIn("orchestrator regression Verify of T001 retired: superseded by T002\n", text)
        # Dispatch and landing rewrite the frontmatter; the plan-approved field stays.
        self.assertIn("task_branch: null\nsupersedes: [T001]\nfiles:\n", text)
        self.assertIn("status: done", text)

    def test_task_that_breaks_the_rule_of_a_superseding_task_is_blocked_by_its_verify(self) -> None:
        root = self.root
        # a.py and b.py exit 1 at the start. T001 owns both and its rule is "a.py fails". T003 supersedes
        # T001: it makes a.py pass and its rule is "a.py passes and b.py fails". T004 makes only b.py
        # pass: a file of T001 and not of T003, in the wave of T003.
        replacement = "python3 src/a.py && ! python3 src/b.py"
        self.fixture(root, verify_t001="! python3 src/a.py")
        handoffs = test_handoffs.HandoffValidationTests()
        handoffs.write_coverage_task(root, "T003", "- None", wave=2, files="src/a.py", verify=replacement)
        handoffs.write_coverage_task(root, "T004", "- None", wave=2, files="src/b.py", verify="python3 src/b.py")
        for name in ("a", "b"):
            handoffs.write(root, f"src/{name}.py", "raise SystemExit(1)\n")
        t001 = root / ".project/tasks/T001-demo.md"
        t001.write_bytes(t001.read_text(encoding="utf-8").replace(
            "  - src/app.py\n", "  - src/app.py\n  - src/a.py\n  - src/b.py\n").encode("utf-8"))
        plan = root / ".project/plan/PLAN.md"
        plan.write_bytes(plan.read_text(encoding="utf-8").replace(
            "| — | src/app.py |\n", "| — | src/app.py, src/a.py, src/b.py |\n").replace(
            "\n## Intent coverage",
            "\n## Wave 2 — replace\n\nGoal: Replace the demo rule.\nReview depth: full\n\n"
            "| Task | Title | Deps | Files |\n|------|-------|------|-------|\n"
            "| T003 | Demo task T003 | — | src/a.py |\n| T004 | Demo task T004 | — | src/b.py |\n"
            "\n## Intent coverage", 1).encode("utf-8"))
        run_git(root, "add", ".")
        run_git(root, "commit", "-qm", "plan: T003 replaces the rule of T001, T004 edits a file of T001")
        self.supersede(root, "T003", "T001")
        self.assertEqual(self.round(root, "--wait", "60")["status"], "done")

        receipt = self.round(root, "--wait", "120", wave=2)

        self.assertEqual(receipt["status"], "blocked", receipt)
        self.assertEqual([item["task"] for item in receipt["landed"]], ["T003"])
        blocked = receipt["blocked"][0]
        self.assertEqual(blocked["task_id"], "T004")
        self.assertEqual(blocked["reason"], "regression Verify of T003 failed in the isolate")
        self.assertEqual(blocked["execution"]["exit_code"], 0)  # the own Verify of T004 passed
        self.assertEqual([(item["tasks"], item["supersedes"], item["command"], item["exit_code"])
                          for item in blocked["regressions"]], [(["T003"], ["T001"], replacement, 1)])
        # T004 was dispatched after T003 landed: its base has the T003 commit, so the two never ran together.
        states = {state["task_id"]: state for state in
                  dispatch_driver.latest_states(dispatch_driver.records_root(root))}
        run_git(root, "merge-base", "--is-ancestor", receipt["landed"][0]["commit"], states["T004"]["base"])
        text = (root / ".project/tasks/T004-demo.md").read_text(encoding="utf-8")
        self.assertIn("orchestrator regression Verify of T003 (supersedes T001) "
                      "(sidecar gsd-path-verify/task-t004-verify): fail, exit 1", text)
        self.assertIn("orchestrator regression Verify of T001 retired: superseded by T003\n", text)
        # The bound branch still holds the rule of T003: b.py is not changed.
        self.assertEqual(run_git(root, "show", "HEAD:src/b.py").stdout, "raise SystemExit(1)\n")

    def test_coder_that_adds_supersedes_to_its_own_task_does_not_land(self) -> None:
        root = self.root
        self.later_wave_fixture(root, "test -f src/app.py")
        head = self.head(root)
        receipt = self.round(root, "--wait", "60", wave=2, mode="selfsupersede")
        self.assertEqual(receipt["status"], "blocked", receipt)
        self.assertEqual(receipt["landed"], [])
        self.assertEqual(receipt["blocked"][0]["reason"], "task changes the task contract recorded at its base")
        self.assertEqual(self.head(root), head)

    def test_earlier_verify_stays_retired_for_a_task_that_lands_after_the_superseding_task(self) -> None:
        root = self.root
        # T001 owns app.py, a.py and b.py. In wave 2 T002 edits a.py, then T003 replaces app.py and
        # supersedes T001, then T004 edits b.py. The coder makes each file exit 1.
        trace = root.parent / "t001-verify-runs"
        verify_t001 = f"python3 src/app.py && echo ran >> {shlex.quote(trace.as_posix())}"
        self.fixture(root, wave_t002=2, files_t002="src/a.py", verify_t002="test -f src/a.py",
                     verify_t001=verify_t001)
        handoffs = test_handoffs.HandoffValidationTests()
        handoffs.write_coverage_task(root, "T003", "- None", wave=2, deps="[T002]", files="src/app.py",
                                     verify="test -f src/app.py")
        handoffs.write_coverage_task(root, "T004", "- None", wave=2, deps="[T003]", files="src/b.py",
                                     verify="test -f src/b.py")
        t001 = root / ".project/tasks/T001-demo.md"
        t001.write_bytes(t001.read_text(encoding="utf-8").replace(
            "  - src/app.py\n", "  - src/app.py\n  - src/a.py\n  - src/b.py\n").encode("utf-8"))
        plan = root / ".project/plan/PLAN.md"
        plan.write_bytes(plan.read_text(encoding="utf-8").replace(
            "| — | src/app.py |\n", "| — | src/app.py, src/a.py, src/b.py |\n").replace(
            "| T002 | Demo task T002 | — | src/a.py |\n",
            "| T002 | Demo task T002 | — | src/a.py |\n| T003 | Demo task T003 | T002 | src/app.py |\n"
            "| T004 | Demo task T004 | T003 | src/b.py |\n").encode("utf-8"))
        run_git(root, "add", ".")
        run_git(root, "commit", "-qm", "plan: T002, T003 and T004 edit the files of T001")
        self.supersede(root, "T003", "T001")
        self.assertEqual(self.round(root, "--wait", "60")["status"], "done")
        self.assertEqual(trace.read_text(encoding="utf-8").splitlines(), ["ran"])  # the wave 1 landing

        receipt = self.round(root, "--wait", "120", wave=2, mode="badverify")

        self.assertEqual(receipt["status"], "done", receipt)
        landed = {item["task"]: item for item in receipt["landed"]}
        self.assertEqual(list(landed), ["T002", "T003", "T004"])
        # T003 was not done when T002 landed: T002 ran T001's Verify. After T003 nothing runs it.
        self.assertEqual(trace.read_text(encoding="utf-8").splitlines(), ["ran", "ran"])
        self.assertEqual([item["tasks"] for item in landed["T002"]["regressions"]], [["T001"]])
        self.assertNotIn("retired", landed["T002"])
        retired = [{"task": "T001", "superseded_by": "T003"}]
        self.assertEqual((landed["T003"]["retired"], landed["T004"]["retired"]), (retired, retired))
        # b.py is a file of T001: the Verify of T003 runs in the place of the retired Verify.
        self.assertEqual([(item["tasks"], item["supersedes"], item["exit_code"])
                          for item in landed["T004"]["regressions"]], [(["T003"], ["T001"], 0)])
        text = (root / ".project/tasks/T004-demo.md").read_text(encoding="utf-8")
        self.assertIn("orchestrator regression Verify of T001 retired: superseded by T003\n", text)
        self.assertIn("orchestrator regression Verify of T003 (supersedes T001) "
                      "(sidecar gsd-path-verify/task-t004-verify): pass, exit 0", text)

    def test_later_wave_task_lands_when_the_earlier_verify_still_passes(self) -> None:
        root = self.root
        trace, verify_t001 = self.later_wave_fixture(root, "test -f src/app.py")
        receipt = self.round(root, "--wait", "60", wave=2)
        self.assertEqual(receipt["status"], "done", receipt)
        landed = receipt["landed"][0]
        self.assertEqual(landed["task"], "T002")
        self.assertEqual(trace.read_text(encoding="utf-8").splitlines(), ["ran", "ran"])  # T001's Verify ran again
        self.assertEqual([(item["tasks"], item["command"], item["exit_code"]) for item in landed["regressions"]],
                         [(["T001"], verify_t001, 0)])
        text = (root / ".project/tasks/T002-demo.md").read_text(encoding="utf-8")
        self.assertIn("status: done", text)
        self.assertIn("orchestrator regression Verify of T001 (sidecar gsd-path-verify/task-t002-verify): "
                      "pass, exit 0", text)
        # The ledger records the task's own command at its landing, never the earlier task's command.
        lookup = dispatch_driver.build_state.verify_lookup
        own = lookup(str(root), "test -f src/app.py", landed["commit"])
        self.assertTrue(own["reuse"], own)
        self.assertNotIn("regressions", own["entry"]["execution"])
        self.assertFalse(lookup(str(root), verify_t001, landed["commit"])["hit"])
        # The serial Verify runs in the sidecar; `cwd` names that directory, `worktree` the checkout.
        execution = own["entry"]["execution"]
        self.assertTrue(execution["cwd"].endswith("task-t002-verify"), execution)
        self.assertNotEqual(execution["cwd"], execution["worktree"])
        self.assertEqual(Path(execution["worktree"]).resolve(), root.resolve())
        self.assertRegex(execution["base"], r"^[0-9a-f]{40}$")

    def test_later_wave_task_without_a_shared_file_runs_only_its_own_verify(self) -> None:
        root = self.root
        trace, _ = self.later_wave_fixture(root, "test -f tests/test_app.py", files_t002="tests/test_app.py")
        receipt = self.round(root, "--wait", "60", wave=2)
        self.assertEqual(receipt["status"], "done", receipt)
        self.assertEqual([item["task"] for item in receipt["landed"]], ["T002"])
        self.assertEqual(trace.read_text(encoding="utf-8").splitlines(), ["ran"])  # T001's Verify did not run again
        self.assertNotIn("regression Verify",
                         (root / ".project/tasks/T002-demo.md").read_text(encoding="utf-8"))

    def test_earlier_verify_identical_to_the_own_verify_runs_once_at_landing(self) -> None:
        root = self.root
        trace, _ = self.later_wave_fixture(root, "")  # T002 edits src/app.py and has T001's Verify command
        receipt = self.round(root, "--wait", "60", wave=2)
        self.assertEqual(receipt["status"], "done", receipt)
        self.assertEqual([item["task"] for item in receipt["landed"]], ["T002"])
        # One line from the wave 1 landing, one from T002's own Verify, none from a regression run.
        self.assertEqual(trace.read_text(encoding="utf-8").splitlines(), ["ran", "ran"])

    def test_own_verify_that_hides_an_earlier_command_failure_does_not_replace_its_rerun(self) -> None:
        root = self.root
        # T002's Verify holds T001's command as a fix-task subshell block, and `|| true` drops its failure.
        self.later_wave_fixture(root, "(\n{t001}\n) || true")
        head = self.head(root)
        receipt = self.round(root, "--wait", "60", wave=2, mode="badverify")
        self.assertEqual(receipt["status"], "blocked", receipt)
        blocked = receipt["blocked"][0]
        self.assertEqual(blocked["reason"], "regression Verify of T001 failed in the isolate")
        self.assertEqual(blocked["execution"]["exit_code"], 0)  # the own Verify passed
        self.assertEqual(self.head(root), head)
        self.assertNotIn("status: done", (root / ".project/tasks/T002-demo.md").read_text(encoding="utf-8"))

    def serial_second_wave(self) -> dict:
        managed = self.root.parent / "managed"
        with mock.patch.dict(os.environ, {"GSD_PATH_WORKTREE_ROOT": str(managed)}):
            task_parent = dispatch_driver.isolation.sidecar_root(self.root, "task", "T002").parent
            task_parent.mkdir(parents=True, exist_ok=True)
            task_parent.chmod(0o555)
            try:
                receipt = self.round(self.root, "--wait", "60", wave=2)
            finally:
                task_parent.chmod(0o755)

        probes = [Path(step["result"]["worktree"]).parent.name for step in receipt["steps"]
                  if step["script"] == "isolation.probe_worktree" and step["result"]["status"] == "ok"]
        self.assertEqual(probes, ["verify"])
        return receipt

    def test_inherited_heavy_verify_serializes_otherwise_independent_tasks(self) -> None:
        root = self.root
        self.fixture(root, wave_t002=2, files_t002="src/app.py", verify_t002="test -f src/app.py")
        test_handoffs.HandoffValidationTests().write_coverage_task(
            root, "T003", "- None", wave=2, files="src/b.py", verify="test -f src/b.py")
        for task_id in ("T001", "T003"):
            task = root / f".project/tasks/{task_id}-demo.md"
            task.write_bytes(task.read_text(encoding="utf-8").replace(
                "\n## Log", "\nHeavy: yes\n\n## Log").encode("utf-8"))
        plan = root / ".project/plan/PLAN.md"
        plan.write_bytes(plan.read_text(encoding="utf-8").replace(
            "| T002 | Demo task T002 | — | src/app.py |\n",
            "| T002 | Demo task T002 | — | src/app.py |\n| T003 | Demo task T003 | — | src/b.py |\n").encode("utf-8"))
        run_git(root, "add", ".")
        run_git(root, "commit", "-qm", "plan: T002 inherits the heavy Verify of T001")
        first = self.round(root, "--wait", "60")
        self.assertEqual(first["status"], "done", first)
        receipt = self.serial_second_wave()
        self.assertEqual([(row["task"], row["mode"]) for row in receipt["landed"]],
                         [("T002", "serial"), ("T003", "serial")], receipt)

    def test_tasks_that_share_an_earlier_task_land_in_sequence_so_its_verify_sees_both(self) -> None:
        root = self.root
        # T001 owns a.py and b.py and its Verify permits only one of them. T002 adds a.py and T003 adds
        # b.py: no file in common, and each one alone passes T001's Verify.
        self.fixture(root, wave_t002=2, files_t002="src/a.py", verify_t002="test -f src/a.py",
                     verify_t001="! { test -f src/a.py && test -f src/b.py; }")
        handoffs = test_handoffs.HandoffValidationTests()
        handoffs.write_coverage_task(root, "T003", "- None", wave=2, files="src/b.py", verify="test -f src/b.py")
        t001 = root / ".project/tasks/T001-demo.md"
        t001.write_bytes(t001.read_text(encoding="utf-8").replace(
            "  - src/app.py\n", "  - src/app.py\n  - src/a.py\n  - src/b.py\n").encode("utf-8"))
        plan = root / ".project/plan/PLAN.md"
        plan.write_bytes(plan.read_text(encoding="utf-8").replace(
            "| — | src/app.py |\n", "| — | src/app.py, src/a.py, src/b.py |\n").replace(
            "| T002 | Demo task T002 | — | src/a.py |\n",
            "| T002 | Demo task T002 | — | src/a.py |\n| T003 | Demo task T003 | — | src/b.py |\n").encode("utf-8"))
        run_git(root, "add", ".")
        run_git(root, "commit", "-qm", "plan: T002 and T003 edit the files of T001")
        self.assertEqual(self.round(root, "--wait", "60")["status"], "done")

        receipt = self.serial_second_wave()
        self.assertEqual(receipt["status"], "blocked", receipt)
        self.assertEqual([item["task"] for item in receipt["landed"]], ["T002"])
        blocked = receipt["blocked"][0]
        self.assertEqual(blocked["task_id"], "T003")
        self.assertEqual(blocked["reason"], "regression Verify of T001 failed in the isolate")
        # T003 was dispatched after T002 landed: its base has the T002 commit, so the two never ran together.
        states = {state["task_id"]: state for state in
                  dispatch_driver.latest_states(dispatch_driver.records_root(root))}
        run_git(root, "merge-base", "--is-ancestor", receipt["landed"][0]["commit"], states["T003"]["base"])
        # The bound branch still passes T001's Verify: it has a.py and not b.py.
        self.assertEqual(run_git(root, "ls-tree", "-r", "--name-only", "HEAD", "src").stdout.split(),
                         ["src/a.py", "src/app.py"])


class DispatchDriverFinishTests(DispatchDriverCase):
    def test_round_without_wait_returns_in_flight_and_settles_later(self) -> None:
        root = self.root
        self.fixture(root, deps_t002="[T001]")
        receipt = self.round(root, mode="slow")
        self.assertEqual(receipt["status"], "in-flight", receipt)
        self.assertEqual([item["task_id"] for item in receipt["in_flight"]], ["T001"])
        receipt = self.round(root, "--wait", "60", mode="slow")
        self.assertEqual(receipt["status"], "done", receipt)
        self.assertEqual([item["task"] for item in receipt["landed"]], ["T001", "T002"])

    def test_finish_lands_a_task_dispatched_by_hand_from_its_frontmatter(self) -> None:
        root = self.root
        self.fixture(root, deps_t002="[T001]")
        (root / ".gitignore").write_bytes("*.env\n".encode("utf-8"))
        (root / "config.env").write_bytes("GREETING=hello\n".encode("utf-8"))
        run_git(root, "add", ".gitignore")
        run_git(root, "add", "-f", "config.env")
        run_git(root, "commit", "-m", "track ignored configuration")
        head = self.head(root)
        subprocess.run([sys.executable, "-B", str(PROJECT_ROOT / "scripts/workflow_run.py"),
                        "prepare-task", "--repo", str(root), "--expected-head", head,
                        "--task-id", "T001", "--round-size", "1"], check=True, capture_output=True)
        subprocess.run([sys.executable, "-B", str(PROJECT_ROOT / "scripts/isolation.py"),
                        "activate-task", "--repo", str(root), "--base", head, "--task-id", "T001",
                        "--agent", "build_t001", "--task-file", ".project/tasks/T001-demo.md"],
                       check=True, capture_output=True)
        (root / "src").mkdir()
        (root / "src/app.py").write_bytes("print('hello')\n".encode("utf-8"))
        expected_paths = run_git(root, "ls-files").stdout.splitlines() + ["src/app.py"]
        expected = {path: (root / path).read_bytes() for path in expected_paths}
        verify = dispatch_driver.run_verify

        def check_sidecar(command: str, sidecar: Path) -> dict:
            self.assertNotEqual(sidecar, root)
            paths = run_git(sidecar, "ls-files").stdout.splitlines()
            self.assertEqual({path: (sidecar / path).read_bytes() for path in paths}, expected)
            return verify(command, sidecar)

        output = io.StringIO()
        with mock.patch.object(dispatch_driver, "run_verify", side_effect=check_sidecar), redirect_stdout(output):
            code = dispatch_driver.main(["finish", "--repo", str(root), "--task-id", "T001"])
        self.assertEqual(code, 0, output.getvalue())
        receipt = json.loads(output.getvalue())
        self.assertEqual(receipt["status"], "landed", receipt)
        self.assertEqual(receipt["landed"][0]["mode"], "serial")
        self.assertTrue(Path(receipt["landed"][0]["verify"]["evidence"]).is_file())
        self.assertEqual(self.subjects(root)[0], "T001: Demo task T001")
        self.assertEqual(self.branches(root), ["gsd-path/M001"])
        self.assertIn("status: done", (root / ".project/tasks/T001-demo.md").read_text(encoding="utf-8"))

    def test_finish_recreates_a_deleted_serial_verify_sidecar(self) -> None:
        root = self.root
        self.fixture(root, deps_t002="[T001]")
        head = self.head(root)
        subprocess.run([sys.executable, "-B", str(PROJECT_ROOT / "scripts/workflow_run.py"),
                        "prepare-task", "--repo", str(root), "--expected-head", head,
                        "--task-id", "T001", "--round-size", "1"], check=True, capture_output=True)
        subprocess.run([sys.executable, "-B", str(PROJECT_ROOT / "scripts/isolation.py"),
                        "activate-task", "--repo", str(root), "--base", head, "--task-id", "T001",
                        "--agent", "build_t001", "--task-file", ".project/tasks/T001-demo.md"],
                       check=True, capture_output=True)
        (root / "src").mkdir()
        (root / "src/app.py").write_bytes("print('hello')\n".encode("utf-8"))
        task = root / ".project/tasks/T001-demo.md"
        task.write_bytes((task.read_text(encoding="utf-8")
                          + "- 2026-10-04 — implemented src/app.py; Verify pass\n").encode("utf-8"))
        # The sidecar prepare-task created is deleted, stranding finish (issue #353).
        sidecar = dispatch_driver.isolation.sidecar_root(root, "verify", "task-t001-verify")
        shutil.rmtree(sidecar)

        receipt = self.driver(root, "finish", "--task-id", "T001")

        self.assertEqual(receipt["status"], "landed", receipt)
        self.assertEqual(receipt["landed"][0]["mode"], "serial")
        self.assertEqual(self.branches(root), ["gsd-path/M001"])
        self.assertIn("status: done", task.read_text(encoding="utf-8"))
        text = task.read_text(encoding="utf-8")
        self.assertIn("orchestrator Verify (sidecar gsd-path-verify/task-t001-verify): pass", text)

    def test_finish_reason_is_visible_when_nothing_landed_or_blocked(self) -> None:
        # Issue #469 item 6: a finish that neither lands nor records a
        # blocked entry must still carry a visible cause.
        from scripts import dispatch_driver as driver_module
        receipt = {
            "landed": [], "blocked": [], "questions": [],
            "dispatched": [], "in_flight": [], "wave": 1,
        }
        result = driver_module.finish_receipt(receipt)
        self.assertEqual(result["status"], "blocked")
        self.assertIn("reason", result)
        self.assertTrue(result["reason"])

    def test_finish_runs_again_after_a_failed_serial_verify_once_the_task_is_fixed(self) -> None:
        root = self.root
        self.fixture(root, deps_t002="[T001]")
        head = self.hand_dispatch_serial(root, "raise SystemExit(1)\n")

        failed = self.driver(root, "finish", "--task-id", "T001")

        self.assertEqual(failed["status"], "blocked", failed)
        self.assertEqual(failed["reason"], "Verify failed in the isolate")
        self.assertEqual(self.head(root), head)
        # Still broken: the same Verify failure again, not a refusal to run.
        self.assertEqual(self.driver(root, "finish", "--task-id", "T001")["reason"],
                         "Verify failed in the isolate")

        (root / "src/app.py").write_bytes("print('hello')\n".encode("utf-8"))
        receipt = self.driver(root, "finish", "--task-id", "T001")

        self.assertEqual(receipt["status"], "landed", receipt)
        records = dispatch_driver.records_root(root)
        record = json.loads((records / "T001/attempt-1/state.json").read_text(encoding="utf-8"))
        self.assertEqual((record["outcome"], record["reason"]), ("landed", None))
        self.assertEqual(dispatch_driver.attempts_used(records, "T001"), 1)
        self.assertEqual(self.subjects(root)[0], "T001: Demo task T001")
        self.assertEqual(self.branches(root), ["gsd-path/M001"])
        text = (root / ".project/tasks/T001-demo.md").read_text(encoding="utf-8")
        self.assertIn("status: done", text)
        self.assertIn("orchestrator Verify (sidecar gsd-path-verify/task-t001-verify): fail", text)
        self.assertIn("orchestrator Verify (sidecar gsd-path-verify/task-t001-verify): pass", text)

    def test_prepare_task_replaces_a_clean_verify_sidecar_left_at_an_earlier_base(self) -> None:
        root = self.root
        self.fixture(root, deps_t002="[T001]")
        sidecar = dispatch_driver.isolation.sidecar_root(root.resolve(), "verify", "task-t001-verify")

        checkpoints = itertools.count(1)

        def prepare_after_checkpoint() -> subprocess.CompletedProcess:
            # A different line for each checkpoint: two equal commits made in the same second
            # have one identity, and the sidecar base would then still be on the bound branch.
            dispatch_driver.append_log(root / ".project/tasks/T001-demo.md",
                                       f"- 2026-10-10 — orchestrator: Verify repair {next(checkpoints)}")
            run_git(root, "commit", "-qam", "build: repair T001 Verify")
            return subprocess.run(
                [sys.executable, "-B", str(PROJECT_ROOT / "scripts/workflow_run.py"), "prepare-task",
                 "--repo", str(root), "--expected-head", self.head(root), "--task-id", "T001",
                 "--round-size", "1"], capture_output=True, encoding="utf-8", errors="replace")

        (root / ".gitignore").write_bytes(b"*.log\n")
        run_git(root, "add", ".gitignore")
        self.assertEqual(prepare_after_checkpoint().returncode, 0)
        retry = prepare_after_checkpoint()
        self.assertEqual(retry.returncode, 0, retry.stdout)
        self.assertEqual(self.head(sidecar), self.head(root))

        # Only a sidecar that is proven untouched is replaced. Each state below holds something
        # that the bound branch does not have: prepare-task stops and keeps all of it.
        def write(name: str) -> None:
            (sidecar / name).write_bytes(b"work in the Verify sidecar\n")

        def commit_work() -> None:
            write("work.py")
            run_git(sidecar, "add", "work.py")
            run_git(sidecar, "commit", "-q", "-m", "work in the Verify sidecar")

        def reflog() -> str:
            return run_git(root, "reflog", "show", "--format=%H", "gsd-path-verify/task-t001-verify").stdout

        states = (
            ("gitignored file", lambda: write("build.log"), "build.log", "uncommitted files"),
            ("untracked file", lambda: write("unexpected.txt"), "unexpected.txt", "uncommitted files"),
            ("tracked change", lambda: write("fake_coder.py"), "fake_coder.py", "uncommitted files"),
            ("creation base left the bound branch", lambda: run_git(root, "reset", "-q", "--hard", "HEAD^"),
             None, "not at a commit of the bound branch"),
            ("committed work", commit_work, "work.py", "moved after its creation"),
            ("committed work that a reset removed", lambda: run_git(sidecar, "reset", "-q", "--hard", "HEAD^"),
             None, "moved after its creation"),
        )
        for state, change, name, found in states:
            with self.subTest(state=state):
                bound = self.head(root)
                change()
                kept = (sidecar / name).read_bytes() if name else None
                history = reflog()
                refused = prepare_after_checkpoint()
                try:
                    self.assertEqual(refused.returncode, 1, refused.stdout[:300])
                    reason = json.loads(refused.stdout)["reason"]
                    self.assertIn(f"Verify sidecar {sidecar} is kept: ", reason)
                    self.assertIn(found, reason)
                    self.assertEqual(reflog(), history)
                    if name:
                        self.assertEqual((sidecar / name).read_bytes(), kept)
                finally:  # back to an untouched checkout and the same bound head for the next state
                    run_git(sidecar, "checkout", "--", ".")
                    run_git(sidecar, "clean", "-fdxq")
                    run_git(root, "reset", "-q", "--hard", bound)

    def test_round_records_the_new_verify_sidecar_after_it_replaced_a_stale_one(self) -> None:
        root = self.root
        self.fixture(root, wave_t002=2)
        subprocess.run([sys.executable, "-B", str(PROJECT_ROOT / "scripts/workflow_run.py"), "prepare-task",
                        "--repo", str(root), "--expected-head", self.head(root), "--task-id", "T001",
                        "--round-size", "1"], check=True, capture_output=True)
        dispatch_driver.append_log(root / ".project/tasks/T001-demo.md",
                                   "- 2026-10-11 — orchestrator: repaired the Verify command")
        run_git(root, "commit", "-qam", "build: repair T001 Verify")
        base = self.head(root)

        receipt = self.round(root, "--wait", "60")

        self.assertEqual(receipt["status"], "done", receipt)
        record = json.loads((dispatch_driver.records_root(root) / "T001/attempt-1/state.json")
                            .read_text(encoding="utf-8"))
        self.assertEqual((record["sidecar"]["kind"], record["sidecar"]["base"]), ("verify", base))

    def test_finish_lands_natively_dispatched_parallel_tasks_from_their_isolates(self) -> None:
        root = self.root
        head = self.fixture(root)
        for task_id, task_file in (("T001", ".project/tasks/T001-demo.md"), ("T002", ".project/tasks/T002-demo.md")):
            prepared = subprocess.run(
                [sys.executable, "-B", str(PROJECT_ROOT / "scripts/workflow_run.py"), "prepare-task",
                 "--repo", str(root), "--expected-head", head, "--task-id", task_id, "--round-size", "2"],
                check=True, capture_output=True, encoding="utf-8", errors="replace")
            isolate = json.loads(prepared.stdout)["steps"][0]["result"]
            worktree = Path(isolate["worktree"])
            subprocess.run([sys.executable, "-B", str(PROJECT_ROOT / "scripts/isolation.py"),
                            "activate-task", "--repo", str(worktree), "--base", head, "--task-id", task_id,
                            "--agent", f"build_{task_id.lower()}", "--task-file", task_file,
                            "--task-branch", isolate["task_branch"]], check=True, capture_output=True)
            declared = re.search(r"^files:\n  - (.+)$", (worktree / task_file).read_text(encoding="utf-8"), re.M).group(1)
            (worktree / declared).parent.mkdir(parents=True, exist_ok=True)
            (worktree / declared).write_bytes("print('hello')\n".encode("utf-8"))
        self.assertIn("status: pending", (root / ".project/tasks/T002-demo.md").read_text(encoding="utf-8"))
        first = self.driver(root, "finish", "--task-id", "T001")
        second = self.driver(root, "finish", "--task-id", "T002")
        self.assertEqual(first["status"], "landed", first)
        self.assertEqual(second["status"], "landed", second)
        self.assertEqual([first["landed"][0]["mode"], second["landed"][0]["mode"]], ["parallel", "parallel"])
        # T002 lands on T001's commit, so its verified tree is not the landed tree: no ledger entry.
        self.assertEqual([first["landed"][0]["ledger"], second["landed"][0]["ledger"]], [True, False])
        self.assertEqual(self.subjects(root)[:2], ["T002: Demo task T002", "T001: Demo task T001"])
        self.assertEqual(self.branches(root), ["gsd-path/M001"])

    def test_parallel_landing_verify_sees_the_task_deletions(self) -> None:
        # A Verify that reads git's index must give the same answer whatever
        # the round size: coders never stage, so the isolate's real index
        # stays at the base while the working tree carries the deletion (#547).
        root = self.root
        (root / "docs").mkdir()
        (root / "docs/progress.md").write_bytes("progress\n".encode("utf-8"))
        head = self.fixture(
            root,
            files_t002="docs/progress.md",
            verify_t002='test -z "$(git ls-files docs/progress.md)" '
                        '&& d="$(mktemp -d)" && git -C "$d" init -q '
                        '&& git -C "$d" -c user.name=t -c user.email=t@example.test '
                        'commit -q --allow-empty -m scratch && rm -rf "$d"',
        )
        prepared = subprocess.run(
            [sys.executable, "-B", str(PROJECT_ROOT / "scripts/workflow_run.py"), "prepare-task",
             "--repo", str(root), "--expected-head", head, "--task-id", "T002", "--round-size", "2"],
            check=True, capture_output=True, encoding="utf-8", errors="replace")
        worktree = Path(json.loads(prepared.stdout)["steps"][0]["result"]["worktree"])
        task_file = ".project/tasks/T002-demo.md"
        subprocess.run([sys.executable, "-B", str(PROJECT_ROOT / "scripts/isolation.py"),
                        "activate-task", "--repo", str(worktree), "--base", head, "--task-id", "T002",
                        "--agent", "build_t002", "--task-file", task_file,
                        "--task-branch", json.loads(prepared.stdout)["steps"][0]["result"]["task_branch"]],
                       check=True, capture_output=True)
        (worktree / "docs/progress.md").unlink()
        receipt = self.driver(root, "finish", "--task-id", "T002")
        self.assertEqual(receipt["status"], "landed", receipt)
        self.assertEqual(receipt["landed"][0]["mode"], "parallel", receipt)
        self.assertIn(
            "docs/progress.md",
            run_git(root, "show", "--stat", "--format=", "HEAD").stdout,
        )

    def test_finish_reports_a_landed_parallel_task_when_isolate_removal_fails(self) -> None:
        root = self.root
        worktree = self.hand_dispatch_parallel(root)
        removal = dispatch_driver.isolation.IsolationError("fatal: Directory not empty")

        real_removal = dispatch_driver.isolation._remove_worktree

        def isolate_removal_only(primary: Path, destination: Path, force: bool) -> None:
            # The parallel Verify retires a sidecar before the landing; only
            # the task isolate's own removal fails.
            if destination == worktree:
                raise removal
            real_removal(primary, destination, force)

        output = io.StringIO()
        with mock.patch.object(dispatch_driver.isolation, "_remove_worktree",
                               side_effect=isolate_removal_only), \
                redirect_stdout(output):
            code = dispatch_driver.main(["finish", "--repo", str(root), "--task-id", "T001"])

        receipt = json.loads(output.getvalue())
        self.assertEqual((code, receipt["status"]), (0, "landed"), receipt)
        self.assertIn("Directory not empty", receipt["landed"][0]["cleanup_warning"])
        self.assertEqual(self.subjects(root)[0], "T001: Demo task T001")
        self.assertTrue(worktree.is_dir())
        record = dispatch_driver.records_root(root) / "T001/attempt-1/state.json"
        self.assertEqual(json.loads(record.read_text(encoding="utf-8"))["outcome"], "landed")

        # The next finish retires the isolate that the failed removal left.
        again = self.driver(root, "finish", "--task-id", "T001")
        self.assertEqual(again["status"], "landed", again)
        self.assertFalse(worktree.exists())
        self.assertEqual(self.branches(root), ["gsd-path/M001"])

    def test_next_round_names_only_the_leftover_isolate_of_a_landed_parallel_task(self) -> None:
        root = self.root
        worktree = self.hand_dispatch_parallel(root)

        real_removal = dispatch_driver.isolation._remove_worktree

        def partial_removal(primary: Path, destination: Path, force: bool) -> None:
            if destination != worktree:
                real_removal(primary, destination, force)  # the Verify sidecar retires normally
                return
            (destination / "src/app.py").unlink()
            raise dispatch_driver.isolation.IsolationError(
                f"could not delete {destination}: [WinError 145] The directory is not empty")

        output = io.StringIO()
        with mock.patch.object(dispatch_driver.isolation, "_remove_worktree", side_effect=partial_removal), \
                redirect_stdout(output):
            code = dispatch_driver.main(["finish", "--repo", str(root), "--task-id", "T001"])
        receipt = json.loads(output.getvalue())
        self.assertEqual((code, receipt["status"]), (0, "landed"), receipt)
        warning = receipt["landed"][0]["cleanup_warning"]
        self.assertIn("its isolate was not removed", warning)
        self.assertNotIn("retries", warning)
        # The warning does not know what the isolate holds, so it gives no removal advice.
        self.assertNotIn("to remove", warning)

        leftover = f"task T001 is landed; remove its leftover isolate: {worktree}"
        state = (root / ".project/STATE.md").read_bytes()
        head = self.head(root)
        stopped = self.round(root)
        self.assertEqual(stopped["status"], "blocked", stopped)
        self.assertEqual([item["reason"] for item in stopped["blocked"]], [leftover])
        # The build is not blocked: no build/blocked transition, no checkpoint.
        self.assertEqual(((root / ".project/STATE.md").read_bytes(), self.head(root)), (state, head))

        (worktree / ".git").unlink()  # the removal also deleted the Git link
        self.assertEqual(self.driver(root, "finish", "--task-id", "T001")["reason"], leftover)

        shutil.rmtree(worktree)
        again = self.driver(root, "finish", "--task-id", "T001")
        self.assertEqual(again["status"], "landed", again)
        self.assertEqual(self.branches(root), ["gsd-path/M001"])

    def test_partly_removed_isolate_of_a_task_that_did_not_land_keeps_the_recovery_block(self) -> None:
        root = self.root
        worktree = self.hand_dispatch_parallel(root)
        head = self.head(root)
        (worktree / "src/app.py").unlink()
        (worktree / ".git").unlink()

        receipt = self.driver(root, "finish", "--task-id", "T001")

        self.assertEqual((receipt["status"], receipt["reason"]), ("blocked", "recovery blocked"))
        blocked = [task for task in receipt["recover"]["tasks"] if task["verdict"] == "block"]
        self.assertEqual([task["task_id"] for task in blocked], ["T001"])
        self.assertIn("invalid sidecar worktree", blocked[0]["reason"])
        self.assertNotIn("leftover", blocked[0])
        self.assertEqual(self.head(root), head)

    def test_finish_refuses_a_deactivated_parallel_isolate(self) -> None:
        root = self.root
        head = self.fixture(root)
        prepared = subprocess.run(
            [sys.executable, "-B", str(PROJECT_ROOT / "scripts/workflow_run.py"), "prepare-task",
             "--repo", str(root), "--expected-head", head, "--task-id", "T001", "--round-size", "2"],
            check=True, capture_output=True, encoding="utf-8", errors="replace")
        isolate = json.loads(prepared.stdout)["steps"][0]["result"]
        worktree = Path(isolate["worktree"])
        isolation_cli = [sys.executable, "-B", str(PROJECT_ROOT / "scripts/isolation.py")]
        subprocess.run([*isolation_cli, "activate-task", "--repo", str(worktree), "--base", head,
                        "--task-id", "T001", "--agent", "build_t001", "--task-file", ".project/tasks/T001-demo.md",
                        "--task-branch", isolate["task_branch"]], check=True, capture_output=True)
        (worktree / "src").mkdir()
        (worktree / "src/app.py").write_bytes("print('hello')\n".encode("utf-8"))
        subprocess.run([*isolation_cli, "deactivate-task", "--repo", str(worktree), "--task-id", "T001",
                        "--task-branch", isolate["task_branch"]], check=True, capture_output=True)
        receipt = self.driver(root, "finish", "--task-id", "T001")
        self.assertEqual(receipt, {"reason": "task T001 is not an in-progress task with a recorded base",
                                   "status": "blocked"})
        self.assertEqual(self.head(root), head)
        self.assertTrue(worktree.is_dir())
        self.assertNotIn("orchestrator Verify", (worktree / ".project/tasks/T001-demo.md").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
