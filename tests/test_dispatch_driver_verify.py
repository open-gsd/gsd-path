"""Dispatch driver: the `verify` command."""
import io
import itertools
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import textwrap
import threading
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from scripts import dispatch_driver
from tests.test_pipeline_state import run_git
from tests.test_dispatch_driver import (
    BASH,
    PROJECT_ROOT,
    ROLE_BRIEF,
    SCRIPT,
    TASK_TEMPLATE,
    DispatchDriverCase,
    tree_state,
)


class DispatchDriverVerifyTests(DispatchDriverCase):
    def verify(self, root: Path, *extra: str) -> dict:
        return self.driver(root, "verify", "--task-id", "T001", *extra)

    def live_state(self, root: Path, worktree: Path) -> tuple:
        sidecar = self.verify_sidecar(root)
        lock = sidecar.with_name(f".{sidecar.name}.lock")
        self.assertLessEqual(lock.stat().st_size if lock.exists() else 0, 1)  # it claims no sidecar
        return tree_state(root, worktree), sorted(
            str(path) for path in sidecar.parent.glob("*") if path != lock)

    def verify_sidecar(self, root: Path) -> Path:
        return dispatch_driver.isolation.sidecar_root(root, "verify", "task-t001-coder-verify")

    def dispatch_mode(self, mode: str, command: str, name: str = "repo") -> tuple:
        """A dispatched T001 in a mode whose landing runs in a sidecar; return its primary and worktree."""
        self.root = self.root.with_name(f"{name}-{mode}")
        self.root.mkdir()
        if mode == "parallel":
            return self.root, self.hand_dispatch_parallel(self.root, command)
        self.fixture(self.root, deps_t002="[T001]", verify_t001=command)
        self.hand_dispatch_serial(self.root, "print('hello')\n")
        return self.root, self.root

    def finish_evidence(self, root: Path) -> tuple:
        """The finish receipt and the Verify run that it saved."""
        receipt = self.driver(root, "finish", "--task-id", "T001")
        saved = sorted(dispatch_driver.records_root(root).glob("T001/*/verify.json"))
        return receipt, json.loads(saved[-1].read_text(encoding="utf-8"))

    def test_verify_sees_the_files_and_index_that_finish_sees(self) -> None:
        # The output shows the whole index and its difference from HEAD, so equal output is equal content.
        command = "\n".join((
            "set -e", "git ls-files -s -- . ':(exclude).project'", "git status --porcelain --untracked-files=all",
            "git ls-files --error-unmatch src/app.py rogue.txt", "cat fake_reviewer.py rogue.txt",
            "test ! -e fake_skeptic.py", "test ! -e ignored.txt",
            "echo made > made.txt", "git add made.txt", "echo more >> fake_reviewer.py", "rm src/app.py"))
        for mode in ("serial", "parallel"):
            with self.subTest(mode=mode):
                root, worktree = self.dispatch_mode(mode, command)
                with open(root / ".git/info/exclude", "a", encoding="utf-8") as exclude:
                    exclude.write("ignored.txt\n")
                (worktree / "fake_reviewer.py").write_text("changed\n", encoding="utf-8")
                (worktree / "fake_skeptic.py").unlink()
                (worktree / "rogue.txt").write_text("undeclared\n", encoding="utf-8")
                (worktree / "ignored.txt").write_text("ignored\n", encoding="utf-8")
                before = self.live_state(root, worktree)
                receipt = self.verify(root)
                self.assertEqual((receipt["status"], receipt["evidence"]), ("pass", False), receipt)
                self.assertEqual(self.live_state(root, worktree), before)

                finished, evidence = self.finish_evidence(root)
                self.assertIn("rogue.txt", finished["reason"])  # the landing still refuses undeclared files
                self.assertEqual([evidence[key] for key in ("exit_code", "stdout", "stderr")],
                                 [receipt[key] for key in ("exit_code", "stdout", "stderr")])

    def test_verify_agrees_with_finish_on_a_verify_that_reads_the_index(self) -> None:
        cases = (("src/app.py", 0, "landed"), ("missing.py", 1, "blocked"))
        for mode, (name, exit_code, status) in itertools.product(("serial", "parallel"), cases):
            with self.subTest(mode=mode, name=name):
                root, worktree = self.dispatch_mode(mode, f"git ls-files --error-unmatch {name}", f"repo-{status}")
                before = self.live_state(root, worktree)
                receipt = self.verify(root)
                self.assertEqual(receipt["exit_code"], exit_code, receipt)
                self.assertEqual(self.live_state(root, worktree), before)
                finished, evidence = self.finish_evidence(root)
                self.assertEqual((finished["status"], evidence["exit_code"]), (status, exit_code), finished)

    def test_verify_and_finish_refuse_a_verify_that_moves_head(self) -> None:
        for mode in ("serial", "parallel"):
            with self.subTest(mode=mode):
                root, worktree = self.dispatch_mode(mode, "git commit -q --allow-empty -m moved")
                before = self.live_state(root, worktree)
                receipt = self.verify(root)
                self.assertEqual(receipt["status"], "blocked", receipt)
                self.assertIn("HEAD changed", receipt["reason"])
                self.assertEqual(self.live_state(root, worktree), before)
                finished = self.driver(root, "finish", "--task-id", "T001")
                self.assertEqual(finished["status"], "blocked", finished)
                self.assertIn("HEAD changed", finished["reason"])

    def test_verify_runs_the_contract_text_and_regressions_and_is_not_evidence(self) -> None:
        root = self.root
        worktree = self.hand_dispatch_parallel(root, "printf 'own\\n'\nprintf 'second\\n'")
        task = worktree / ".project/tasks/T001-demo.md"
        before = self.live_state(root, worktree)

        def run() -> tuple:
            with mock.patch.object(dispatch_driver.build_state, "regression_verifies",
                                   return_value=[{"tasks": ["T009"], "command": "printf 'regressed\\n'; exit 3"}]), \
                    redirect_stdout(io.StringIO()) as output:
                code = dispatch_driver.main(
                    ["verify", "--repo", str(root), "--task-id", "T001", "--with-regressions"])
            return code, json.loads(output.getvalue())

        code, receipt = run()
        self.assertEqual((code, receipt["status"], receipt["exit_code"]), (3, "fail", 0), receipt)
        self.assertIs(receipt["evidence"], False)
        self.assertIn("not evidence", receipt["note"])
        self.assertEqual(receipt["stdout"], "own\nsecond\n")
        self.assertEqual(receipt["regressions"][0]["stdout"], "regressed\n")
        self.assertEqual(self.live_state(root, worktree), before)
        self.assertFalse(list(root.rglob("verify.json")))

        text = task.read_text(encoding="utf-8")
        task.write_text(text.replace("printf 'second\\n'", "exit 4"), encoding="utf-8")
        code, receipt = run()
        self.assertEqual((code, receipt["status"], receipt["stdout"]), (4, "fail", "own\n"), receipt)
        self.assertEqual(receipt["regressions"], [])

    def start(self, root: Path, action: str = "verify") -> subprocess.Popen:
        options = {} if os.name == "nt" else {
            # A shell's background job ignores SIGINT and passes that on, so set the normal action.
            "preexec_fn": lambda: signal.signal(signal.SIGINT, signal.SIG_DFL)}
        process = subprocess.Popen(
            [sys.executable, "-B", str(SCRIPT), action, "--repo", str(root), "--task-id", "T001"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **options)
        self.addCleanup(process.wait)
        self.addCleanup((root.parent / "proceed").touch)  # a failed test must not leave it waiting
        return process

    def start_waiting(self, root: Path, action: str = "verify") -> subprocess.Popen:
        """Start an action that waits in its Verify text, and return when that text runs."""
        started = root.parent / "started"
        process = self.start(root, action)
        deadline = time.monotonic() + 30
        while not started.exists():
            self.assertLess(time.monotonic(), deadline, "the Verify text did not start")
            time.sleep(0.05)
        started.unlink()
        return process

    def waiting_verify(self, sidecar: str = "*-coder-verify") -> str:
        """A Verify that waits for `proceed` in the matching sidecar, and fails if that sidecar is damaged."""
        started, proceed = ((self.root.parent / name).as_posix() for name in ("started", "proceed"))
        return "\n".join((
            'case "$PWD" in', f"{sidecar})", "  echo part > partial.txt", f"  touch '{started}'",
            f"  until test -e '{proceed}'; do sleep 0.1; done", "  test -e partial.txt && test -e src/app.py",
            "  git status --porcelain >/dev/null;;", "esac"))

    @unittest.skipIf(os.name == "nt", "Windows ends a process without a signal that it can handle")
    def test_verify_cleans_up_after_a_signal_and_after_a_hard_kill(self) -> None:
        root = self.root
        worktree = self.hand_dispatch_parallel(root, self.waiting_verify())
        before = self.live_state(root, worktree)
        for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            with self.subTest(signal=number):
                process = self.start_waiting(root)
                self.assertTrue(self.verify_sidecar(root).is_dir())
                process.send_signal(number)
                self.assertNotEqual(process.wait(timeout=30), 0)
                self.assertEqual(self.live_state(root, worktree), before)

        process = self.start_waiting(root)
        process.kill()
        process.wait()
        sidecar = self.verify_sidecar(root)
        self.assertTrue(sidecar.is_dir())  # nothing can clean up after a hard kill
        self.assertGreater(sidecar.with_name(f".{sidecar.name}.lock").stat().st_size, 1)  # still claimed
        (root.parent / "proceed").touch()
        self.assertEqual(self.verify(root)["status"], "pass")  # the next verify removes what it left
        self.assertEqual(self.live_state(root, worktree), before)

    def test_verify_never_removes_a_path_or_worktree_that_it_did_not_make(self) -> None:
        for kind in ("files", "empty directory", "branch worktree", "detached worktree", "missing worktree"):
            with self.subTest(kind=kind):
                self.root = self.root.with_name("repo-" + kind.replace(" ", "-"))
                self.root.mkdir()
                root = self.root
                worktree = self.hand_dispatch_parallel(root)
                sidecar = self.verify_sidecar(root)
                sidecar.parent.mkdir(parents=True, exist_ok=True)
                if kind in ("files", "empty directory"):
                    sidecar.mkdir()
                    if kind == "files":
                        (sidecar / "keep.txt").write_text("keep\n", encoding="utf-8")
                else:
                    how = (("-b", "gsd-path-verify/task-t001-coder-verify") if kind == "branch worktree"
                           else ("--detach",))
                    run_git(root, "worktree", "add", "-q", *how, str(sidecar), "HEAD")
                    if kind == "missing worktree":
                        shutil.rmtree(sidecar)
                before = self.live_state(root, worktree)
                receipt = self.verify(root)
                self.assertEqual(receipt["status"], "blocked", receipt)
                self.assertIn("did not make", receipt["reason"])
                self.assertEqual(self.live_state(root, worktree), before)
                self.assertEqual(sidecar.is_dir(), kind != "missing worktree")

    def test_verify_keeps_a_branch_worktree_also_when_a_killed_verify_left_its_claim(self) -> None:
        root = self.root
        self.hand_dispatch_parallel(root)
        sidecar = self.verify_sidecar(root)
        branch = "gsd-path-verify/task-t001-coder-verify"
        run_git(root, "worktree", "add", "-q", "-b", branch, str(sidecar), "HEAD")
        (sidecar / "keep.txt").write_text("keep\n", encoding="utf-8")
        sidecar.with_name(f".{sidecar.name}.lock").write_bytes(b"\0claimed")
        receipt = self.verify(root)
        self.assertEqual(receipt["status"], "blocked", receipt)
        self.assertIn("did not make", receipt["reason"])
        self.assertEqual((sidecar / "keep.txt").read_text(encoding="utf-8"), "keep\n")
        self.assertEqual(run_git(sidecar, "branch", "--show-current").stdout.strip(), branch)

    def test_a_verify_and_a_finish_do_not_harm_each_other(self) -> None:
        cases = itertools.product(("serial", "parallel"), ("verify", "finish"))
        for number, (mode, waits) in enumerate(cases):
            with self.subTest(mode=mode, waits=waits):
                case = self.root.parent / f"case-{number}"
                case.mkdir()
                self.root = case / "repo"
                command = self.waiting_verify("*-coder-verify" if waits == "verify" else "*-t001-verify")
                root, worktree = self.dispatch_mode(mode, command)
                self.assertEqual(root.parent, case)
                process = self.start_waiting(root, waits)
                if waits == "verify":  # the whole landing runs, and retires its sidecars, during the verify
                    self.assertTrue(self.verify_sidecar(root).is_dir())
                    self.assertEqual(self.driver(root, "finish", "--task-id", "T001")["status"], "landed")
                    self.assertTrue(self.verify_sidecar(root).is_dir())
                else:  # the whole verify runs, and cleans up, during the landing
                    self.assertEqual(self.verify(root)["status"], "pass")
                    self.assertFalse(self.verify_sidecar(root).exists())
                self.assertIsNone(process.poll())
                (case / "proceed").touch()
                self.assertEqual(process.wait(timeout=60), 0)
                self.assertEqual(run_git(root, "show", "HEAD:src/app.py").stdout, "print('hello')\n")
                self.assertEqual(run_git(root, "worktree", "list", "--porcelain").stdout.count("worktree "), 1)
                self.assertFalse(self.verify_sidecar(root).exists())

    def test_a_verify_of_a_recreated_isolate_waits_for_the_running_verify(self) -> None:
        root = self.root
        worktree = self.hand_dispatch_parallel(root, self.waiting_verify())
        first = self.start_waiting(root)
        # The same path, but a new directory: a lock on the old directory does not hold here.
        old = worktree.with_name("old-isolate")
        worktree.rename(old)
        shutil.copytree(old, worktree, symlinks=True)
        shutil.rmtree(old)
        second = self.start(root)
        time.sleep(2)
        self.assertIsNone(first.poll())
        self.assertIsNone(second.poll())
        self.assertTrue((self.verify_sidecar(root) / "partial.txt").is_file())
        (root.parent / "proceed").touch()
        self.assertEqual((first.wait(timeout=60), second.wait(timeout=60)), (0, 0))
        self.assertFalse(self.verify_sidecar(root).exists())

    def test_two_verifies_of_one_task_do_not_share_a_sidecar(self) -> None:
        root = self.root
        worktree = self.hand_dispatch_parallel(root, "test ! -e mark\ntouch mark\nsleep 1\ntest -e mark")
        before = self.live_state(root, worktree)
        command = [sys.executable, "-B", str(SCRIPT), "verify", "--repo", str(root), "--task-id", "T001"]
        both = [subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
                for _ in range(2)]
        for process in both:
            output = process.communicate(timeout=60)[0]
            self.assertEqual(process.returncode, 0, output)
        self.assertEqual(self.live_state(root, worktree), before)

    def test_worktree_collision_refuses_on_first_attempt_and_releases_branch(self) -> None:
        isolation = dispatch_driver.isolation
        base = self.fixture(self.root)
        destination = self.verify_sidecar(self.root)
        mkdir = Path.mkdir
        attempts = 0

        def competing_writer(path: Path, *args, **kwargs) -> None:
            nonlocal attempts
            if path == destination:
                attempts += 1
                if attempts == 1:
                    self.assertEqual(run_git(self.root, "rev-parse", "refs/heads/contender").stdout.strip(), base)
                    mkdir(path)
                else:
                    path.rmdir()
            mkdir(path, *args, **kwargs)

        with mock.patch.object(Path, "mkdir", competing_writer):
            with self.assertRaisesRegex(isolation.IsolationError, "worktree path already exists"):
                isolation.create_named_worktree(self.root, "contender", destination, base)
        self.assertEqual(attempts, 1)
        self.assertEqual(run_git(self.root, "branch", "--list", "contender").stdout, "")

    def test_verify_survives_the_folder_cleanup_of_a_check_that_ends_now(self) -> None:
        # The check of another verify made the shared folder. It removes it after this verify found it.
        isolation, common = dispatch_driver.isolation, dispatch_driver._common
        for step in ("reservation", "lock"):
            with self.subTest(step=step):
                self.root = self.root.with_name(f"repo-{step}")
                self.root.mkdir()
                root = self.root
                worktree = self.hand_dispatch_parallel(root)
                before = self.live_state(root, worktree)
                folder = self.verify_sidecar(root).parent
                run, checked, found, results, removed = isolation.run_git, threading.Event(), threading.Event(), [], []
                other = threading.Thread(target=lambda: results.append(isolation.probe_worktree(root)))

                def let_the_check_end() -> None:
                    if not removed:
                        self.assertTrue(folder.is_dir())
                        found.set()
                        other.join(timeout=30)
                        removed.append(not folder.exists())

                def paused_git(repo: Path, *arguments: str, **options: object) -> object:
                    result = run(repo, *arguments, **options)
                    if threading.current_thread() is other and arguments[:2] == ("update-ref", "-d"):
                        checked.set()  # its probe is gone; only the folders that it made are left
                        found.wait(timeout=30)
                    if (step == "reservation" and threading.current_thread() is not other
                            and arguments[0] == "update-ref" and isolation.NULL_SHA in arguments):
                        let_the_check_end()
                    return result

                def paused_open(path: Path, *arguments: object, **options: object) -> object:
                    if step == "lock" and Path(path).parent == folder:
                        let_the_check_end()
                    return open(path, *arguments, **options)

                with mock.patch.object(isolation, "run_git", side_effect=paused_git), \
                        mock.patch.object(common, "open", side_effect=paused_open, create=True), \
                        redirect_stdout(io.StringIO()) as output:
                    other.start()
                    self.assertTrue(checked.wait(timeout=30))
                    dispatch_driver.main(["verify", "--repo", str(root), "--task-id", "T001"])
                receipt = json.loads(output.getvalue())
                self.assertEqual((removed, [result["status"] for result in results]), ([True], ["ok"]))
                self.assertEqual(receipt["status"], "pass", receipt)
                self.assertEqual(self.live_state(root, worktree), before)

    def test_verify_is_unavailable_from_a_failed_finish_until_reauthorization(self) -> None:
        root = self.root
        worktree = self.fail_parallel_finish(root)
        unavailable = "task T001 is not an in-progress task with a recorded base"
        self.assertEqual(self.verify(root)["reason"], unavailable)
        self.service().touch()  # the fixed environment alone does not make it available
        self.assertEqual(self.verify(root)["reason"], unavailable)
        self.assertEqual(self.reauthorize(root).returncode, 0)
        before = self.live_state(root, worktree)
        self.assertEqual(self.verify(root)["status"], "pass")
        self.assertEqual(self.live_state(root, worktree), before)
        self.assertEqual(self.driver(root, "finish", "--task-id", "T001")["status"], "landed")

    def test_verify_stays_unavailable_after_a_rejection(self) -> None:
        root = self.root
        worktree = self.fail_parallel_finish(root)
        self.service().touch()
        self.deactivate(worktree)
        self.assertEqual(self.verify(root)["reason"], "task T001 is not an in-progress task with a recorded base")
        self.assertNotEqual(self.reauthorize(root).returncode, 0)
        self.assertEqual(self.verify(root)["reason"], "task T001 is not an in-progress task with a recorded base")

    def test_a_generated_brief_gives_a_verify_command_that_the_coder_can_run(self) -> None:
        # Spaces in the project and driver paths, and a project that the installer gave its guard
        # and its pinned runtime, which has no driver. The guard checks the project it is in.
        home = self.root.with_name("home with space")
        home.mkdir()
        source = home / "source checkout/scripts"
        shutil.copytree(PROJECT_ROOT / "scripts", source, ignore=shutil.ignore_patterns("__pycache__", "dev"))
        patcher = mock.patch.dict(os.environ, {
            "HOME": str(home), "USERPROFILE": str(home), "CLAUDE_CONFIG_DIR": str(home / "claude config")})
        patcher.start()
        self.addCleanup(patcher.stop)

        def install(*arguments: str) -> None:
            installed = subprocess.run(
                [sys.executable, "-B", str(PROJECT_ROOT / "scripts/install.py"), "--claude", *arguments],
                capture_output=True, text=True, stdin=subprocess.DEVNULL)
            self.assertEqual(installed.returncode, 0, installed.stdout + installed.stderr)

        install()
        drivers = {
            "skill": (home / "claude config/skills/gsd-path-build/scripts/dispatch_driver.py", ()),
            "source": (source / "dispatch_driver.py",
                       ("--role-brief", str(ROLE_BRIEF), "--task-template", str(TASK_TEMPLATE)))}
        coder = home / "coder.py"
        coder.write_text(textwrap.dedent(
            """
            import json, os, re, subprocess, sys
            from pathlib import Path
            brief = sys.stdin.buffer.read().decode("utf-8")
            task = re.search(r"GSD Path task (T\\d+)", brief).group(1)
            worktree = Path(re.search(r"^Work only in this worktree root: (.+)$", brief, re.M).group(1))
            copy = Path(re.search(r"^Task file: (.+)$", brief, re.M).group(1))
            for name, text in {"T001": {"src/app.py": "print('hello')\\n"},
                               "T002": {"tests/test_app.py": "print('ok')\\n"}}[task].items():
                (worktree / name).parent.mkdir(parents=True, exist_ok=True)
                (worktree / name).write_bytes(text.encode("utf-8"))
            copy.write_bytes(copy.read_bytes() + b"- coder: done\\n")
            command = re.search(r"^Verify command: (.+)$", brief, re.M).group(1)
            primary = os.environ["VERIFY_PRIMARY"]
            commands = {"verify": command, "status": "git status --porcelain",
                        "state": f"rm -f '{primary}/.project/STATE.md'",
                        "ref": f"git update-ref -d refs/gsd-path/task-authorizations/{task}"}

            def guard(text, cwd):
                event = {"tool_name": "Bash", "tool_input": {"command": text, "cwd": str(cwd)}}
                asked = subprocess.run([sys.executable, os.environ["VERIFY_GUARD"]], input=json.dumps(event),
                                       cwd=cwd, capture_output=True, text=True)
                return [asked.returncode, asked.stderr]

            decisions = {place: {name: guard(text, cwd) for name, text in commands.items()}
                         for place, cwd in (("primary", primary), ("worktree", worktree))}
            ran = subprocess.run([os.environ["VERIFY_SHELL"], "-c", command], cwd=worktree, capture_output=True,
                                 text=True, stdin=subprocess.DEVNULL)
            Path(os.environ["VERIFY_OUT"], task + ".json").write_text(json.dumps(
                {"command": command, "cwd": str(worktree), "code": ran.returncode, "out": ran.stdout + ran.stderr,
                 "guard": decisions}))
            print(f"RESULT: {task} ready")
            """), encoding="utf-8")
        modes = (("[]", "parallel"), ("[T001]", "serial"))
        for (kind, (driver, resources)), (deps, mode) in itertools.product(drivers.items(), modes):
            with self.subTest(driver=kind, mode=mode):
                root = self.root = home / f"{kind} {mode} project"
                root.mkdir()
                self.fixture(root, deps_t002=deps)
                install("--hooks-init", "--project", str(root))
                digest = json.loads((root / ".gsd-path/runtime.json").read_text(encoding="utf-8"))["digest"]
                runtime = home / ".gsd-path/runtimes" / digest
                self.assertTrue((runtime / "isolation.py").is_file())
                self.assertFalse((runtime / "dispatch_driver.py").exists())
                run_git(root, "add", "-A")
                # The installed commit hook allows only landings during a build; this is fixture setup.
                run_git(root, "commit", "--no-verify", "-qm", "fixture: hooks")
                out = home / f"{kind} {mode} out"
                out.mkdir()
                # A finite polling deadline can return in-flight with a coder
                # still using the temporary checkout. Wait for a terminal result.
                ran = subprocess.run(
                    [sys.executable, "-B", str(driver), "round", "--repo", str(root), "--wave", "1", "--wait", "inf",
                     "--child-timeout", "600",
                     "--child-command", shlex.join([sys.executable, str(coder)]), *resources],
                    capture_output=True, encoding="utf-8", stdin=subprocess.DEVNULL,
                    env=dict(os.environ, VERIFY_OUT=str(out), VERIFY_SHELL=BASH,
                             VERIFY_GUARD=str(root / ".gsd-path/guard_hook.py"), VERIFY_PRIMARY=str(root)))
                self.assertEqual(json.loads(ran.stdout)["status"], "done", ran.stdout + ran.stderr)
                results = [json.loads(path.read_text()) for path in sorted(out.glob("*.json"))]
                self.assertEqual(len(results), 2)
                for task, result in zip(("T001", "T002"), results):
                    argv = shlex.split(result["command"])
                    self.assertEqual(Path(argv[1]).resolve(), driver.resolve())
                    self.assertEqual(Path(argv[argv.index("--repo") + 1]).resolve(), root.resolve())
                    self.assertTrue(Path(argv[1]).is_absolute() and Path(argv[4]).is_absolute(), argv)
                    self.assertTrue(" " in argv[1] and " " in argv[4], argv)
                    self.assertEqual(Path(result["cwd"]) == root.resolve(), mode == "serial")
                    self.assertEqual(result["code"], 0, result)
                    receipt = json.loads(result["out"])
                    self.assertEqual((receipt["task"], receipt["status"]), (task, "pass"))
                    # The coder asked the guard before it ran the command, while its task was active.
                    self.assertEqual(sorted(result["guard"]), ["primary", "worktree"])
                    for place, decisions in result["guard"].items():
                        with self.subTest(task=task, place=place):
                            for allowed in ("verify", "status"):
                                self.assertEqual(decisions[allowed], [0, ""], decisions)
                            for denied, reason in (("state", "GSD Path routing controls"),
                                                   ("ref", "naming refs/gsd-path/")):
                                code, error = decisions[denied]
                                self.assertEqual(code, 2, decisions)
                                self.assertIn(reason, error)


if __name__ == "__main__":
    unittest.main()
