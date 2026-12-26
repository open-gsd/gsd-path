"""Dispatch driver: reauthorization, retries, and budgets."""
import argparse
import hashlib
import io
import json
import shutil
import subprocess
import sys
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from scripts import _common, dispatch_driver, runtime_store
from tests.test_pipeline_state import run_git
from tests.test_dispatch_driver import PROJECT_ROOT, DispatchDriverCase


class DispatchDriverReauthorizeTests(DispatchDriverCase):
    def assert_reauthorize_refused(self, root: Path, worktree: Path, message: str,
                                   run=None, code: int = 1) -> None:
        """The command refuses, and changes no ref, dispatch record, or live copy."""
        def state() -> tuple:
            records = dispatch_driver.records_root(root)
            files = [path for path in sorted(records.rglob("*")) if path.is_file() and path.name != "driver.lock"]
            copy = worktree / ".project/tasks/T001-demo.md"
            return (run_git(root, "for-each-ref").stdout, copy.read_bytes(),
                    {path.relative_to(records): path.read_bytes() for path in files})

        before = state()
        refused = (run or (lambda: self.reauthorize(root)))()
        self.assertEqual(refused.returncode, code, refused.stdout + refused.stderr)
        self.assertIn(message, refused.stderr)
        self.assertNotIn("Traceback", refused.stderr)
        self.assertEqual(state(), before)

    def test_reauthorized_parallel_task_lands_after_an_environment_failure(self) -> None:
        root = self.root
        worktree = self.fail_parallel_finish(root)
        product = (worktree / "src/app.py").read_bytes()
        self.service().touch()
        blocked = self.driver(root, "finish", "--task-id", "T001")
        self.assertEqual(blocked["reason"], "task T001 dispatch record is blocked; use round")

        reauthorized = self.reauthorize(root, reason="  The service was down.  ")
        self.assertEqual(reauthorized.returncode, 0, reauthorized.stderr)
        receipt = json.loads(reauthorized.stdout)
        self.assertEqual(receipt["reason"], "The service was down.")
        self.assertEqual(run_git(root, "rev-parse", "refs/gsd-path/task-authorizations/T001").stdout.strip(),
                         receipt["base"])
        saved = self.attempt(root)["reauthorizations"]
        self.assertEqual([item["reason"] for item in saved], ["The service was down."])
        self.assertTrue(saved[0]["at"])
        self.assert_reauthorize_refused(root, worktree, "already has an authorization")

        self.assertEqual((worktree / "src/app.py").read_bytes(), product)
        finished = self.driver(root, "finish", "--task-id", "T001")
        self.assertEqual(finished["status"], "landed", finished)
        self.assertEqual(run_git(root, "show", "HEAD:src/app.py").stdout.encode("utf-8"), product)
        self.assertEqual(self.attempt(root)["reauthorizations"], saved)
        again = self.reauthorize(root)
        self.assertNotEqual(again.returncode, 0, again.stdout)
        self.assertIn("nothing to reauthorize", again.stderr)

    def test_reauthorized_finish_still_runs_verify_and_refuses_undeclared_files(self) -> None:
        root = self.root
        worktree = self.fail_parallel_finish(root)
        head = self.head(root)
        self.assertEqual(self.reauthorize(root).returncode, 0)
        failed = self.driver(root, "finish", "--task-id", "T001")  # the service is still down
        self.assertEqual(failed["reason"], "Verify failed in the isolate", failed)
        self.assertEqual(run_git(root, "for-each-ref", "refs/gsd-path/task-authorizations/T001").stdout, "")

        self.service().touch()
        (worktree / "rogue.txt").write_text("undeclared\n", encoding="utf-8")
        self.assertEqual(self.reauthorize(root, reason="The service is up now.").returncode, 0)
        refused = self.driver(root, "finish", "--task-id", "T001")
        self.assertEqual(refused["status"], "blocked", refused)
        self.assertIn("unexpected paths: rogue.txt", refused["reason"])
        self.assertEqual(self.head(root), head)
        self.assertEqual([item["reason"] for item in self.attempt(root)["reauthorizations"]],
                         ["The service was down.", "The service is up now."])

    def test_reauthorize_refuses_a_missing_blank_or_placeholder_reason(self) -> None:
        root = self.root
        worktree = self.fail_parallel_finish(root)
        self.assert_reauthorize_refused(root, worktree, "--reason", code=2, run=lambda: self.isolation_cli(
            "activate-task", "--repo", str(root), "--task-id", "T001", "--reauthorize"))
        for reason in ("", " \t\n", "<reason>", "The <cause> broke", "n/a", "None", "TBD", "todo.", "...", "-"):
            with self.subTest(reason=reason):
                # "--reason=" keeps argparse from reading "-" as another option.
                self.assert_reauthorize_refused(root, worktree, "reauthorization reason", run=lambda: self.isolation_cli(
                    "activate-task", "--repo", str(root), "--task-id", "T001", "--reauthorize", f"--reason={reason}"))

    def edit_attempt(self, root: Path, *remove: str, **changes: object) -> None:
        path = dispatch_driver.records_root(root) / "T001/attempt-1/state.json"
        record = {key: value for key, value in self.attempt(root).items() if key not in remove}
        path.write_text(json.dumps({**record, **changes}, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    def activate(self, worktree: Path, base: str = "") -> subprocess.CompletedProcess:
        return self.isolation_cli(
            "activate-task", "--repo", str(worktree), "--base", base or self.head(worktree), "--task-id", "T001",
            "--agent", "build_t001", "--task-file", ".project/tasks/T001-demo.md",
            "--task-branch", "gsd-path-task/T001")

    def test_reauthorize_refuses_a_task_deactivated_without_a_failed_finish(self) -> None:
        root = self.root
        worktree = self.hand_dispatch_parallel(root)
        self.deactivate(worktree)
        self.assertTrue(self.attempt(root)["deactivated_at"])
        self.assert_reauthorize_refused(root, worktree, "was deactivated")

    def test_a_rejection_after_a_failed_finish_is_final_although_the_ref_is_gone(self) -> None:
        root = self.root
        worktree = self.fail_parallel_finish(root)
        self.assertNotIn("deactivated_at", self.attempt(root))  # finish's own deactivation is not a rejection
        self.deactivate(worktree)
        self.assertTrue(self.attempt(root)["deactivated_at"])
        self.assert_reauthorize_refused(root, worktree, "was deactivated")
        self.assert_reauthorize_refused(
            root, worktree, "use --reauthorize or the full retry", run=lambda: self.activate(worktree))

    def test_reauthorize_refuses_a_reauthorized_task_that_was_then_rejected(self) -> None:
        root = self.root
        worktree = self.fail_parallel_finish(root)
        self.assertEqual(self.reauthorize(root).returncode, 0)
        self.deactivate(worktree)
        self.assertEqual(run_git(root, "for-each-ref", "refs/gsd-path/task-authorizations/T001").stdout, "")
        self.assert_reauthorize_refused(root, worktree, "was deactivated")

    def test_reauthorize_refuses_a_finish_that_failed_after_its_verify_passed(self) -> None:
        root = self.root
        worktree = self.hand_dispatch_parallel(root)
        (worktree / "rogue.txt").write_text("undeclared\n", encoding="utf-8")
        failed = self.driver(root, "finish", "--task-id", "T001")
        self.assertIn("unexpected paths", failed["reason"], failed)
        self.assertNotIn("failed_finish", self.attempt(root))
        run_git(root, "update-ref", "-d", "refs/gsd-path/task-authorizations/T001")
        self.assert_reauthorize_refused(root, worktree, "no saved failed Verify")

    def test_reauthorize_accepts_a_failed_regression_verify(self) -> None:
        root = self.root
        self.hand_dispatch_parallel(root)
        with mock.patch.object(dispatch_driver.build_state, "regression_verifies",
                               return_value=[{"tasks": ["T009"], "command": f"test -f '{self.service().as_posix()}'"}]), \
                redirect_stdout(io.StringIO()) as output:
            self.assertEqual(dispatch_driver.main(["finish", "--repo", str(root), "--task-id", "T001"]), 1)
        self.assertIn("regression Verify of T009 failed", output.getvalue())
        self.assertEqual(self.reauthorize(root).returncode, 0)

    def test_reauthorize_needs_every_saved_proof_of_this_attempt(self) -> None:
        root = self.root
        worktree = self.fail_parallel_finish(root)
        verify = dispatch_driver.records_root(root) / "T001/attempt-1/verify.json"
        failed, marker = verify.read_bytes(), self.attempt(root)["failed_finish"]
        passed = json.dumps({**json.loads(failed), "exit_code": 0, "regressions": []}).encode("utf-8")
        # A record from before this update: the failed Verify was saved, but no marker.
        self.edit_attempt(root, "failed_finish")
        self.assert_reauthorize_refused(root, worktree, "no saved failed Verify")
        for changed in ({"attempt": 2}, {"base": "0" * 40}, {"verify_sha256": "0" * 64}):
            with self.subTest(changed=changed):
                self.edit_attempt(root, failed_finish={**marker, **changed})
                self.assert_reauthorize_refused(root, worktree, "no saved failed Verify")
        self.edit_attempt(root, failed_finish=marker, outcome=None)
        self.assert_reauthorize_refused(root, worktree, "no saved failed Verify")
        self.edit_attempt(root, "native", outcome="blocked")
        self.assert_reauthorize_refused(root, worktree, "dispatched by round")
        self.edit_attempt(root, native=True)
        for content in (passed, failed + b"\n"):
            verify.write_bytes(content)
            self.assert_reauthorize_refused(root, worktree, "no saved failed Verify")
        # A marker whose hash matches a passed Verify is not proof of a failure.
        verify.write_bytes(passed)
        self.edit_attempt(root, failed_finish={**marker, "verify_sha256": hashlib.sha256(passed).hexdigest()})
        self.assert_reauthorize_refused(root, worktree, "no saved failed Verify")
        self.edit_attempt(root, failed_finish=marker)
        verify.write_bytes(b"{")
        self.assert_reauthorize_refused(root, worktree, "unreadable")
        verify.unlink()
        self.assert_reauthorize_refused(root, worktree, "no saved failed Verify")
        verify.write_bytes(failed)
        self.assertEqual(self.reauthorize(root).returncode, 0)

    def test_an_older_attempts_failed_finish_does_not_count(self) -> None:
        root = self.root
        worktree = self.fail_parallel_finish(root)
        first = dispatch_driver.records_root(root) / "T001/attempt-1"
        shutil.copytree(first, first.with_name("attempt-2"))
        self.assert_reauthorize_refused(root, worktree, "no saved failed Verify")

    def test_a_reauthorized_finish_spends_the_failure_it_was_reauthorized_for(self) -> None:
        root = self.root
        worktree = self.fail_parallel_finish(root)
        self.assertEqual(self.reauthorize(root).returncode, 0)
        self.service().touch()
        (worktree / "rogue.txt").write_text("undeclared\n", encoding="utf-8")
        self.assertIn("unexpected paths", self.driver(root, "finish", "--task-id", "T001")["reason"])
        self.assertIsNone(self.attempt(root)["failed_finish"])
        run_git(root, "update-ref", "-d", "refs/gsd-path/task-authorizations/T001")
        self.assert_reauthorize_refused(root, worktree, "no saved failed Verify")

    def test_a_full_retry_keeps_the_failed_attempt_and_can_be_reauthorized_itself(self) -> None:
        root = self.root
        worktree = self.fail_parallel_finish(root)
        self.assertEqual(self.reauthorize(root).returncode, 0)
        self.edit_attempt(root, outcome=None, failed_finish=None)  # a finish that stopped before its Verify
        before = self.attempt(root)
        dispatch_driver.isolation._remove_worktree(root, worktree, True)
        run_git(root, "branch", "-D", "gsd-path-task/T001")
        run_git(root, "update-ref", "-d", "refs/gsd-path/task-authorizations/T001")
        (root / "README.md").write_text("retry base\n", encoding="utf-8")
        run_git(root, "add", "README.md")
        run_git(root, "commit", "-qm", "full retry bookkeeping")
        isolated = dispatch_driver.isolation.isolate_task(root, self.head(root), "T001", 2)
        self.assertEqual(Path(isolated["worktree"]), worktree)
        activated = self.activate(worktree)
        self.assertEqual(activated.returncode, 0, activated.stderr)

        self.assertEqual(self.attempt(root), before)  # the new base does not reuse the old evidence
        latest = dispatch_driver.latest_states(dispatch_driver.records_root(root))[0]
        self.assertEqual((latest["attempt"], latest["base"]), (2, self.head(root)))
        self.assertNotIn("reauthorizations", latest)
        (worktree / "src").mkdir(exist_ok=True)
        (worktree / "src/app.py").write_bytes(b"print('hello')\n")
        self.assertEqual(self.driver(root, "finish", "--task-id", "T001")["reason"], "Verify failed in the isolate")
        self.assertEqual(self.reauthorize(root).returncode, 0)

    def test_an_older_pinned_isolation_that_records_no_rejection_gets_no_marker(self) -> None:
        root = self.root
        worktree = self.hand_dispatch_parallel(root, "exit 1")
        with mock.patch.object(dispatch_driver.isolation, "failed_finish_marker"), \
                redirect_stdout(io.StringIO()):
            del dispatch_driver.isolation.failed_finish_marker
            self.assertEqual(dispatch_driver.main(["finish", "--repo", str(root), "--task-id", "T001"]), 1)
        self.assertEqual(self.attempt(root)["outcome"], "blocked")
        self.assert_reauthorize_refused(root, worktree, "no saved failed Verify")

    def crash_finish(self, root: Path, target: object, name: str, when) -> None:
        """Run finish in process and stop it the first time `when` accepts the call to target.name."""
        real = getattr(target, name)

        def crash(*args, **kwargs):
            if when(*args, **kwargs):
                raise KeyboardInterrupt
            return real(*args, **kwargs)

        with mock.patch.object(target, name, crash), self.assertRaises(KeyboardInterrupt):
            dispatch_driver.main(["finish", "--repo", str(root), "--task-id", "T001"])

    def test_a_crash_before_finish_clears_the_authorization_is_refused(self) -> None:
        root = self.root
        worktree = self.hand_dispatch_parallel(root, "exit 1")
        self.crash_finish(root, dispatch_driver.isolation, "deactivate_task", lambda *args: True)
        self.assertTrue((dispatch_driver.records_root(root) / "T001/attempt-1/verify.json").is_file())
        self.assert_reauthorize_refused(root, worktree, "already has an authorization")
        self.assert_reauthorize_refused(
            root, worktree, "use --reauthorize or the full retry", run=lambda: self.activate(worktree))

    def test_a_crash_or_write_error_before_the_marker_is_saved_is_refused(self) -> None:
        for error in (KeyboardInterrupt, OSError("disk full")):
            with self.subTest(error=error):
                self.root = self.root.with_name(f"repo-{type(error).__name__}")
                self.root.mkdir()
                root = self.root
                worktree = self.hand_dispatch_parallel(root, "exit 1")
                real = dispatch_driver.update_state

                def stop(state, **changes):
                    if "failed_finish" in changes:
                        raise error
                    real(state, **changes)

                with mock.patch.object(dispatch_driver, "update_state", stop), \
                        self.assertRaises((KeyboardInterrupt, OSError)):
                    dispatch_driver.main(["finish", "--repo", str(root), "--task-id", "T001"])
                self.assertEqual(
                    run_git(root, "for-each-ref", "refs/gsd-path/task-authorizations/T001").stdout, "")
                self.assertIsNone(self.attempt(root)["outcome"])
                self.assert_reauthorize_refused(root, worktree, "no saved failed Verify")
                self.assert_reauthorize_refused(
                    root, worktree, "use --reauthorize or the full retry", run=lambda: self.activate(worktree))

    def test_a_rejection_that_cannot_be_saved_keeps_the_authorization(self) -> None:
        root = self.root
        worktree = self.hand_dispatch_parallel(root)
        refs, record = run_git(root, "for-each-ref").stdout, self.attempt(root)
        with mock.patch.object(_common, "atomic_write", side_effect=OSError("disk full")), \
                redirect_stderr(io.StringIO()) as errors:
            code = dispatch_driver.isolation.main(["deactivate-task", "--repo", str(worktree), "--task-id", "T001",
                                                   "--task-branch", "gsd-path-task/T001"])
        self.assertNotEqual(code, 0)
        self.assertIn("disk full", errors.getvalue())
        self.assertEqual((run_git(root, "for-each-ref").stdout, self.attempt(root)), (refs, record))

        with dispatch_driver.acquire_lock(root):
            held = self.isolation_cli("deactivate-task", "--repo", str(worktree), "--task-id", "T001",
                                      "--task-branch", "gsd-path-task/T001")
        self.assertNotEqual(held.returncode, 0, held.stdout)
        self.assertIn("holds the lock", held.stderr)
        self.assertEqual((run_git(root, "for-each-ref").stdout, self.attempt(root)), (refs, record))

    def test_a_crash_after_the_rejection_is_saved_stays_rejected(self) -> None:
        root = self.root
        worktree = self.hand_dispatch_parallel(root)
        with mock.patch.object(dispatch_driver.isolation, "_delete_task_authorization",
                               side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            dispatch_driver.isolation.reject_task(worktree, "T001", "gsd-path-task/T001")
        self.assertTrue(self.attempt(root)["deactivated_at"])
        self.deactivate(worktree)  # the same command finishes the rejection
        self.assert_reauthorize_refused(root, worktree, "was deactivated")

    def test_deactivate_task_runs_from_a_runtime_without_the_driver(self) -> None:
        root = self.root
        worktree = self.fail_parallel_finish(root)
        runtime = self.root.parent / "runtime"
        runtime.mkdir()
        for helper in runtime_store.RUNTIME_FILES:
            shutil.copyfile(PROJECT_ROOT / "scripts" / helper, runtime / helper)
        self.assertFalse((runtime / "dispatch_driver.py").exists())
        done = subprocess.run(
            [sys.executable, "-B", str(runtime / "isolation.py"), "deactivate-task", "--repo", str(worktree),
             "--task-id", "T001", "--task-branch", "gsd-path-task/T001"],
            capture_output=True, encoding="utf-8", errors="replace")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assert_reauthorize_refused(root, worktree, "was deactivated")
        self.assert_reauthorize_refused(
            root, worktree, "installed", run=lambda: subprocess.run(
                [sys.executable, "-B", str(runtime / "isolation.py"), "activate-task", "--repo", str(root),
                 "--task-id", "T001", "--reauthorize", "--reason", "The service was down."],
                capture_output=True, encoding="utf-8", errors="replace"))

    def test_plain_activation_keeps_the_first_activation_and_its_crash_retry(self) -> None:
        root = self.root
        worktree = self.hand_dispatch_parallel(root)  # the first activation
        ref = "refs/gsd-path/task-authorizations/T001"
        records = dispatch_driver.records_root(root) / "T001"
        record = self.attempt(root)
        again = self.activate(worktree)  # stopped after its record
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertEqual({**self.attempt(root), "dispatched_at": ""}, {**record, "dispatched_at": ""})
        shutil.rmtree(records)  # stopped after its ref
        self.assertEqual(self.activate(worktree).returncode, 0)
        shutil.rmtree(records)
        run_git(root, "update-ref", "-d", ref)  # stopped after its live copy
        self.assertEqual(self.activate(worktree).returncode, 0)
        self.assertEqual(run_git(root, "rev-parse", ref).stdout.strip(), record["base"])
        self.assertEqual(self.driver(root, "finish", "--task-id", "T001")["status"], "landed")

    def test_plain_activation_refuses_a_blocked_or_rejected_attempt_at_its_base(self) -> None:
        root = self.root
        worktree = self.fail_parallel_finish(root)
        refusal = "use --reauthorize or the full retry"
        self.assert_reauthorize_refused(root, worktree, refusal, run=lambda: self.activate(worktree))
        task = worktree / ".project/tasks/T001-demo.md"
        active = task.read_bytes()
        task.write_bytes((root / ".project/tasks/T001-demo.md").read_bytes())  # a new isolate at the same base
        self.assert_reauthorize_refused(root, worktree, refusal, run=lambda: self.activate(worktree))
        task.write_bytes(active)
        (dispatch_driver.records_root(root) / "T001/attempt-1/verify.json").unlink()
        self.edit_attempt(root, outcome="blocked")
        self.assert_reauthorize_refused(root, worktree, refusal, run=lambda: self.activate(worktree))
        self.edit_attempt(root, outcome=None, deactivated_at="2026-01-01T00:00:00+00:00")
        self.assert_reauthorize_refused(root, worktree, refusal, run=lambda: self.activate(worktree))

    def test_plain_activation_backs_out_when_a_rejection_runs_at_the_same_time(self) -> None:
        root = self.root
        worktree = self.hand_dispatch_parallel(root)
        ref = "refs/gsd-path/task-authorizations/T001"
        run_git(root, "update-ref", "-d", ref)
        git, task = dispatch_driver.isolation.run_git, worktree / ".project/tasks/T001-demo.md"
        before = task.read_bytes()

        def reject_first(repo: Path, *args: str):
            if args[:2] == ("update-ref", ref):
                self.deactivate(worktree)
            return git(repo, *args)

        with mock.patch.object(dispatch_driver.isolation, "run_git", reject_first), \
                self.assertRaisesRegex(dispatch_driver.isolation.IsolationError, "use --reauthorize or the full retry"):
            dispatch_driver.isolation.activate_task(
                worktree, self.head(worktree), "T001", "build_t001", ".project/tasks/T001-demo.md",
                "gsd-path-task/T001")
        self.assertEqual(run_git(root, "for-each-ref", ref).stdout, "")
        self.assertEqual(task.read_bytes(), before)

    def test_reauthorize_refuses_a_task_that_round_dispatched(self) -> None:
        root = self.root
        self.fixture(root)
        receipt = self.round(root, "--wait", "60", mode="badverify")
        self.assertEqual(receipt["status"], "blocked", receipt)
        record = self.attempt(root)
        self.assertTrue(record["command"])
        self.assertEqual(record["mode"], "parallel")
        self.assert_reauthorize_refused(root, Path(record["worktree"]), "dispatched by round")

    def test_a_crash_after_the_reason_is_saved_creates_no_authorization(self) -> None:
        root = self.root
        self.fail_parallel_finish(root)
        ref = "refs/gsd-path/task-authorizations/T001"
        git = dispatch_driver.isolation.run_git

        def crash(repo: Path, *args: str):
            if args[:2] == ("update-ref", ref):
                self.assertEqual(self.attempt(root)["reauthorizations"][-1]["reason"], "The service was down.")
                raise KeyboardInterrupt
            return git(repo, *args)

        with mock.patch.object(dispatch_driver.isolation, "run_git", crash), self.assertRaises(KeyboardInterrupt):
            dispatch_driver.isolation.reauthorize_task(root, "T001", "The service was down.")
        self.assertEqual(run_git(root, "for-each-ref", ref).stdout, "")
        self.assertEqual(self.reauthorize(root, reason="The retry.").returncode, 0)
        self.assertEqual([item["reason"] for item in self.attempt(root)["reauthorizations"]],
                         ["The service was down.", "The retry."])

    def test_no_authorization_when_its_reason_cannot_be_saved(self) -> None:
        root = self.root
        self.fail_parallel_finish(root)
        with mock.patch.object(dispatch_driver, "save_state", side_effect=OSError("disk full")), \
                self.assertRaisesRegex(OSError, "disk full"):
            dispatch_driver.isolation.reauthorize_task(root, "T001", "The service was down.")
        self.assertEqual(run_git(root, "for-each-ref", "refs/gsd-path/task-authorizations/T001").stdout, "")
        self.assertNotIn("reauthorizations", self.attempt(root))

    def test_reauthorize_refuses_a_changed_parallel_activation(self) -> None:
        root = self.root
        worktree = self.fail_parallel_finish(root)
        task = worktree / ".project/tasks/T001-demo.md"
        task.write_text(task.read_text(encoding="utf-8").replace(
            "title: Demo task T001", "title: changed contract"), encoding="utf-8")
        self.assert_reauthorize_refused(root, worktree, "changes the task contract")

    def test_reauthorize_refuses_a_moved_parallel_branch(self) -> None:
        root = self.root
        worktree = self.fail_parallel_finish(root)
        (worktree / "extra.txt").write_text("drift\n", encoding="utf-8")
        run_git(worktree, "add", "extra.txt")
        run_git(worktree, "commit", "-q", "-m", "drift off the base")
        self.assert_reauthorize_refused(root, worktree, "moved off its base")

    def test_reauthorize_refuses_a_forged_parallel_base_or_agent(self) -> None:
        root = self.root
        worktree = self.fail_parallel_finish(root)
        task = worktree / ".project/tasks/T001-demo.md"
        original = task.read_text(encoding="utf-8")
        for old, new in ((f"base: {self.head(worktree)}", "base: " + "0" * 40),
                         ("agent: build_t001", "agent: someone_else")):
            task.write_text(original.replace(old, new), encoding="utf-8")
            self.assert_reauthorize_refused(root, worktree, "differ from its recorded activation")

    def test_reauthorize_refuses_a_settled_primary_task_and_a_held_lock(self) -> None:
        root = self.root
        worktree = self.fail_parallel_finish(root)
        task = root / ".project/tasks/T001-demo.md"
        task.write_text(task.read_text(encoding="utf-8").replace(
            "status: pending", "status: done"), encoding="utf-8")
        run_git(root, "add", "-A")
        run_git(root, "commit", "-q", "-m", "task settled")
        self.assert_reauthorize_refused(root, worktree, "nothing to reauthorize")

        run_git(root, "reset", "-q", "--hard", "HEAD^")
        with dispatch_driver.acquire_lock(root):
            self.assert_reauthorize_refused(root, worktree, "another dispatch_driver invocation holds the lock")

    def test_reauthorize_accepts_a_record_without_an_agent(self) -> None:
        root = self.root
        self.fail_parallel_finish(root)
        record_path = dispatch_driver.records_root(root) / "T001/attempt-1/state.json"
        record = json.loads(record_path.read_text(encoding="utf-8"))
        record.pop("agent")
        record_path.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        reauthorized = self.reauthorize(root)
        self.assertEqual(reauthorized.returncode, 0, reauthorized.stderr)

    def test_reauthorize_refuses_extra_flags_and_a_serial_task(self) -> None:
        root = self.root
        self.fixture(root, deps_t002="[T001]")
        self.assertEqual(self.reauthorize(root, "--agent", "build_t001").returncode, 2)
        self.hand_dispatch_serial(root, "print('hello')\n")
        self.assert_reauthorize_refused(root, root, "serial and has no authorization")
        plain = self.isolation_cli(
            "activate-task", "--repo", str(root), "--base", self.head(root), "--task-id", "T001",
            "--agent", "build_t001", "--task-file", ".project/tasks/T001-demo.md", "--reason", "Not used.")
        self.assertEqual(plain.returncode, 2, plain.stdout)


class DispatchDriverRetryTests(DispatchDriverCase):
    def test_resume_after_in_flight_does_not_cross_the_wave_boundary(self) -> None:
        root = self.root
        self.fixture(root, wave_t002=2)
        receipt = self.round(root, mode="slow")
        self.assertEqual(receipt["status"], "in-flight", receipt)
        receipt = self.round(root, "--wait", "60", mode="slow")
        self.assertEqual(receipt["status"], "done", receipt)
        self.assertEqual(receipt["wave"], 1)
        self.assertEqual([item["task"] for item in receipt["landed"]], ["T001"])
        self.assertEqual(receipt["dispatched"], [])
        self.assertIn("status: pending", (root / ".project/tasks/T002-demo.md").read_text(encoding="utf-8"))

    def test_second_question_after_an_answer_is_still_a_question(self) -> None:
        root = self.root
        self.fixture(root, deps_t002="[T001]")
        task = root / ".project/tasks/T001-demo.md"
        self.assertEqual(self.round(root, "--wait", "60", mode="question")["status"], "question")
        self.driver(root, "answer", "--task-id", "T001", "--answer", "hello")
        # The fake coder asks again only while no answer is recorded, so pre-seed a second question.
        receipt = self.round(root, "--wait", "60", mode="question2")
        self.assertEqual(receipt["status"], "question", receipt)
        self.assertIn("which file?", receipt["questions"][0]["question"])
        self.assertEqual(self.driver(root, "status")["dispatches"][0]["attempt"], 2)
        self.assertIn("Orchestrator answer: hello", task.read_text(encoding="utf-8"))

    def test_finish_recovers_a_retired_parallel_landing_without_repeating_verify(self) -> None:
        root = self.root
        self.fixture(root)
        task = root / ".project/tasks/T001-demo.md"
        receipt = self.round(root, "--wait", "60")
        self.assertEqual(receipt["status"], "done", receipt)
        landing = next(item for item in receipt["landed"] if item["task"] == "T001")
        self.assertEqual(landing["mode"], "parallel")
        record = root / ".git/gsd-path/dispatch/gsd-path-M001/T001/attempt-1/state.json"
        state = json.loads(record.read_text(encoding="utf-8"))
        self.assertFalse(Path(state["worktree"]).exists())
        state["outcome"] = None
        record.write_bytes(json.dumps(state).encode("utf-8"))
        before = task.read_bytes()
        head = self.head(root)
        receipt = self.driver(root, "finish", "--task-id", "T001")
        self.assertEqual(receipt["status"], "landed", receipt)
        self.assertEqual(receipt["landed"],
                         [{"task": "T001", "commit": landing["commit"], "recovered": True}])
        persisted = json.loads(record.read_text(encoding="utf-8"))
        self.assertEqual(persisted["outcome"], "landed")
        self.assertEqual(persisted["commit"], landing["commit"])
        self.assertEqual(task.read_bytes(), before)
        self.assertEqual(self.head(root), head)

    def test_classify_blocks_when_the_isolate_task_file_is_missing(self) -> None:
        root = self.root
        self.fixture(root, deps_t002="[T001]")
        self.assertEqual(self.round(root, "--wait", "60", mode="question")["status"], "question")
        current = dispatch_driver.Round(root, argparse.Namespace(project_dir=".project", wave=1))
        state = dispatch_driver.latest_states(current.root)[0]
        task = Path(state["worktree"]) / state["task_file"]
        task.unlink()
        self.assertFalse(current.classify(state))
        self.assertEqual(current.receipt["blocked"][0]["task_id"], "T001")
        # The OSError text shows the path repr, which doubles Windows backslashes.
        self.assertIn(repr(str(task))[1:-1], current.receipt["blocked"][0]["reason"])
        self.assertEqual(dispatch_driver.latest_states(current.root)[0]["outcome"], "blocked")

    def test_finish_refuses_a_running_child_and_a_recovered_landing_is_recorded(self) -> None:
        root = self.root
        self.fixture(root, deps_t002="[T001]")
        receipt = self.round(root, mode="slow")
        self.assertEqual(receipt["status"], "in-flight", receipt)
        refused = self.driver(root, "finish", "--task-id", "T001")
        self.assertEqual(refused["status"], "blocked")
        self.assertIn("running child", refused["reason"])
        receipt = self.round(root, "--wait", "60", mode="slow")
        self.assertEqual(receipt["status"], "done", receipt)
        # Simulate an interruption after land but before the record was updated.
        records = list((root / ".git/gsd-path/dispatch/gsd-path-M001/T001").glob("attempt-*/state.json"))
        state = json.loads(records[0].read_text(encoding="utf-8"))
        state["outcome"] = None
        records[0].write_bytes(json.dumps(state).encode("utf-8"))
        receipt = self.round(root, "--wait", "60", mode="slow")
        self.assertEqual(receipt["status"], "done", receipt)
        self.assertEqual(json.loads(records[0].read_text(encoding="utf-8"))["outcome"], "landed")

    def reset_after_failed_serial_attempt(self, root: Path) -> None:
        """Stand in for the parent's documented retry: discard the rejected patch, task back to pending."""
        run_git(root, "checkout", "--", ".")
        run_git(root, "clean", "-fdq", "--", "src")

    def activate_native_serial(self, root: Path) -> str:
        head = self.head(root)
        subprocess.run([sys.executable, "-B", str(PROJECT_ROOT / "scripts/workflow_run.py"), "prepare-task",
                        "--repo", str(root), "--expected-head", head, "--task-id", "T001", "--round-size", "1"],
                       check=True, capture_output=True)
        subprocess.run([sys.executable, "-B", str(PROJECT_ROOT / "scripts/isolation.py"), "activate-task",
                        "--repo", str(root), "--base", head, "--task-id", "T001", "--agent", "build_t001",
                        "--task-file", ".project/tasks/T001-demo.md"], check=True, capture_output=True)
        (root / "src").mkdir(exist_ok=True)
        (root / "src/app.py").write_bytes("print('hello')\n".encode("utf-8"))
        return head

    def test_finish_lands_a_native_retry_after_a_blocked_driver_attempt(self) -> None:
        root = self.root
        self.fixture(root, deps_t002="[T001]")
        self.assertEqual(self.round(root, "--wait", "60", mode="badverify")["status"], "blocked")
        self.reset_after_failed_serial_attempt(root)
        # The documented retry checkpoints the block bookkeeping, so the retry has a new base.
        dispatch_driver.append_log(root / ".project/tasks/T001-demo.md",
                                   "- 2026-09-27 — orchestrator: rejected attempt 1, Verify failed")
        run_git(root, "commit", "-am", "build: record T001 block")
        self.activate_native_serial(root)
        receipt = self.driver(root, "finish", "--task-id", "T001")
        self.assertEqual(receipt["status"], "landed", receipt)
        self.assertEqual(self.subjects(root)[0], "T001: Demo task T001")
        self.assertIn("status: done", (root / ".project/tasks/T001-demo.md").read_text(encoding="utf-8"))

    def test_finish_refuses_a_blocked_record_at_the_same_base(self) -> None:
        root = self.root
        head = self.fixture(root, deps_t002="[T001]")
        self.assertEqual(self.round(root, "--wait", "60", mode="badverify")["status"], "blocked")
        self.reset_after_failed_serial_attempt(root)
        self.assertEqual(self.activate_native_serial(root), head)
        receipt = self.driver(root, "finish", "--task-id", "T001")
        self.assertEqual(receipt, {"reason": "task T001 dispatch record is blocked; use round",
                                   "status": "blocked"})
        self.assertEqual(self.head(root), head)

    def test_attempt_limit_per_milestone_stops_for_a_person(self) -> None:
        root = self.root
        self.fixture(root, deps_t002="[T001]")
        self.assertEqual(self.round(root, "--wait", "60", mode="badverify")["status"], "blocked")
        self.reset_after_failed_serial_attempt(root)
        receipt = self.round(root, "--wait", "60", mode="badverify")
        self.assertEqual(receipt["status"], "blocked", receipt)
        self.assertEqual(receipt["dispatched"][0]["attempt"], 2)
        self.reset_after_failed_serial_attempt(root)
        receipt = self.round(root, "--wait", "60")
        self.assertEqual(receipt["status"], "blocked", receipt)
        self.assertIn("reached the attempt limit (2)", receipt["blocked"][0]["reason"])
        self.assertEqual(receipt["dispatched"], [])
        receipt = self.round(root, "--wait", "60", "--max-attempts", "3")
        self.assertEqual(receipt["status"], "done", receipt)
        self.assertEqual([item["task"] for item in receipt["landed"]], ["T001", "T002"])

    def test_native_failure_then_round_retry_stops_at_max_attempts(self) -> None:
        root = self.root
        self.fixture(root, deps_t002="[T001]")
        self.activate_native_serial(root)
        (root / "src/app.py").write_bytes(b"raise SystemExit(1)\n")
        dispatch_driver.append_log(root / ".project/tasks/T001-demo.md",
                                   "- 2026-09-27 — implemented src/app.py; Verify fail")
        receipt = self.driver(root, "finish", "--task-id", "T001")
        self.assertEqual(receipt["status"], "blocked", receipt)
        self.assertIn("Verify failed", receipt["reason"])
        records = dispatch_driver.records_root(root)
        self.assertEqual(dispatch_driver.attempts_used(records, "T001"), 1)
        self.assertEqual(json.loads((records / "T001/attempt-1/state.json").read_text(encoding="utf-8"))["outcome"],
                         "blocked")
        self.reset_after_failed_serial_attempt(root)
        receipt = self.round(root, "--wait", "60", mode="badverify")
        self.assertEqual(receipt["status"], "blocked", receipt)
        self.assertEqual(receipt["dispatched"][0]["attempt"], 2)
        self.reset_after_failed_serial_attempt(root)
        receipt = self.round(root, "--wait", "60")
        self.assertEqual(receipt["status"], "blocked", receipt)
        self.assertIn("reached the attempt limit (2)", receipt["blocked"][0]["reason"])
        self.assertEqual(receipt["dispatched"], [])

    def test_child_that_asks_then_crashes_is_a_failure_not_a_question(self) -> None:
        root = self.root
        self.fixture(root, deps_t002="[T001]")
        receipt = self.round(root, "--wait", "60", mode="questioncrash")
        self.assertEqual(receipt["status"], "blocked", receipt)
        self.assertEqual(receipt["questions"], [])
        self.assertIn("child exited 2", receipt["blocked"][0]["reason"])

    def test_budget_ledger_is_per_milestone_and_blocks_admission(self) -> None:
        root = self.root
        self.fixture(root, deps_t002="[T001]")
        budget = ("--task-limit", "3", "--session-limit", "3", "--budget-authority", "test policy")
        receipt = self.round(root, "--wait", "60", *budget, mode="claudejson")
        self.assertEqual(receipt["status"], "blocked", receipt)
        self.assertIn("token budget admit", receipt["blocked"][0]["reason"])
        self.assertEqual([item["task"] for item in receipt["landed"]], ["T001"])
        ledger = json.loads((root / ".git/gsd-path/budget/gsd-path-M001.json").read_text(encoding="utf-8"))
        self.assertEqual([row["output_tokens"] for row in ledger["observations"].values()], [3])
        # A wider session limit on the same ledger is refused: the policy is fixed per milestone.
        receipt = self.round(root, "--wait", "60", "--task-limit", "3", "--session-limit", "30",
                             "--budget-authority", "test policy", mode="claudejson")
        self.assertIn("token budget configure", receipt["blocked"][0]["reason"])

    def test_budget_rejection_leaves_dependent_pending_without_isolation(self) -> None:
        root = self.root
        self.fixture(root, deps_t002="[T001]")
        task_path = root / ".project/tasks/T002-demo.md"
        before = task_path.read_bytes()
        budget = ("--task-limit", "3", "--session-limit", "3", "--budget-authority", "test policy")
        receipt = self.round(root, "--wait", "60", *budget, mode="claudejson")
        for retry in (False, True):
            if retry:
                receipt = self.round(root, "--wait", "60", mode="claudejson")
            self.assertEqual(receipt["status"], "blocked", receipt)
            self.assertIn("token budget admit", receipt["blocked"][0]["reason"])
            fields, _ = dispatch_driver.isolation.task_frontmatter(task_path.read_text(encoding="utf-8"))
            self.assertEqual(fields["status"], "pending")
            self.assertEqual(task_path.read_bytes(), before)
            self.assertFalse((dispatch_driver.records_root(root) / "T002").exists())
            self.assertEqual(self.branches(root), ["gsd-path/M001"])
            worktrees = run_git(root, "worktree", "list", "--porcelain").stdout.splitlines()
            self.assertEqual([line for line in worktrees if line.startswith("worktree ")],
                             [f"worktree {root.resolve().as_posix()}"])  # git prints /

    def test_budget_stops_when_child_output_cannot_prove_usage(self) -> None:
        root = self.root.parent / "plain"
        root.mkdir()
        self.fixture(root, deps_t002="[T001]")
        receipt = self.round(root, "--wait", "60", "--task-limit", "50", "--session-limit", "50",
                             "--budget-authority", "test policy")
        self.assertEqual(receipt["status"], "blocked", receipt)
        self.assertIn("token budget record", receipt["blocked"][0]["reason"])
        self.assertEqual(receipt["landed"], [])
        self.assertEqual(self.driver(root, "status")["dispatches"][0]["outcome"], None)


    def test_answered_question_requires_budget_admission_without_flags(self) -> None:
        root = self.root
        self.fixture(root, deps_t002="[T001]")
        budget = ("--task-limit", "3", "--session-limit", "3", "--budget-authority", "test policy")
        receipt = self.round(root, "--wait", "60", *budget, mode="questionjson")
        self.assertEqual(receipt["status"], "question", receipt)
        self.driver(root, "answer", "--task-id", "T001", "--answer", "hello")
        receipt = self.round(root, "--wait", "60", mode="claudejson")
        self.assertEqual(receipt["status"], "blocked", receipt)
        self.assertIn("token budget admit", receipt["blocked"][0]["reason"])
        self.assertEqual(receipt["dispatched"], [])
        state = dispatch_driver.latest_states(dispatch_driver.records_root(root))[0]
        self.assertEqual(state["attempt"], 1)
        self.assertEqual(state["outcome"], "question")
        self.assertTrue(state["answered"])

    def test_question_redispatch_must_prove_its_own_usage(self) -> None:
        root = self.root
        self.fixture(root, deps_t002="[T001]")
        budget = ("--task-limit", "50", "--session-limit", "50", "--budget-authority", "test policy")
        receipt = self.round(root, "--wait", "60", *budget, mode="questionjson")
        self.assertEqual(receipt["status"], "question", receipt)
        self.driver(root, "answer", "--task-id", "T001", "--answer", "hello")
        receipt = self.round(root, "--wait", "60", *budget)
        self.assertEqual(receipt["status"], "blocked", receipt)
        self.assertIn("token budget record", receipt["blocked"][0]["reason"])
        self.assertEqual(receipt["landed"], [])
        state = dispatch_driver.latest_states(dispatch_driver.records_root(root))[0]
        self.assertEqual(state["attempt"], 2)
        self.assertFalse(state.get("usage_recorded"))

    def test_finish_records_usage_from_persisted_policy(self) -> None:
        root = self.root
        self.fixture(root, deps_t002="[T001]")
        budget = ("--task-limit", "50", "--session-limit", "50", "--budget-authority", "test policy")
        receipt = self.round(root, *budget, mode="claudejson")
        self.assertEqual(receipt["status"], "in-flight", receipt)
        deadline = time.monotonic() + 60
        while not dispatch_driver.latest_states(dispatch_driver.records_root(root))[0].get("finished_at"):
            self.assertLess(time.monotonic(), deadline, "child did not finish")
            time.sleep(0.1)
        receipt = self.driver(root, "finish", "--task-id", "T001")
        self.assertEqual(receipt["status"], "landed", receipt)
        ledger = json.loads(dispatch_driver.budget_ledger(root).read_text(encoding="utf-8"))
        self.assertEqual(list(ledger["observations"].values()),
                         [{"task": "T001", "output_tokens": 3}])

    def test_answer_does_not_erase_original_dispatch_from_attempt_limit(self) -> None:
        root = self.root
        self.fixture(root, deps_t002="[T001]")
        receipt = self.round(root, "--wait", "60", mode="question")
        self.assertEqual(receipt["status"], "question", receipt)
        self.driver(root, "answer", "--task-id", "T001", "--answer", "hello")
        receipt = self.round(root, "--wait", "60", mode="badverify")
        self.assertEqual(receipt["status"], "blocked", receipt)
        records = dispatch_driver.records_root(root)
        origins = [json.loads(path.read_text(encoding="utf-8"))["origin"]
                   for path in sorted((records / "T001").glob("attempt-*/state.json"))]
        self.assertEqual(origins, ["dispatch", "question"])
        self.assertEqual(dispatch_driver.attempts_used(records, "T001"), 1)
        self.reset_after_failed_serial_attempt(root)
        receipt = self.round(root, "--wait", "60", mode="badverify")
        self.assertEqual(receipt["status"], "blocked", receipt)
        self.assertEqual(receipt["dispatched"][0]["attempt"], 3)
        self.reset_after_failed_serial_attempt(root)
        receipt = self.round(root, "--wait", "60")
        self.assertEqual(receipt["status"], "blocked", receipt)
        self.assertIn("reached the attempt limit (2)", receipt["blocked"][0]["reason"])
        self.assertEqual(receipt["dispatched"], [])

    def test_build_evidence_receipt_lands_at_its_canonical_path(self) -> None:
        root = self.root
        self.fixture(root)
        self.assertEqual(self.round(root, "--wait", "60")["status"], "done")
        head = self.head(root)
        completed = subprocess.run(
            [sys.executable, "-B", str(PROJECT_ROOT / "scripts/workflow_run.py"), "build-evidence",
             "--repo", str(root), "--expected-head", head], capture_output=True, encoding="utf-8", errors="replace")
        self.assertEqual(completed.returncode, 0, completed.stderr)
        receipt = json.loads(completed.stdout)
        evidence = root / ".project/build/evidence.json"
        self.assertEqual(Path(receipt["steps"][-1]["evidence"]).resolve(), evidence.resolve())
        proof = json.loads(evidence.read_text(encoding="utf-8"))
        self.assertEqual(proof, receipt["steps"][0]["result"])
        self.assertEqual(sorted(entry["task"]["id"] for entry in proof["tasks"]), ["T001", "T002"])


if __name__ == "__main__":
    unittest.main()
