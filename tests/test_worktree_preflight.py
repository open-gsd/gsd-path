"""Worktree permission failures must stop the caller before it writes anything."""

import argparse
import contextlib
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scripts import dispatch_driver, integration, isolation, workflow_run
from tests import test_archive_milestone, test_dispatch_driver, test_member_round, test_member_project_verify
from tests.test_member_round import git


@contextlib.contextmanager
def deny(repo, operation="add", partial=False, diagnostic=r"fatal: .git\worktrees: Permission denied", destinations=None):
    """Refuse only this Git operation, including on Windows and as root."""
    real_git = isolation.run_git
    calls = []

    def run(checkout, *args, **kwargs):
        if checkout.resolve() == repo.resolve() and args[0] == "worktree":
            if args[1] in ("add", "remove", "prune"):
                calls.append(args[1])
            if args[1] == "add" and destinations is not None:
                destinations.append(Path(args[-2]))
            if args[1] == operation:
                if partial and Path(args[-1]).exists():
                    shutil.rmtree(args[-1])  # Git deleted the folder before the registry write failed.
                return subprocess.CompletedProcess(args, 1, "", diagnostic)
        return real_git(checkout, *args, **kwargs)

    with mock.patch.object(isolation, "run_git", side_effect=run), \
            mock.patch.object(isolation, "claude_code_version", return_value="2.1.325"):
        yield calls


def driver(root, action, *args):
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        dispatch_driver.main([action, "--repo", str(root), *args])
    return json.loads(output.getvalue())


def snapshot(repo):
    return (git(repo, "for-each-ref"), git(repo, "worktree", "list", "--porcelain"),
            git(repo, "status", "--porcelain"), {
                path.relative_to(repo): path.read_bytes()
                for directory in (repo / ".project", repo / ".git/gsd-path")
                for path in directory.rglob("*") if path.is_file()})


class WorktreePreflightTests(test_dispatch_driver.DispatchDriverCase):
    def setUp(self):
        super().setUp()
        self.root = self.root.resolve()
        self.managed = self.root.parent / "managed"
        environment = mock.patch.dict(os.environ, {"GSD_PATH_WORKTREE_ROOT": str(self.managed)})
        environment.start()
        self.addCleanup(environment.stop)

    def test_serial_prepare_runs_one_probe_for_both_steps(self):
        head = self.fixture(self.root)
        trace = self.root.parent / "trace.jsonl"
        with mock.patch.dict(os.environ, {"GIT_TRACE2_EVENT": trace.as_posix()}):
            result = workflow_run.run_workflow(self.root, "prepare-task", ".project", head, "T001", 1)
        self.assertEqual(result["status"], "complete", result.get("reason"))
        self.assertEqual(len(result["steps"]), 2)
        events = [json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()]
        adds = [event["argv"] for event in events if event["event"] == "start"
                and "worktree" in event["argv"] and "add" in event["argv"]]
        self.assertEqual(len(adds), 2, adds)
        self.assertIn("--no-checkout", adds[0])
        self.assertNotIn("--no-checkout", adds[1])
        self.assertTrue(Path(result["steps"][1]["result"]["worktree"]).is_dir())

    def test_model_exclusion_leaves_one_serial_task_before_build_entry(self):
        self.fixture(self.root, state=("plan", "done"))
        task = self.root / ".project/tasks/T002-demo.md"
        task.write_text(task.read_text(encoding="utf-8").replace(
            "id: T002", "id: T002\nmodel: unavailable", 1), encoding="utf-8")
        git(self.root, "commit", "-qam", "require explicit model capabilities for T002")
        parent = isolation.sidecar_root(self.root, "task", "T001").parent
        parent.parent.mkdir(parents=True)
        parent.write_text("unavailable", encoding="utf-8")
        receipt = self.round(self.root, "--wait", "60")
        self.assertEqual([(item["task"], item["mode"]) for item in receipt["landed"]],
                         [("T001", "serial")], receipt)
        self.assertEqual([(item["task_id"], item["code"]) for item in receipt["blocked"]],
                         [("T002", "model-selection")])
        self.assertEqual(len(receipt["dispatched"]), 1)

    def test_parallel_round_checks_task_parent_before_build_entry(self):
        head = self.fixture(self.root, state=("plan", "done"))
        parent = isolation.sidecar_root(self.root, "task", "T001").parent
        parent.parent.mkdir(parents=True)
        parent.write_text("unavailable", encoding="utf-8")
        before = snapshot(self.root)
        result = driver(self.root, "round", "--wave", "1", "--child-command", "unused")
        self.assertEqual(result["blocked"][0]["code"], "worktree-refused", result)
        self.assertIn(repr(str(parent)), result["blocked"][0]["reason"])
        self.assertEqual(result["dispatched"], [])
        self.assertEqual(self.head(self.root), head)
        self.assertEqual(snapshot(self.root), before)
        result = workflow_run.run_workflow(self.root, "prepare-task", ".project", head, "T001", 2)
        self.assertEqual(result.get("code"), "worktree-refused", result)
        self.assertEqual(snapshot(self.root), before)
        serial = workflow_run.run_workflow(self.root, "prepare-task", ".project", head, "T001", 1)
        self.assertEqual(serial["status"], "complete", serial)

    def test_localized_remove_failure_never_retries_or_prunes_other_registrations(self):
        head = self.fixture(self.root)
        stale = isolation.isolate_verify(self.root, head, "unrelated")
        shutil.rmtree(stale["worktree"])
        task = isolation.isolate_verify(self.root, head, "owned")
        folder = Path(task["worktree"])
        for missing in (False, True):
            if missing:
                shutil.rmtree(folder)
            before = snapshot(self.root)
            with deny(self.root, "remove", diagnostic="fatal: Zugriff verweigert") as calls:
                with self.assertRaisesRegex(isolation.IsolationError, "Zugriff verweigert"):
                    if missing:
                        isolation.ensure_verify_sidecar(self.root, head, task["branch"])
                    else:
                        isolation.retire(self.root, folder, task["branch"], False)
                self.assertEqual(calls, ["remove"])
                self.assertEqual(snapshot(self.root), before)

    def test_round_entry_accepts_pinned_regression_source_formats(self):
        self.fixture(self.root, wave_t002=2, files_t002="src/app.py", verify_t002="test -f src/app.py")
        first = self.root / ".project/tasks/T001-demo.md"
        first.write_bytes(first.read_text(encoding="utf-8").replace(
            "\n## Log", "\nHeavy: yes\n\n## Log").encode("utf-8"))
        git(self.root, "commit", "-qam", "mark the earlier Verify heavy")
        self.assertEqual(self.round(self.root, "--wait", "60")["status"], "done")
        state = dispatch_driver.build_state
        earlier, _ = state._load_tasks(self.root, ".project", self.root / ".project")
        wave = dispatch_driver.Round(self.root, argparse.Namespace(project_dir=".project", wave=2))
        for record, heavy in ((earlier, True), ((earlier, [], None), True),
                              ((earlier, [], "T002"), False), ((earlier, [], None, earlier.verify), True),
                              ((earlier, [], "T002", "", []), False)):
            with self.subTest(record=record), mock.patch.object(state, "_regression_sources", return_value=[record]):
                candidates = list(wave.entry_candidates([]))
                self.assertEqual([(task["id"], task["verify_heavy"]) for task in candidates], [("T002", heavy)])
                self.assertEqual(list(wave.entry_candidates([{"task_id": "T001"}])), [])
                with deny(self.root) as calls:
                    receipt = driver(self.root, "round", "--wave", "2", "--child-command", "unused")
                self.assertEqual(receipt["blocked"][0]["code"], "worktree-refused", receipt)
                self.assertEqual(calls, ["add"])

    def test_pinned_cli_keeps_product_steps_and_host_cleanup_check(self):
        root = self.root
        self.fixture(root)
        runtime = root.parent / "runtime"
        runtime.mkdir()
        (runtime / "isolation.py").write_text(
            'import json, sys\n'
            'def probe_worktree(primary): return {"status": "ok"}\n'
            'def main(argv): print(json.dumps({"mode": "serial", "pinned": argv[0]}))\n'
            'if __name__ == "__main__": main(sys.argv[1:])\n', encoding="utf-8")
        control = root / ".gsd-path"
        control.mkdir(exist_ok=True)
        (control / "runtime.json").write_text("{}", encoding="utf-8")
        (control / "status_runtime.py").write_text(f"print({str(runtime)!r})", encoding="utf-8")
        command = """
import json, sys
from pathlib import Path
from scripts import dispatch_driver as driver
root = Path(sys.argv[1])
driver._activate_pinned_runtime(root)
receipt = {"steps": []}
try:
    driver.check_worktree(root, receipt)
except driver.DriverStop:
    pass
print(json.dumps([receipt["steps"][0]["result"], driver.workflow_run.run_workflow(
    root, "prepare-task", ".project", sys.argv[2], "T001", 1)]))
"""

        def prepare():
            return json.loads(subprocess.check_output(
                [sys.executable, "-B", "-c", command, str(root), self.head(root)], encoding="utf-8"))

        probe, result = prepare()
        self.assertEqual(probe["status"], "ok")
        self.assertIn("worktree", probe)
        self.assertEqual(result["status"], "complete", result)
        self.assertEqual([step["result"]["pinned"] for step in result["steps"]],
                         ["isolate-task", "isolate-verify"])
        branch = "gsd-path-verify/probe-0-abcdef12"
        git(root, "branch", branch)
        before = snapshot(root)
        probe, result = prepare()
        self.assertEqual(probe["status"], "ok", probe)
        self.assertEqual(result["status"], "complete", result)
        self.assertEqual([step["result"]["pinned"] for step in result["steps"]],
                         ["isolate-task", "isolate-verify"])
        self.assertEqual(snapshot(root), before)

    def test_parallel_activation_and_reauthorization_use_primary_placement(self):
        head = self.fixture(self.root)
        task = isolation.isolate_task(self.root, head, "T001", 2)
        checkout = Path(task["worktree"])
        verify = checkout.parent.parent / "verify"
        verify.write_text("unavailable", encoding="utf-8")
        alternate = self.root.parent / "alternate"
        before = snapshot(self.root), snapshot(checkout)
        with mock.patch.dict(os.environ, {"GSD_PATH_WORKTREE_ROOT": str(alternate)}):
            for args in (["--base", head, "--agent", "build_t001", "--task-file",
                          ".project/tasks/T001-demo.md", "--task-branch", task["task_branch"]],
                         ["--reauthorize", "--reason", "service unavailable"]):
                result = self.isolation_cli("activate-task", "--repo", str(checkout), "--task-id", "T001", *args)
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn(repr(str(verify)), result.stderr)
                self.assertIn("worktree creation was refused", result.stderr)
                self.assertEqual((snapshot(self.root), snapshot(checkout)), before)
                self.assertFalse(alternate.exists())

    def test_inspection_stops_before_staging_and_before_collection(self):
        root = self.root
        self.fixture(root, state=("inspect", "active"))
        (root / "README.md").write_text("Product.\n", encoding="utf-8")
        git(root, "add", ".")
        git(root, "commit", "-qm", "docs")
        head = self.head(root)
        before = snapshot(root)
        with deny(root) as calls, mock.patch.object(tempfile, "mkdtemp", wraps=tempfile.mkdtemp) as staging:
            result = workflow_run.run_workflow(root, "prepare-inspect", ".project", head)
        self.assertEqual(result.get("code"), "worktree-refused", result.get("reason"))
        self.assertEqual(calls, ["add"])
        self.assertFalse(staging.called)
        self.assertEqual(snapshot(root), before)
        self.assertFalse(self.managed.exists())
        prepared = workflow_run.run_workflow(root, "prepare-inspect", ".project", head)
        self.assertEqual(prepared["status"], "complete", prepared.get("reason"))
        receipt = Path(prepared["inspection"]["receipt_file"])
        self.addCleanup(shutil.rmtree, receipt.parent)
        before = snapshot(root)
        with deny(root) as calls:
            result = workflow_run.run_workflow(root, "finish-inspect", ".project", head,
                                               inspection=receipt, mapper_reviewed=True)
        self.assertEqual(result.get("code"), "worktree-refused", result.get("reason"))
        self.assertEqual(calls, ["add"])
        self.assertEqual(snapshot(root), before)

    def test_verify_and_finish_do_not_claim_a_sidecar_or_change_an_attempt(self):
        root = self.root
        worktree = self.hand_dispatch_parallel(root, "python3 src/app.py")
        before = snapshot(root)
        for action in ("verify", "finish"):
            with self.subTest(action=action), deny(root) as calls:
                result = driver(root, action, "--task-id", "T001")
                self.assertEqual(result.get("code"), "worktree-refused", result.get("reason"))
                self.assertEqual(calls, ["add"])
                self.assertEqual(snapshot(root), before)
                self.assertFalse(list(self.managed.rglob("*.lock")))
                self.assertTrue((worktree / "src/app.py").is_file())
        self.assertEqual(driver(root, "verify", "--task-id", "T001")["status"], "pass")
        self.assertEqual(driver(root, "finish", "--task-id", "T001")["status"], "landed")

    def test_direct_isolation_activation_and_retirement_stop_before_writes(self):
        head = self.fixture(self.root)
        checkout = isolation.isolate_verify(self.root, head, "preserved")
        before = snapshot(self.root)
        for action, args in (
            ("isolate-task", ["--task-id", "T001", "--base", head, "--round-size", "1"]),
            ("isolate-task", ["--task-id", "T001", "--base", head, "--round-size", "2"]),
            ("isolate-verify", ["--name", "test", "--base", head]),
            ("activate-task", ["--task-id", "T001", "--base", head, "--agent", "build_t001",
                               "--task-file", ".project/tasks/T001-demo.md"]),
            ("retire", ["--worktree", checkout["worktree"], "--branch", checkout["branch"]]),
        ):
            with self.subTest(action=action, args=args), deny(self.root) as calls, \
                    contextlib.redirect_stderr(io.StringIO()) as stderr, contextlib.redirect_stdout(io.StringIO()):
                code = isolation.main([action, "--repo", str(self.root), *args])
                self.assertEqual(code, 1)
                self.assertIn("worktree creation was refused", stderr.getvalue())
                self.assertEqual(calls, ["add"])
                self.assertEqual(snapshot(self.root), before)
                self.assertTrue(Path(checkout["worktree"]).exists())

    def test_real_sidecar_refusal_does_not_retry_or_delete_the_folder(self):
        head = self.fixture(self.root)
        checkout = isolation.isolate_verify(self.root, head, "kept")
        folder = Path(checkout["worktree"])
        before = snapshot(self.root)
        with deny(self.root, "remove") as calls, self.assertRaises(isolation.IsolationError) as raised:
            isolation._remove_worktree(self.root, folder, False)
        self.assertIn(str(folder), str(raised.exception))
        self.assertEqual(calls, ["remove"])
        self.assertEqual(snapshot(self.root), before)
        self.assertTrue(folder.is_dir())

    def test_missing_verify_checkout_cannot_trigger_global_prune_on_denial(self):
        head = self.fixture(self.root)
        checkout = isolation.isolate_verify(self.root, head, "gone")
        folder = Path(checkout["worktree"])
        shutil.rmtree(folder)
        before = snapshot(self.root)
        with deny(self.root, "remove") as calls, self.assertRaises(isolation.IsolationError) as raised:
            isolation.ensure_verify_sidecar(self.root, head, checkout["branch"])
        self.assertIn(str(folder), str(raised.exception))
        self.assertEqual(calls, ["remove"])
        self.assertEqual(snapshot(self.root), before)

    def test_refused_removal_does_not_block_a_fresh_check(self):
        self.fixture(self.root)
        for partial in (False, True):
            with self.subTest(partial=partial), deny(self.root, "remove", partial) as calls:
                result = isolation.probe_worktree(self.root)
                self.assertEqual(result["stage"], "removal")
                self.assertEqual(calls, ["add", "remove"])
                entry = next((self.root / ".git/worktrees").iterdir())
                folder = Path((entry / "gitdir").read_text(encoding="utf-8").strip()).parent
                self.assertEqual(folder.exists(), not partial)
                self.assertIn(str(entry), result["message"])
                self.assertIn(str(folder), result["message"])
                self.assertIn("missing" if partial else "present", result["message"])
                again = isolation.probe_worktree(self.root)
                self.assertEqual(again["stage"], "removal")
                self.assertIn(str(entry), again["message"])
                self.assertEqual(calls.count("add"), 2)
                self.assertNotIn("prune", calls)
            self.assertEqual(isolation.probe_worktree(self.root)["status"], "ok")
            self.assert_no_probes()

    def assert_no_probes(self):
        self.assertEqual(git(self.root, "worktree", "list", "--porcelain").count("worktree "), 1)
        self.assertEqual(git(self.root, "branch", "--list", "gsd-path-verify/probe-*"), "")
        self.assertFalse(any(self.managed.rglob("*probe-*")))

    def round_command(self):
        return ["round", "--repo", str(self.root), "--wave", "1", "--wait", "60",
                "--child-command", f"{sys.executable} {self.root / 'fake_coder.py'}"]

    @unittest.skipIf(os.name == "nt", "POSIX signal delivery")
    def test_sigterm_during_round_with_another_probe(self):
        self.interrupt_round(signal.SIGTERM)

    @unittest.skipIf(os.name == "nt", "POSIX signal delivery")
    def test_sigint_during_round_with_another_probe(self):
        self.interrupt_round(signal.SIGINT)

    def interrupt_round(self, sig):
        self.fixture(self.root, state=("plan", "done"))
        # Pause after Git actually registers the checkout. Another invocation
        # must clean up a dead probe without touching the live one.
        script = """
from scripts import dispatch_driver, isolation
import sys
real = isolation.run_git
def pause(repo, *args, **kwargs):
    result = real(repo, *args, **kwargs)
    if args[:2] == ("worktree", "add") and not result.returncode:
        print(args[-2], flush=True)
        sys.stdin.readline()
    return result
isolation.run_git = pause
sys.exit(dispatch_driver.main())
"""
        command = [sys.executable, "-B", "-c", script, *self.round_command()]
        with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True) as process:
            try:
                path = Path(process.stdout.readline().strip())
                self.assertTrue((path / ".git").is_file())
                stale = path.with_name("probe-0-7e7e7e7e")
                isolation.create_named_worktree(self.root, "gsd-path-verify/" + stale.name, stale,
                                                self.head(self.root), checkout=False)
                self.assertEqual(isolation.probe_worktree(self.root)["status"], "ok")
                self.assertFalse(stale.exists())
                self.assertTrue((path / ".git").is_file())
            finally:
                process.send_signal(sig)
                process.communicate(timeout=20)
        self.assertNotEqual(process.returncode, 0)
        result = self.round(self.root, "--wait", "60")
        self.assertEqual(len(result["landed"]), 2, result)
        self.assert_no_probes()

    def test_interrupted_between_reservation_and_add(self):
        self.fixture(self.root)
        original = isolation.run_git

        def interrupt(repo, *args, **kwargs):
            if args[:2] == ("worktree", "add"):
                raise KeyboardInterrupt
            return original(repo, *args, **kwargs)

        with mock.patch.object(isolation, "run_git", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            isolation.probe_worktree(self.root)
        self.assertTrue(git(self.root, "branch", "--list", "gsd-path-verify/probe-*"))
        self.assertEqual(isolation.probe_worktree(self.root)["status"], "ok")
        self.assert_no_probes()

    @unittest.skipUnless(sys.platform == "darwin", "macOS Seatbelt")
    def test_round_retries_after_real_registry_removal_denial(self):
        self.fixture(self.root, state=("plan", "done"))
        profile = (f'(version 1)(allow default)(deny file-write-unlink (regex #"^{self.root}'
                   '/.git/worktrees/[^/]+/(gitdir|HEAD|commondir)$"))')
        command = [sys.executable, "-B", str(test_dispatch_driver.SCRIPT), *self.round_command()]
        environment = dict(os.environ, FAKE_MODE="ready")
        denied = subprocess.run(["/usr/bin/sandbox-exec", "-p", profile, *command], capture_output=True,
                                text=True, env=environment)
        failure = json.loads(denied.stdout)
        self.assertEqual(failure["blocked"][0]["code"], "worktree-refused", failure)
        self.assertIn("failed to delete", failure["blocked"][0]["reason"])
        self.assertEqual(failure["dispatched"], [])
        retried = subprocess.run(command, capture_output=True, text=True, env=environment)
        result = json.loads(retried.stdout)
        self.assertEqual(len(result["landed"]), 2, result)
        self.assert_no_probes()

    def test_cleanup_preserves_other_checkouts_and_added_files(self):
        self.fixture(self.root)
        for name, parent in (("probe-0-aabbccdd", self.root.parent / "other"),
                             ("probe-0-11223344", isolation.sidecar_root(self.root, "verify", "unused").parent),
                             (f"probe-{os.getpid()}-99887766", self.root.parent / "reused")):
            folder = parent / name
            git(self.root, "worktree", "add", "--no-checkout", "-b", "gsd-path-verify/" + name, str(folder))
            if name.endswith("11223344"):
                (folder / "notes").write_text("unfinished", encoding="utf-8")
        before = snapshot(self.root)
        self.assertEqual(isolation.probe_worktree(self.root)["status"], "ok")
        self.assertEqual(snapshot(self.root), before)
        self.assertEqual(next(self.managed.rglob("notes")).read_text(encoding="utf-8"), "unfinished")

    def test_probe_keeps_files_added_while_it_runs(self):
        self.fixture(self.root)
        original = isolation.create_named_worktree
        notes = []

        def add(*args, **kwargs):
            original(*args, **kwargs)
            note = args[2] / "notes"
            note.write_bytes(b"unfinished work")
            notes.append(note)

        with mock.patch.object(isolation, "create_named_worktree", side_effect=add):
            first = isolation.probe_worktree(self.root)
        self.assertEqual(first["stage"], "removal")
        self.assertIn(str(notes[0].parent), first["message"])
        self.assertEqual(isolation.probe_worktree(self.root)["status"], "ok")
        self.assertEqual(notes[0].read_bytes(), b"unfinished work")

    def test_missing_registry_head_does_not_block_or_hide_the_old_location(self):
        self.fixture(self.root)
        with deny(self.root, "remove", partial=True):
            first = isolation.probe_worktree(self.root)
        self.assertEqual(first["stage"], "removal")
        entry = next((self.root / ".git/worktrees").iterdir())
        folder = Path((entry / "gitdir").read_text(encoding="utf-8").strip()).parent
        (entry / "HEAD").unlink()
        with deny(self.root, "remove"):
            again = isolation.probe_worktree(self.root)
        self.assertEqual(again["stage"], "removal")
        self.assertIn(str(entry), again["message"])
        self.assertIn(str(folder), again["message"])
        self.assertEqual(isolation.probe_worktree(self.root)["status"], "ok")
        self.assert_no_probes()

    def test_only_the_dead_empty_registration_is_reclaimed(self):
        head = self.fixture(self.root)
        parent = isolation.sidecar_root(self.root, "verify", "unused").parent
        worker = subprocess.Popen([sys.executable, "-B", "-c", "import sys; sys.stdin.read()"],
                                  stdin=subprocess.PIPE)
        try:
            # A reused PID cannot establish abandonment. An ordinary checkout can
            # have exactly the same branch format, but has an index.
            for name, empty in (("probe-0-00000111", True), (f"probe-{worker.pid}-00000222", True),
                                ("probe-0-00000333", False)):
                isolation.create_named_worktree(self.root, "gsd-path-verify/" + name, parent / name,
                                                head, checkout=not empty)
            result = isolation.probe_worktree(self.root)
            self.assertEqual(result["status"], "ok", result)
            self.assertFalse((parent / "probe-0-00000111").exists())
            self.assertTrue((parent / f"probe-{worker.pid}-00000222/.git").is_file())
            self.assertTrue((parent / "probe-0-00000333/fake_coder.py").is_file())
        finally:
            worker.communicate(timeout=15)

    @unittest.skipUnless(sys.platform == "darwin" or os.name == "nt", "requires Seatbelt or Windows locking")
    def test_temporary_access_denial_during_folder_deletion(self):
        head = self.fixture(self.root)
        folder = Path(isolation.isolate_verify(self.root, head, "busy")["worktree"])
        file = folder / "fake_coder.py"
        run = isolation.run_git
        removals = []

        def busy(repo, *args, **kwargs):
            if args[:2] != ("worktree", "remove"):
                return run(repo, *args, **kwargs)
            if not removals:
                if os.name == "nt":
                    with file.open("rb"):
                        result = run(repo, *args, **kwargs)
                else:
                    profile = f'(version 1)(allow default)(deny file-write-unlink (literal "{file}"))'
                    result = subprocess.run(["/usr/bin/sandbox-exec", "-p", profile, "git", *args], cwd=repo,
                                            capture_output=True, text=True, env=dict(os.environ, LC_ALL="C"))
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("failed to delete", result.stderr)
            else:
                result = run(repo, *args, **kwargs)
            removals.append(result)
            return result

        with mock.patch.object(isolation, "run_git", side_effect=busy):
            isolation._remove_worktree(self.root, folder, True)
        self.assertEqual(len(removals), 2)
        self.assertFalse(folder.exists())
        self.assertNotIn(str(folder), git(self.root, "worktree", "list", "--porcelain"))

    def test_unavailable_checkout_directory_explains_recovery(self):
        self.fixture(self.root)
        parent = isolation.sidecar_root(self.root, "verify", "unused").parent
        parent.parent.mkdir(parents=True)
        parent.write_bytes(b"occupied")
        result = isolation.probe_worktree(self.root)
        self.assertIn("GSD_PATH_WORKTREE_ROOT", result["message"])
        self.assertIn("build is unchanged", result["message"])
        self.assertEqual(parent.read_bytes(), b"occupied")

    def test_full_disk_requires_free_space_not_permissions(self):
        self.fixture(self.root)
        with mock.patch.object(Path, "mkdir", side_effect=OSError(28, os.strerror(28))):
            result = isolation.probe_worktree(self.root)
        self.assertIn("disk is full", result["message"])
        self.assertIn("Free space", result["message"])
        self.assertNotIn("Allow Git", result["message"])

    def test_older_half_retired_checkout_is_reported_and_preserved(self):
        head = self.fixture(self.root)
        old = isolation.isolate_verify(self.root, head, "task-t001-verify")
        folder = Path(old["worktree"])
        shutil.rmtree(folder)
        before = snapshot(self.root)
        with deny(self.root) as calls:
            result = isolation.probe_worktree(self.root)
        self.assertEqual(calls, ["add"])
        self.assertIn(str(folder), result["message"])
        self.assertIn(str(self.root / ".git/worktrees" / folder.name), result["message"])
        self.assertIn(old["branch"], result["message"])
        self.assertIn("allowWrite", result["message"])
        self.assertIn("same command", result["message"])
        self.assertEqual(snapshot(self.root), before)

    def test_detached_lookalike_does_not_block_a_new_probe(self):
        self.fixture(self.root)
        for kind in ("verify", "bound", "task"):
            path = self.managed / kind / "probe-0-aaaaaaaa"
            git(self.root, "worktree", "add", "--detach", "--no-checkout", str(path), "HEAD")
            shutil.rmtree(path)
            before = snapshot(self.root)
            with deny(self.root) as calls:
                result = isolation.probe_worktree(self.root)
            self.assertEqual(result["status"], "refused")
            self.assertEqual(calls, ["add"])
            self.assertEqual(snapshot(self.root), before)
            git(self.root, "worktree", "remove", "--force", str(path))

    def test_unowned_branch_alone_is_preserved_without_blocking(self):
        self.fixture(self.root)
        branch = "gsd-path-verify/probe-0-abcdef12"
        git(self.root, "branch", branch)
        before = snapshot(self.root)
        result = isolation.probe_worktree(self.root)
        self.assertEqual(result["status"], "ok", result)
        self.assertEqual(snapshot(self.root), before)


class IntegrationPreflightTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        self.managed = root / "managed"
        environment = mock.patch.dict(os.environ, {"GSD_PATH_WORKTREE_ROOT": str(self.managed)})
        environment.start()
        self.addCleanup(environment.stop)
        self.fixture = test_archive_milestone.ArchiveMilestoneTests()
        self.repo, self.remote = root / "primary", root / "origin.git"
        self.repo.mkdir()
        self.fixture.make_publishable_bound_repo(self.repo, self.remote)

    def test_direct_refusal_before_placement_merge_or_publication(self):
        archive, _ = self.fixture.ship_canonical_bound(self.repo)
        parent = integration.integration_names(self.repo, archive)[1].parent
        before = snapshot(self.repo), git(self.remote, "for-each-ref")
        diagnostic = "fatal: could not create directory of '.git/worktrees/probe': Operation not permitted"
        destinations = []
        with deny(self.repo, diagnostic=diagnostic, destinations=destinations) as calls, \
                mock.patch.object(integration, "run_git", isolation.run_git), \
                self.assertRaises(integration.ArchiveError) as error:
            integration.integrate(self.repo, "demo")
        message = str(error.exception)
        self.assertIn("worktree creation was refused", message)
        self.assertIn("pin Claude Code below 2.1.325", message)
        self.assertIn("approved terminal", message)
        self.assertNotIn("build is unchanged", message)
        self.assertEqual(calls, ["add"])
        self.assertEqual(destinations[0].parent, parent)
        self.assertFalse(self.managed.exists())
        self.assertEqual((snapshot(self.repo), git(self.remote, "for-each-ref")), before)

    def test_interrupted_checkout_is_preserved_when_probe_removal_fails(self):
        archive, _ = self.fixture.ship_canonical_bound(self.repo)
        landed = integration.integrate(self.repo, "demo")
        branch, holder = integration.integration_names(self.repo, archive)
        git(self.repo, "worktree", "add", "-qb", branch, str(holder), landed["integrate"])
        before = snapshot(holder), git(self.remote, "for-each-ref")
        with deny(self.repo, "remove") as calls, mock.patch.object(integration, "run_git", isolation.run_git), \
                self.assertRaisesRegex(integration.ArchiveError, "worktree removal was refused") as error:
            integration.integrate(self.repo, "demo")
        self.assertEqual(calls, ["add", "remove"])
        self.assertIn("Left in place", str(error.exception))
        self.assertEqual(snapshot(holder)[2:], before[0][2:])
        self.assertEqual(integration.registered_worktree(self.repo, branch), holder)
        self.assertEqual(git(self.remote, "for-each-ref"), before[1])
        self.assertEqual(integration.integrate(self.repo, "demo"), landed)
        self.assertFalse(holder.exists())
        self.assert_no_probes()

    def assert_no_probes(self):
        self.assertEqual(git(self.repo, "worktree", "list", "--porcelain").count("worktree "), 1)
        self.assertEqual(git(self.repo, "branch", "--list", "gsd-path-verify/probe-*"), "")
        self.assertFalse(any(self.managed.rglob("probe-*")))

    def test_one_direct_probe_none_on_retry_or_pull_request(self):
        self.fixture.ship_canonical_bound(self.repo)
        with deny(self.repo, "never") as calls:
            first = integration.integrate(self.repo, "demo")
        self.assert_no_probes()
        with deny(self.repo) as retry:
            self.assertEqual(integration.integrate(self.repo, "demo"), first)
        self.assertEqual(retry, [])

        repo = self.repo.parent / "pull"
        repo.mkdir()
        self.fixture.make_publishable_bound_repo(repo, repo.parent / "pull.git")
        self.fixture.enable_pull_request_integration(repo)
        _, ship = self.fixture.ship_canonical_bound(repo)
        api = self.fixture.github_api([self.fixture.awaiting_merge_pull(ship)])
        with deny(repo) as pull, mock.patch.object(integration, "github_repository", return_value="open-gsd/demo"), \
                mock.patch.object(integration, "run_command", side_effect=api):
            self.assertEqual(integration.integrate(repo, "demo")["status"], "awaiting-merge")
        self.assertEqual(pull, [])
        self.assertEqual(calls, ["add", "remove"])


class MemberPreflightTests(unittest.TestCase):
    fixture = test_member_round.MemberRoundTests.fixture
    head = test_member_round.MemberRoundTests.head
    setUp = test_member_round.MemberRoundTests.setUp

    def test_member_round_checks_both_parents_before_locking(self):
        with mock.patch.dict(os.environ, {"GSD_PATH_WORKTREE_ROOT": str(self.workspace)}):
            for kind in ("task", "bound"):
                parent = isolation.sidecar_root(self.member, kind, "example").parent
                parent.parent.mkdir(parents=True, exist_ok=True)
                parent.write_text("unavailable", encoding="utf-8")
                before = snapshot(self.root), snapshot(self.member)
                result = driver(self.root, "round", "--wave", "1", "--child-command", "unused")
                self.assertEqual(result["blocked"][0]["code"], "worktree-refused", result)
                self.assertIn(repr(str(parent)), result["blocked"][0]["reason"])
                self.assertEqual((snapshot(self.root), snapshot(self.member)), before)
                parent.unlink()

    def test_member_refusal_precedes_build_entry_and_dispatch(self):
        before = snapshot(self.root), snapshot(self.member)
        with mock.patch.dict(os.environ, {"GSD_PATH_WORKTREE_ROOT": str(self.workspace)}), \
                deny(self.member) as calls:
            with mock.patch.object(dispatch_driver, "spawn", side_effect=dispatch_driver.DriverStop("started")):
                result = driver(self.root, "round", "--wave", "1", "--child-command", "unused")
            self.assertEqual(result["blocked"][0].get("code"), "worktree-refused")
            self.assertEqual(result["dispatched"], [])
            self.assertIn(str(self.member), result["blocked"][0]["reason"])
            self.assertEqual((snapshot(self.root), snapshot(self.member)), before)
            self.assertFalse(self.workspace.exists())

    def test_member_prepare_checks_the_member_checkout(self):
        from scripts import pipeline_state
        pipeline_state.transition_state(
            self.root, {"phase": "plan", "status": "done", "branch": "gsd-path/M001", "archive": None},
            {"phase": "build", "status": "active"}, "build started")
        git(self.root, "add", ".")
        git(self.root, "commit", "-qm", "build started")
        before = snapshot(self.root), snapshot(self.member)
        with mock.patch.dict(os.environ, {"GSD_PATH_WORKTREE_ROOT": str(self.workspace)}), deny(self.member) as calls:
            result = workflow_run.run_workflow(self.root, "prepare-task", ".project", self.head(self.root),
                                               "T002", 1)
            self.assertEqual(result.get("code"), "worktree-refused", result.get("reason"))
            self.assertEqual(calls, ["add"])
            self.assertEqual((snapshot(self.root), snapshot(self.member)), before)


class FinalPreflightTests(unittest.TestCase):
    fixture = test_member_project_verify.MemberProjectVerifyTests.fixture
    setUp = test_member_project_verify.MemberProjectVerifyTests.setUp

    def test_final_member_probe_uses_coordinator_parent_and_member_registry(self):
        unused = isolation.sidecar_root(self.member, "verify", "unused").parent
        unused.parent.mkdir(parents=True)
        unused.write_text("unavailable", encoding="utf-8")
        parent = isolation.sidecar_root(self.root, "verify", "project-verify").parent
        destinations = []
        with deny(self.member, destinations=destinations) as calls:
            result = workflow_run.run_workflow(self.root, "prepare-final", ".project", self.head)
        self.assertEqual(result.get("code"), "worktree-refused", result)
        self.assertEqual(calls, ["add"])
        self.assertEqual(destinations[0].parent, parent)
        self.assertIn(str(self.member), result["reason"])
        self.assertEqual(unused.read_text(encoding="utf-8"), "unavailable")
        self.assertFalse(parent.exists())

    def test_final_checks_all_registries_before_writing_review_or_ledger(self):
        before = snapshot(self.root), snapshot(self.member)
        real_run = subprocess.run

        def run(command, **kwargs):
            # The fixture supplies a reviewed project, without the unrelated task landing history.
            if len(command) > 2 and str(command[2]).endswith("build_state.py"):
                return subprocess.CompletedProcess(command, 0, "{}", "")
            return real_run(command, **kwargs)

        for repo in (self.root, self.member):
            with self.subTest(repo=repo), deny(repo) as calls, mock.patch.object(subprocess, "run", side_effect=run):
                result = workflow_run.run_workflow(self.root, "prepare-final", ".project", self.head, rerun=True)
                self.assertEqual(result.get("code"), "worktree-refused", result.get("reason"))
                self.assertIn(str(repo), result["reason"])
                self.assertEqual(calls, ["add"])
                self.assertFalse((self.root.parent / "workspace").exists())
                self.assertEqual((snapshot(self.root), snapshot(self.member)), before)
