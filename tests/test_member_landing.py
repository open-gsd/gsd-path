import concurrent.futures
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from scripts import isolation, pipeline_state

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import _common
MEMBERS = ROOT / "scripts" / "members.py"
GIT_GUARD = ROOT / "scripts" / "git_guard.py"
STATE = (
    "---\npipeline: gsd-path/v2\nproject: acme\nmilestone: demo\nphase: plan\nstatus: done\n"
    "branch: gsd-path/M001\narchive: null\n---\n\n# Project State\n\n## Log\n\n- 2026-09-27 — plan — plan approved\n"
)
TASK_FILE = ".project/tasks/T001-change.md"
TASK = (
    "---\nid: T001\ntitle: Change app\nwave: 1\ndeps: []\nstatus: pending\nagent: null\n"
    "base: null\nworktree: null\ntask_branch: null\nrepo: web\nmodel: preferred\nfiles:\n  - app.py\n---\n# T001 — Change app\n\n## Log\n\n- created\n"
)
IDENTITY = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}


def git(repo: Path, *arguments: str, check: bool = True) -> str:
    return subprocess.run(["git", *arguments], cwd=repo, encoding="utf-8", errors="replace", capture_output=True,
                          check=check).stdout.strip()


class MemberLandingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name).resolve()
        environment = mock.patch.dict(os.environ, {
            **IDENTITY, "GSD_PATH_WORKTREE_ROOT": str(self.root / "workspace")})
        environment.start()
        self.addCleanup(environment.stop)
        self.coordinator = self.root / "acme"
        (self.coordinator / ".project" / "tasks").mkdir(parents=True)
        git(self.root, "init", "-q", "-b", "gsd-path/M001", str(self.coordinator))
        (self.coordinator / ".project" / "STATE.md").write_bytes(STATE.encode("utf-8"))
        (self.coordinator / TASK_FILE).write_bytes(getattr(self, "task_contract", TASK).encode("utf-8"))
        git(self.coordinator, "add", "-A")
        git(self.coordinator, "commit", "-q", "-m", "plan")
        self.member = self.root / "web"
        self.member.mkdir()
        # Classes that borrow this fixture set member_default for another default branch.
        default = getattr(self, "member_default", "main")
        git(self.member, "init", "-q", "-b", default)
        (self.member / "app.py").write_bytes(getattr(self, "initial_app", b"v1\n"))
        if hasattr(self, "initial_helper"):
            (self.member / "helper.py").write_bytes(self.initial_helper)
            (self.member / "src/old").mkdir(parents=True)
            (self.member / "src/old/base.py").write_bytes(b"base\n")
        git(self.member, "add", "-A")
        git(self.member, "commit", "-q", "-m", "init")
        git(self.member, "remote", "add", "origin", "https://github.com/acme/web.git")
        git(self.member, "update-ref", f"refs/remotes/origin/{default}", "HEAD")
        git(self.member, "symbolic-ref", "refs/remotes/origin/HEAD", f"refs/remotes/origin/{default}")
        subprocess.run([sys.executable, str(MEMBERS), "add", "--repo", str(self.coordinator),
                        "--name", "web", "--checkout", str(self.member)],
                       encoding="utf-8", errors="replace", capture_output=True, check=True)
        pipeline_state.transition_state(
            self.coordinator,
            {"phase": "plan", "status": "done", "branch": "gsd-path/M001", "archive": None},
            {"phase": "build", "status": "active"}, "build started")
        git(self.coordinator, "add", "-A")
        git(self.coordinator, "commit", "-q", "-m", "build: start milestone")
        self.base = git(self.coordinator, "rev-parse", "HEAD")
        isolated = isolation.isolate_member_task(self.coordinator, "web", "T001")
        self.sidecar = Path(isolated["worktree"])
        self.bound = Path(isolated["bound_checkout"])
        self.member_base = isolated["member_base"]
        isolation.activate_member_task(self.coordinator, "web", "T001", "coder", TASK_FILE, self.base)

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def test_activation_pins_interface_sharing_sibling_files(self) -> None:
        # The coder's sibling-interface preflight needs each sibling's task
        # file; activation projects them from the immutable coordinator base
        # beside the live task copy (#484). A task with a different contract
        # is not pinned.
        contract = "\n## Interface contract\n\n- `render(name: str) -> str` returns the greeting.\n"
        live_file = ".project/tasks/T004-pair.md"
        live = TASK.replace("T001", "T004").replace("Change app", "Pair contract").replace(
            "app.py", "paired.py") + contract
        sibling = TASK.replace("T001", "T005").replace("Change app", "Share contract").replace(
            "app.py", "config.py") + contract.replace("returns the greeting", "returns the\n  greeting")
        stranger = TASK.replace("T001", "T006").replace("Change app", "Other contract").replace(
            "app.py", "other.py") + (
            "\n## Interface contract\n\n- `other(x: int) -> int` doubles.\n"
            "- `render(name: str) -> str` returns the greeting.\n")
        (self.coordinator / live_file).write_bytes(live.encode("utf-8"))
        (self.coordinator / ".project/tasks/T005-share.md").write_bytes(sibling.encode("utf-8"))
        unrelated = TASK.replace("T001", "T007").replace("Change app", "Unrelated contract").replace(
            "app.py", "unrelated.py") + "\n## Interface contract\n\n- `other(x: int) -> int` doubles.\n"
        (self.coordinator / ".project/tasks/T006-other.md").write_bytes(stranger.encode("utf-8"))
        (self.coordinator / ".project/tasks/T007-unrelated.md").write_bytes(unrelated.encode("utf-8"))
        git(self.coordinator, "add", "-A")
        git(self.coordinator, "commit", "-q", "-m", "add paired tasks")
        base = git(self.coordinator, "rev-parse", "HEAD")
        (self.coordinator / ".project/tasks/T005-share.md").write_bytes(
            sibling.replace("Share", "Changed").encode("utf-8"))
        isolated = isolation.isolate_member_task(self.coordinator, "web", "T004")
        sidecar = Path(isolated["worktree"])
        isolation.activate_member_task(self.coordinator, "web", "T004", "coder", live_file, base)

        pinned = sidecar / ".gsd-path-coordinator" / ".project/tasks/T005-share.md"
        self.assertTrue(pinned.is_file(), sorted(
            path.name for path in (sidecar / ".gsd-path-coordinator").rglob("*")))
        self.assertIn("Share contract", pinned.read_text(encoding="utf-8"))
        # Sharing one bullet is enough (#484): the checker accepts per-bullet
        # contracts, so a stranger sharing a bullet is also pinned.
        stranger_copy = sidecar / ".gsd-path-coordinator" / ".project/tasks/T006-other.md"
        self.assertTrue(stranger_copy.is_file())
        self.assertIn("Other contract", stranger_copy.read_text(encoding="utf-8"))
        self.assertFalse(
            (sidecar / ".gsd-path-coordinator" / ".project/tasks/T007-unrelated.md").exists())
        # The pinned copy is the immutable base text, not the uncommitted working-tree edit.
        self.assertIn("Share contract", pinned.read_text(encoding="utf-8"))
        self.assertNotIn("Changed contract", pinned.read_text(encoding="utf-8"))

    def land(self):
        return isolation.land_member(self.coordinator, "web", "T001", "Change app", TASK_FILE,
                                     self.base, self.member_base)

    def edit(self, name: str = "app.py", text: str = "v2\n") -> None:
        (self.sidecar / name).write_bytes(text.encode("utf-8"))

    def prepare_second_task(self, path="config.py", content=b"added\n") -> str:
        second_file = ".project/tasks/T002-add.md"
        second_task = TASK.replace("T001", "T002").replace("Change app", "Add config").replace(
            "app.py", path)
        (self.coordinator / second_file).write_bytes(second_task.encode("utf-8"))
        git(self.coordinator, "add", second_file)
        git(self.coordinator, "commit", "-q", "-m", "add second task")
        self.second_base = git(self.coordinator, "rev-parse", "HEAD")
        second = isolation.isolate_member_task(self.coordinator, "web", "T002")
        isolation.activate_member_task(self.coordinator, "web", "T002", "coder", second_file, self.second_base)
        (Path(second["worktree"]) / path).write_bytes(content)
        return second_file

    def journal(self) -> Path:
        common = git(self.coordinator, "rev-parse", "--path-format=absolute", "--git-common-dir")
        return Path(common) / "gsd-path" / "member-landings" / "T001.json"

    def bound_tip(self) -> str:
        return git(self.bound, "rev-parse", "HEAD")

    def assert_landed_once(self, result=None) -> None:
        tip = self.bound_tip()
        self.assertEqual(git(self.bound, "rev-parse", f"{tip}^"), self.member_base)
        self.assertEqual((self.bound / "app.py").read_text(encoding="utf-8"), "v2\n")
        self.assertEqual(git(self.bound, "log", "-1", "--format=%s"), "T001: Change app")
        self.assertEqual(
            git(self.bound, "log", "-1", "--format=%b"),
            f"Task: {TASK_FILE}\nBase: {self.member_base}\nContract: {self.base}\nFiles:\n- app.py",
        )
        record = git(self.coordinator, "rev-parse", "HEAD")
        self.assertEqual(git(self.coordinator, "diff-tree", "--no-commit-id", "--name-only", "-r", record),
                         TASK_FILE)
        self.assertEqual(git(self.coordinator, "log", "-1", "--format=%s"), "T001: Change app")
        self.assertEqual(git(self.coordinator, "log", "-1", "--format=%b"),
                         f"Task: {TASK_FILE}\nBase: {self.base}\nMember: web {tip} {self.member_base}")
        stamped = (self.coordinator / TASK_FILE).read_text(encoding="utf-8")
        for line in ("status: done", f"base: {self.base}", f"member_base: {self.member_base}",
                     "worktree: null", "task_branch: null"):
            self.assertIn(line + "\n", stamped)
        self.assertEqual(git(self.coordinator, "status", "--porcelain"), "")
        self.assertFalse(self.journal().exists())
        if result is not None:
            self.assertEqual((result["landing"], result["commit"]), (tip, record))
        self.assertEqual(git(self.member, "branch", "--show-current"), getattr(self, "member_default", "main"))

    def test_member_task_lands_once_with_a_coordinator_record(self) -> None:
        self.edit()
        self.assert_landed_once(self.land())

    def test_member_copy_refuses_changed_dispatch_model(self) -> None:
        self.edit()
        copy = isolation.member_task_copy(self.sidecar, TASK_FILE)
        changed = copy.read_text(encoding="utf-8").replace("model: preferred\n", "model: other\n")
        copy.write_bytes((changed + "- coder Log\n").encode("utf-8"))
        contract = git(self.coordinator, "show", f"{self.base}:{TASK_FILE}") + "\n"
        with self.assertRaisesRegex(isolation.IsolationError, "changes contract fields"):
            isolation.member_log_delta(contract, changed)
        with self.assertRaisesRegex(isolation.IsolationError, "changes contract fields"):
            self.land()
        self.assertEqual(self.bound_tip(), self.member_base)

    def test_parallel_member_landings_use_successive_bound_parents(self) -> None:
        second_file = self.prepare_second_task()
        self.edit()
        first_checked = threading.Event()
        second_started = threading.Event()
        release_first = threading.Event()
        original_pick = isolation._pick_member_landing

        def pause_first(bound, journal):
            if journal["task_id"] == "T001":
                first_checked.set()
                if not release_first.wait(10):
                    raise AssertionError("second landing did not start")
            return original_pick(bound, journal)

        def land_second():
            second_started.set()
            return isolation.land_member(self.coordinator, "web", "T002", "Add config", second_file,
                                         self.second_base, self.member_base)

        with mock.patch.object(isolation, "_pick_member_landing", side_effect=pause_first):
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                try:
                    first_future = pool.submit(self.land)
                    self.assertTrue(first_checked.wait(10))
                    lock = self.journal().with_name(".lock")
                    with lock.open("r+b") as handle:
                        if sys.platform == "win32":
                            import msvcrt
                            handle.seek(0)
                            with self.assertRaises(OSError):
                                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                        else:
                            import fcntl
                            with self.assertRaises(BlockingIOError):
                                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    second_future = pool.submit(land_second)
                    self.assertTrue(second_started.wait(10))
                finally:
                    release_first.set()
                first = first_future.result(timeout=10)
                second_result = second_future.result(timeout=10)
        self.assertEqual(git(self.bound, "rev-parse", f"{first['landing']}^"), self.member_base)
        self.assertEqual(git(self.bound, "rev-parse", f"{second_result['landing']}^"), first["landing"])
        self.assertEqual(self.bound_tip(), second_result["landing"])
        self.assertEqual((self.bound / "app.py").read_text(encoding="utf-8"), "v2\n")
        self.assertEqual((self.bound / "config.py").read_text(encoding="utf-8"), "added\n")
        self.assertEqual(git(self.coordinator, "log", "-2", "--format=%s").splitlines(),
                         ["T002: Add config", "T001: Change app"])
        self.assertFalse(self.journal().exists())
        self.assertFalse(self.journal().with_name("T002.json").exists())

    def test_member_landing_lock_waits_past_ten_seconds(self) -> None:
        lock_path = self.journal().with_name(".lock")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        ready = threading.Event()

        def holder() -> None:
            with _common.exclusive_lock(lock_path):
                ready.set()
                time.sleep(12)

        thread = threading.Thread(target=holder)
        thread.start()
        self.assertTrue(ready.wait(5))
        start = time.monotonic()
        with isolation._member_landing_lock(self.coordinator):
            waited = time.monotonic() - start
        thread.join(20)
        self.assertGreaterEqual(waited, 11.0)

    def test_undeclared_member_path_is_refused_before_any_ref_moves(self) -> None:
        self.edit()
        self.edit("extra.py", "stray\n")
        with self.assertRaisesRegex(isolation.IsolationError, "extra.py"):
            self.land()
        self.assertEqual(git(self.sidecar, "rev-parse", "HEAD"), self.member_base)
        self.assertEqual(self.bound_tip(), self.member_base)
        self.assertEqual(git(self.coordinator, "rev-parse", "HEAD"), self.base)
        self.assertFalse(self.journal().exists())

    def test_committed_undeclared_member_path_is_refused(self) -> None:
        self.edit()
        self.edit("extra.py", "stray\n")
        git(self.sidecar, "add", "-A")
        git(self.sidecar, "commit", "-q", "--no-verify", "-m", "coder commit")
        with self.assertRaisesRegex(isolation.IsolationError, "undeclared paths: extra.py"):
            self.land()
        self.assertEqual(self.bound_tip(), self.member_base)
        self.assertFalse(self.journal().exists())

    def land_directory_task(self, *changed: str):
        """Land T002, which declares the directory `fixtures/set`, with the changed files."""
        task_file = ".project/tasks/T002-add.md"
        task = TASK.replace("T001", "T002").replace("Change app", "Add fixtures").replace(
            "app.py", "fixtures/set")
        (self.coordinator / task_file).write_bytes(task.encode("utf-8"))
        git(self.coordinator, "add", task_file)
        git(self.coordinator, "commit", "-q", "-m", "add directory task")
        base = git(self.coordinator, "rev-parse", "HEAD")
        sidecar = Path(isolation.isolate_member_task(self.coordinator, "web", "T002")["worktree"])
        isolation.activate_member_task(self.coordinator, "web", "T002", "coder", task_file, base)
        for name in changed:
            (sidecar / name).parent.mkdir(parents=True, exist_ok=True)
            (sidecar / name).write_bytes(b"{}\n")
        return task_file, isolation.land_member(
            self.coordinator, "web", "T002", "Add fixtures", task_file, base, self.member_base)

    def test_member_file_under_a_declared_directory_lands_and_is_proven(self) -> None:
        task_file, result = self.land_directory_task("fixtures/set/a.json")
        self.assertEqual(self.bound_tip(), result["landing"])
        self.assertEqual(
            git(self.bound, "diff-tree", "--no-commit-id", "--name-only", "-r", result["landing"]),
            "fixtures/set/a.json")
        proven = isolation.verify_landed_task_files(
            self.coordinator, [self.coordinator / task_file], ".project/tasks", result["commit"])
        self.assertEqual([(task["verdict"], task["landing"]) for task in proven["tasks"]],
                         [("recovered", result["landing"])])

    def test_member_landing_keeps_the_change_set_off_each_command_line(self) -> None:
        # Windows refuses a command line above 32 KiB (#412), so no git command
        # may grow with the number of changed files.
        names = [f"fixtures/set/{letter}.json" for letter in "abc"]
        commands = []
        run_git = isolation.run_git

        def record(repo, *arguments, **options):
            commands.append(" ".join(arguments))
            return run_git(repo, *arguments, **options)

        with mock.patch.object(isolation, "run_git", side_effect=record):
            _, result = self.land_directory_task(*names)

        self.assertEqual(
            [command for command in commands if sum(name in command for name in names) > 1], [])
        self.assertEqual(
            git(self.bound, "log", "-1", "--format=%B", result["landing"]),
            f"T002: Add fixtures\n\nTask: .project/tasks/T002-add.md\nBase: {self.member_base}\n"
            f"Contract: {git(self.coordinator, 'rev-parse', result['commit'] + '^')}\nFiles:\n"
            + "\n".join(f"- {name}" for name in names),
        )

    def test_member_source_commit_stages_a_directory_replaced_by_a_file(self) -> None:
        repo = self.root / "plain"
        git(self.root, "init", "-q", "-b", "main", str(repo))
        (repo / "set" / "node").mkdir(parents=True)
        (repo / "set" / "node" / "child").write_bytes(b"v1\n")
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "init")
        base = git(repo, "rev-parse", "HEAD")
        (repo / "set" / "node" / "child").unlink()
        (repo / "set" / "node").rmdir()
        (repo / "set" / "node").write_bytes(b"v2\n")

        source = isolation._commit_member_source(
            repo, {"member_base": base, "base": base, "task_file": TASK_FILE, "subject": "T001: Change app"},
            {"set"})

        self.assertEqual(
            git(repo, "diff-tree", "--no-commit-id", "--name-status", "-r", "--no-renames", source).splitlines(),
            ["A\tset/node", "D\tset/node/child"])

    def test_member_sibling_of_a_declared_directory_is_refused(self) -> None:
        with self.assertRaisesRegex(isolation.IsolationError, "undeclared paths: fixtures/setx.json"):
            self.land_directory_task("fixtures/setx.json")
        self.assertEqual(self.bound_tip(), self.member_base)

    def test_coder_commit_needs_the_member_landing_body(self) -> None:
        self.edit()
        git(self.sidecar, "commit", "-q", "--no-verify", "-am", "T001: Change app", "-m", "free text")
        with self.assertRaisesRegex(isolation.IsolationError, "body"):
            self.land()
        self.assertEqual(self.bound_tip(), self.member_base)

    def test_conflict_leaves_both_repos_unchanged(self) -> None:
        (self.bound / "app.py").write_bytes("other\n".encode("utf-8"))
        git(self.bound, "commit", "-q", "--no-verify", "-am", "other landing")
        moved = self.bound_tip()
        self.edit()
        with self.assertRaisesRegex(isolation.IsolationError, "conflict"):
            self.land()
        self.assertEqual(self.bound_tip(), moved)
        self.assertEqual(git(self.bound, "status", "--porcelain"), "")
        self.assertEqual(git(self.coordinator, "rev-parse", "HEAD"), self.base)
        self.assertFalse(self.journal().exists())

    def test_landing_refuses_while_a_journal_is_pending(self) -> None:
        self.edit()
        self.journal().parent.mkdir(parents=True, exist_ok=True)
        self.journal().write_bytes("{}".encode("utf-8"))
        with self.assertRaisesRegex(isolation.IsolationError, "recover_member_landing"):
            self.land()

    def crash_then_recover(self, step: str) -> None:
        self.edit()
        with mock.patch.object(isolation, step, side_effect=RuntimeError("crash")):
            with self.assertRaisesRegex(RuntimeError, "crash"):
                self.land()
        self.assertTrue(self.journal().exists())
        result = isolation.recover_member_landing(self.coordinator, "T001")
        self.assertEqual(result["state"], "landed")
        self.assert_landed_once()

    def test_crash_before_the_cherry_pick_resumes_the_landing(self) -> None:
        self.crash_then_recover("_pick_member_landing")

    def test_pending_member_journal_blocks_next_task_until_recovery(self) -> None:
        second_file = self.prepare_second_task()
        self.edit()
        with mock.patch.object(isolation, "_pick_member_landing", side_effect=RuntimeError("crash")):
            with self.assertRaisesRegex(RuntimeError, "crash"):
                self.land()
        self.assertEqual(self.bound_tip(), self.member_base)
        with self.assertRaisesRegex(isolation.IsolationError, "T001.*recover_member_landing"):
            isolation.land_member(self.coordinator, "web", "T002", "Add config", second_file,
                                  self.second_base, self.member_base)
        self.assertTrue(self.journal().exists())
        self.assertFalse(self.journal().with_name("T002.json").exists())
        self.assertEqual(self.bound_tip(), self.member_base)
        first = isolation.recover_member_landing(self.coordinator, "T001")
        second = isolation.land_member(self.coordinator, "web", "T002", "Add config", second_file,
                                       self.second_base, self.member_base)
        self.assertEqual(git(self.bound, "rev-parse", f"{second['landing']}^"), first["landing"])
        self.assertEqual(git(self.coordinator, "log", "-2", "--format=%s").splitlines(),
                         ["T002: Add config", "T001: Change app"])
        self.assertFalse(self.journal().exists())
        self.assertFalse(self.journal().with_name("T002.json").exists())

    def test_crash_after_the_cherry_pick_does_not_pick_twice(self) -> None:
        original = isolation._record_member_journal

        def pick_then_crash(path, journal):
            if journal.get("landing"):
                raise RuntimeError("crash")
            return original(path, journal)

        self.edit()
        with mock.patch.object(isolation, "_record_member_journal", side_effect=pick_then_crash):
            with self.assertRaisesRegex(RuntimeError, "crash"):
                self.land()
        tip = self.bound_tip()
        self.assertNotEqual(tip, self.member_base)
        isolation.recover_member_landing(self.coordinator, "T001")
        self.assertEqual(self.bound_tip(), tip)
        self.assert_landed_once()

    def test_crash_before_the_record_writes_the_record_only(self) -> None:
        self.crash_then_recover("_write_member_record")

    def test_crash_after_staging_the_record_recovers_once(self) -> None:
        self.edit()
        original = isolation.git_output

        def crash_before_commit(repo, *arguments):
            if repo == self.coordinator and arguments[0] == "commit":
                raise RuntimeError("crash")
            return original(repo, *arguments)

        with mock.patch.object(isolation, "git_output", side_effect=crash_before_commit):
            with self.assertRaisesRegex(RuntimeError, "crash"):
                self.land()
        self.assertEqual(git(self.coordinator, "diff", "--cached", "--name-only"), TASK_FILE)
        result = isolation.recover_member_landing(self.coordinator, "T001")
        self.assert_landed_once(result)
        self.assertEqual(git(self.coordinator, "rev-list", "--count", f"{self.base}..HEAD"), "1")

    def test_recovery_refuses_a_different_staged_task_file(self) -> None:
        self.edit()
        original = isolation.git_output

        def crash_before_commit(repo, *arguments):
            if repo == self.coordinator and arguments[0] == "commit":
                raise RuntimeError("crash")
            return original(repo, *arguments)

        with mock.patch.object(isolation, "git_output", side_effect=crash_before_commit):
            with self.assertRaisesRegex(RuntimeError, "crash"):
                self.land()
        task = self.coordinator / TASK_FILE
        stamped = task.read_text(encoding="utf-8")
        task.write_bytes((stamped + "- unrelated\n").encode("utf-8"))
        git(self.coordinator, "add", TASK_FILE)
        task.write_bytes(stamped.encode("utf-8"))
        with self.assertRaisesRegex(isolation.IsolationError, "coordinator worktree is dirty"):
            isolation.recover_member_landing(self.coordinator, "T001")

    def test_recovery_requires_the_coordinator_state_branch(self) -> None:
        self.edit()
        git(self.coordinator, "checkout", "-q", "-b", "gsd-path/M002")
        with self.assertRaisesRegex(isolation.IsolationError, "STATE bound branch"):
            self.land()
        self.assertEqual(self.bound_tip(), self.member_base)
        git(self.coordinator, "checkout", "-q", "gsd-path/M001")
        with mock.patch.object(isolation, "_write_member_record", side_effect=RuntimeError("crash")):
            with self.assertRaises(RuntimeError):
                self.land()
        landing = self.bound_tip()
        git(self.coordinator, "checkout", "-q", "gsd-path/M002")
        self.assertEqual(git(self.coordinator, "rev-parse", "HEAD"), self.base)
        with self.assertRaisesRegex(isolation.IsolationError, "STATE bound branch"):
            isolation.recover_member_landing(self.coordinator, "T001")
        self.assertTrue(self.journal().exists())
        self.assertEqual(self.bound_tip(), landing)
        self.assertEqual(git(self.coordinator, "rev-parse", "HEAD"), self.base)
        git(self.coordinator, "checkout", "-q", "gsd-path/M001")
        self.assert_landed_once(isolation.recover_member_landing(self.coordinator, "T001"))

    def test_crash_after_record_commit_reuses_proven_record(self) -> None:
        self.edit()
        with mock.patch.object(Path, "unlink", side_effect=RuntimeError("crash")):
            with self.assertRaisesRegex(RuntimeError, "crash"):
                self.land()
        record = git(self.coordinator, "rev-parse", "HEAD")
        result = isolation.recover_member_landing(self.coordinator, "T001")
        self.assertEqual(result["commit"], record)
        self.assertEqual(git(self.coordinator, "rev-parse", "HEAD"), record)
        self.assert_landed_once(result)

    def test_recovery_blocks_moved_tip_after_landing_was_recorded(self) -> None:
        self.edit()
        with mock.patch.object(isolation, "_write_member_record", side_effect=RuntimeError("crash")):
            with self.assertRaises(RuntimeError):
                self.land()
        (self.bound / "other.py").write_bytes("other\n".encode("utf-8"))
        git(self.bound, "add", "other.py")
        git(self.bound, "commit", "-q", "--no-verify", "-m", "other landing")
        moved = self.bound_tip()
        with self.assertRaisesRegex(isolation.IsolationError, "moved"):
            isolation.recover_member_landing(self.coordinator, "T001")
        self.assertEqual(self.bound_tip(), moved)
        self.assertEqual(git(self.coordinator, "rev-parse", "HEAD"), self.base)
        self.assertTrue(self.journal().exists())

    def test_landing_and_recovery_reject_changed_immutable_task_contract(self) -> None:
        self.edit()
        task = self.coordinator / TASK_FILE
        task.write_bytes(TASK.replace("repo: web", "repo: sdk").encode("utf-8"))
        with self.assertRaisesRegex(isolation.IsolationError, "contract differs"):
            self.land()
        self.assertEqual(self.bound_tip(), self.member_base)
        task.write_bytes(TASK.encode("utf-8"))
        with mock.patch.object(isolation, "_write_member_record", side_effect=RuntimeError("crash")):
            with self.assertRaises(RuntimeError):
                self.land()
        landing = self.bound_tip()
        task.write_bytes(TASK.replace("repo: web", "repo: sdk").encode("utf-8"))
        with self.assertRaisesRegex(isolation.IsolationError, "contract differs"):
            isolation.recover_member_landing(self.coordinator, "T001")
        self.assertEqual(self.bound_tip(), landing)
        self.assertEqual(git(self.coordinator, "rev-parse", "HEAD"), self.base)
        self.assertTrue(self.journal().exists())

    def test_recovery_refuses_staged_coordinator_file_before_record(self) -> None:
        self.edit()
        with mock.patch.object(isolation, "_write_member_record", side_effect=RuntimeError("crash")):
            with self.assertRaises(RuntimeError):
                self.land()
        state = self.coordinator / ".project" / "STATE.md"
        state.write_bytes((STATE + "extra\n").encode("utf-8"))
        git(self.coordinator, "add", ".project/STATE.md")
        with self.assertRaisesRegex(isolation.IsolationError, "coordinator worktree is dirty"):
            isolation.recover_member_landing(self.coordinator, "T001")
        self.assertEqual(git(self.coordinator, "rev-parse", "HEAD"), self.base)
        self.assertTrue(self.journal().exists())

    def test_recovery_blocks_when_someone_else_moved_the_member_branch(self) -> None:
        self.edit()
        with mock.patch.object(isolation, "_pick_member_landing", side_effect=RuntimeError("crash")):
            with self.assertRaises(RuntimeError):
                self.land()
        (self.bound / "other.py").write_bytes("x\n".encode("utf-8"))
        git(self.bound, "add", "-A")
        git(self.bound, "commit", "-q", "--no-verify", "-m", "someone else")
        with self.assertRaisesRegex(isolation.IsolationError, "moved"):
            isolation.recover_member_landing(self.coordinator, "T001")
        self.assertTrue(self.journal().exists())

    def test_recovery_without_a_journal_is_a_no_op(self) -> None:
        self.assertEqual(isolation.recover_member_landing(self.coordinator, "T001")["state"], "none")

    def test_git_guard_refuses_direct_commits_on_the_member_bound_branch(self) -> None:
        (self.bound / "app.py").write_bytes("direct\n".encode("utf-8"))
        git(self.bound, "add", "app.py")
        guarded = subprocess.run([sys.executable, str(GIT_GUARD), "pre-commit"], cwd=self.bound,
                                 encoding="utf-8", errors="replace", capture_output=True, check=False)
        self.assertNotEqual(guarded.returncode, 0)
        self.assertIn("gsd-path/acme-M001", guarded.stderr)
        git(self.bound, "reset", "-q", "--hard")
        side = subprocess.run([sys.executable, str(GIT_GUARD), "pre-commit"], cwd=self.sidecar,
                              encoding="utf-8", errors="replace", capture_output=True, check=False)
        self.assertEqual(side.returncode, 0, side.stderr)


class MemberUpstreamTests(unittest.TestCase):
    initial_app = b"".join(f"line {i}\n".encode() for i in range(1, 101))
    initial_helper = initial_app.replace(b"line", b"helper")
    task_contract = TASK.replace("  - app.py", "  - app.py\n  - helper.py\n  - src")
    setUp = MemberLandingTests.setUp
    tearDown = MemberLandingTests.tearDown
    edit = MemberLandingTests.edit
    land = MemberLandingTests.land
    bound_tip = MemberLandingTests.bound_tip
    prepare_second_task = MemberLandingTests.prepare_second_task

    def advance(self, path="lib.py", content=b"upstream\n"):
        (self.member / path).write_bytes(content)
        git(self.member, "add", path)
        git(self.member, "commit", "-q", "-m", "upstream")
        git(self.member, "update-ref", "refs/remotes/origin/main", "HEAD")
        return git(self.member, "rev-parse", "HEAD")

    def merge(self, refusal=None):
        before = self.bound_tip(), git(self.bound, "status", "--porcelain")
        result = subprocess.run(
            [sys.executable, "-B", str(ROOT / "scripts/isolation.py"), "merge-member-upstream",
             "--repo", str(self.coordinator), "--member", "web"],
            encoding="utf-8", errors="replace", capture_output=True)
        if refusal:
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertRegex(result.stderr, refusal)
            self.assertEqual((self.bound_tip(), git(self.bound, "status", "--porcelain")), before)
            return result.stderr
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def verdicts(self):
        return {row["task_id"]: row["verdict"] for row in
                isolation.recover(self.coordinator, Path(".project/tasks"))["tasks"]}

    def test_landed_and_later_task_recover_across_one_merge(self):
        from scripts import build_state
        plan = self.coordinator / ".project/plan/PLAN.md"
        plan.parent.mkdir()
        plan.write_bytes(b"## Wave 1\n")
        git(self.coordinator, "add", str(plan))
        git(self.coordinator, "commit", "-qm", "plan wave")
        self.edit()
        first = self.land()
        upstream = self.advance()
        merged = self.merge()
        self.assertEqual((merged["state"], merged["member"], merged["bound"], merged["was"], merged["upstream"]),
                         ("merged", "web", self.bound_tip(), first["landing"], upstream))
        self.assertIn("before this merge", merged["note"])
        self.assertIn("at ship", merged["note"])
        self.assertEqual(git(self.bound, "show", "-s", "--format=%P"), f"{first['landing']} {upstream}")
        self.assertEqual(git(self.bound, "show", "-s", "--format=%B"),
                         f"merge: member default branch main into gsd-path/acme-M001\n\nUpstream: {upstream}")
        self.assertEqual(git(self.coordinator, "rev-parse", "HEAD"), first["commit"])
        self.assertEqual(git(self.coordinator, "status", "--porcelain"), "")
        self.assertEqual(self.verdicts(), {"T001": "recovered"})
        self.assertEqual(self.merge()["state"], "current")
        self.assertEqual(self.bound_tip(), merged["bound"])
        task = self.prepare_second_task()
        sidecar = isolation.sidecar_root(self.member, "task", "acme-T002")
        self.assertTrue((sidecar / "lib.py").is_file())
        isolation.land_member(self.coordinator, "web", "T002", "Add config", task, self.second_base, merged["bound"])
        self.assertEqual(self.verdicts(), {"T001": "recovered", "T002": "recovered"})
        self.assertIsNone(build_state.ready(str(self.coordinator))["current_wave"])

    def test_running_task_stays_isolated_and_lands_on_merge(self):
        self.advance()
        self.merge()
        self.assertFalse((self.sidecar / "lib.py").exists())
        self.assertEqual(git(self.bound, "rev-parse", "HEAD^1"), self.member_base)
        self.edit()
        self.land()
        self.assertEqual(self.verdicts(), {"T001": "recovered"})

    def test_isolated_task_blocks_overlap_before_activation_and_during_prepare(self):
        isolation.deactivate_member_task(self.coordinator, "web", "T001")
        isolation.retire_member_task(self.coordinator, "web", "T001")
        self.advance("app.py", self.initial_app.replace(b"line 1\n", b"upstream\n"))
        started, release = threading.Event(), threading.Event()

        def prepare(*args):
            started.set()
            self.assertTrue(release.wait(30))

        with mock.patch.object(isolation, "run_member_prepare", prepare), \
                concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(isolation.isolate_member_task, self.coordinator, "web", "T001")
            try:
                self.assertTrue(started.wait(30))
                self.assertIn(str(self.bound), self.merge("T001.*app.py.*land or end"))
            finally:
                release.set()
            self.assertEqual(future.result()["member_base"], self.member_base)
        self.merge("T001.*app.py.*land or end")
        isolation.activate_member_task(self.coordinator, "web", "T001", "coder", TASK_FILE, self.base)
        self.edit(text=self.initial_app.decode().replace("line 100\n", "task\n"))
        self.land()
        self.assertEqual(self.merge()["state"], "merged")
        self.assertEqual(git(self.bound, "show", "HEAD:app.py").splitlines()[::99], ["upstream", "task"])
        self.assertEqual(self.verdicts(), {"T001": "recovered"})

    def test_same_file_merge_waits_until_task_lands(self):
        work = self.initial_app.replace(b"line 100\n", b"task\n")
        self.edit(text=work.decode())
        self.advance("app.py", self.initial_app.replace(b"line 1\n", b"upstream\n"))
        self.merge("T001.*app.py.*land or end.*same command")
        self.assertEqual((self.sidecar / "app.py").read_bytes(), work)
        self.assertEqual(git(self.coordinator, "rev-parse", "HEAD"), self.base)
        self.assertEqual(git(self.coordinator, "status", "--porcelain"), "")
        self.land()
        self.assertEqual(self.merge()["state"], "merged")
        self.assertEqual(git(self.bound, "show", "HEAD:app.py").splitlines()[::99], ["upstream", "task"])
        self.assertEqual(self.verdicts(), {"T001": "recovered"})

    def test_rename_checks_source_and_declared_destination_folder(self):
        (self.member / "src/nested").mkdir(parents=True)
        git(self.member, "mv", "app.py", "src/nested/new.py")
        git(self.member, "commit", "-qm", "rename")
        git(self.member, "update-ref", "refs/remotes/origin/main", "HEAD")
        self.merge("T001.*app.py.*src/nested/new.py")

    def test_upstream_directory_move_preserves_running_task_path(self):
        git(self.member, "config", "merge.directoryRenames", "true")
        self.edit("src/old/local.py", "first\n")
        first = self.land()
        task = self.prepare_second_task("src/old/local.py", b"second\n")
        git(self.member, "mv", "src/old", "src/new")
        git(self.member, "commit", "-qm", "move directory")
        git(self.member, "update-ref", "refs/remotes/origin/main", "HEAD")
        self.merge("T002.*src/old/local.py.*land or end T002.*retire-member-task")
        self.assertEqual(git(self.member, "config", "merge.directoryRenames"), "true")
        isolation.land_member(self.coordinator, "web", "T002", "Add config", task, self.second_base, first["landing"])
        self.assertEqual(git(self.bound, "show", "HEAD:src/old/local.py"), "second")
        self.assertEqual(self.verdicts(), {"T001": "recovered", "T002": "recovered"})

    def test_upstream_directory_move_protects_sidecar_only_addition(self):
        git(self.member, "config", "merge.directoryRenames", "true")
        self.edit()
        self.land()
        task = self.prepare_second_task("src/old/local.py")
        git(self.member, "mv", "src/old", "src/new")
        git(self.member, "commit", "-qm", "move directory")
        git(self.member, "update-ref", "refs/remotes/origin/main", "HEAD")
        self.merge("T002.*src/old/local.py.*land or end")
        (self.member / "src/old").mkdir()
        self.advance("src/old/remaining.py")
        merged = self.merge()
        self.assertEqual(merged["state"], "merged")
        isolation.land_member(self.coordinator, "web", "T002", "Add config", task, self.second_base, merged["was"])
        self.assertEqual(git(self.bound, "show", "HEAD:src/old/local.py"), "added")
        self.assertEqual(self.verdicts(), {"T001": "recovered", "T002": "recovered"})

    def assert_running_directory_move_keeps_upstream_addition(self):
        self.edit()
        first = self.land()
        task = ".project/tasks/T002-move.md"
        contract = TASK.replace("T001", "T002").replace("Change app", "Move folder").replace(
            "app.py", "src/old/base.py\n  - src/new/base.py")
        (self.coordinator / task).write_bytes(contract.encode())
        git(self.coordinator, "add", task)
        git(self.coordinator, "commit", "-qm", "add move task")
        base = git(self.coordinator, "rev-parse", "HEAD")
        sidecar = Path(isolation.isolate_member_task(self.coordinator, "web", "T002")["worktree"])
        isolation.activate_member_task(self.coordinator, "web", "T002", "coder", task, base)
        (sidecar / "src/old").rename(sidecar / "src/new")
        self.advance("src/old/added.py")
        self.assertEqual(self.merge()["state"], "merged")
        isolation.land_member(self.coordinator, "web", "T002", "Move folder", task, base, first["landing"])
        self.assertEqual(git(self.bound, "show", "HEAD:src/new/base.py"), "base")
        self.assertEqual(git(self.bound, "show", "HEAD:src/old/added.py"), "upstream")
        self.assertFalse((self.bound / "src/new/added.py").exists())
        self.assertEqual(self.verdicts(), {"T001": "recovered", "T002": "recovered"})

    def test_running_directory_move_with_git_defaults(self):
        self.assert_running_directory_move_keeps_upstream_addition()

    def test_running_directory_move_with_directory_renames_enabled(self):
        git(self.member, "config", "merge.directoryRenames", "true")
        self.assert_running_directory_move_keeps_upstream_addition()
        self.assertEqual(git(self.member, "config", "merge.directoryRenames"), "true")

    def test_landed_directory_move_does_not_relocate_upstream_addition(self):
        git(self.member, "config", "merge.directoryRenames", "true")
        (self.sidecar / "src/old").rename(self.sidecar / "src/new")
        self.land()
        self.advance("src/old/added.py")
        self.merge("conflict.*added.py")
        self.assertFalse((self.bound / "src/new/added.py").exists())

    def test_upstream_edit_follows_landed_rename(self):
        git(self.member, "config", "diff.renameLimit", "1")
        git(self.member, "config", "merge.renameLimit", "1000")
        service = self.initial_app.replace(b"line 50\n", b"service\n")
        (self.sidecar / "app.py").unlink()
        (self.sidecar / "helper.py").unlink()
        (self.sidecar / "src/service.py").write_bytes(service)
        (self.sidecar / "src/tools.py").write_bytes(self.initial_helper.replace(b"helper 50\n", b"tools\n"))
        first = self.land()
        task = self.prepare_second_task("src/service.py", service.replace(b"line 100\n", b"task\n"))
        self.advance("app.py", self.initial_app.replace(b"line 1\n", b"upstream\n"))
        self.merge("T002.*src/service.py")
        isolation.land_member(self.coordinator, "web", "T002", "Add config", task, self.second_base, first["landing"])
        self.assertEqual(self.merge()["state"], "merged")
        self.assertEqual(git(self.bound, "show", "HEAD:src/service.py").splitlines()[::99], ["upstream", "task"])

    def test_failed_verify_retains_overlap_until_retry(self):
        self.edit(text=self.initial_app.decode().replace("line 100\n", "task\n"))
        isolation.deactivate_member_task(self.coordinator, "web", "T001")
        self.advance("app.py", self.initial_app.replace(b"line 1\n", b"upstream\n"))
        self.merge("T001.*app.py")
        isolation.reauthorize_member_task(self.coordinator, "web", "T001")
        self.land()
        self.assertEqual(self.merge()["state"], "merged")
        self.assertEqual(self.verdicts(), {"T001": "recovered"})

    def test_retired_activation_does_not_block_merge(self):
        isolation.deactivate_member_task(self.coordinator, "web", "T001")
        isolation.retire_member_task(self.coordinator, "web", "T001")
        self.advance("app.py")
        self.assertEqual(self.merge()["state"], "merged")

    def test_unstarted_task_does_not_block_merge(self):
        pending = TASK.replace("T001", "T002").replace("app.py", "lib.py")
        (self.coordinator / ".project/tasks/T002-add.md").write_bytes(pending.encode())
        git(self.coordinator, "add", "-A")
        git(self.coordinator, "commit", "-qm", "add pending task")
        self.advance()
        self.assertEqual(self.merge()["state"], "merged")

    def test_pending_landing_must_be_recovered_first(self):
        self.edit()
        with mock.patch.object(isolation, "_finish_member_landing", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.land()
        self.advance()
        self.assertIn(str(self.coordinator), self.merge("pending landing T001.*resume build.*recover"))
        isolation.recover_member_landing(self.coordinator, "T001")
        self.assertEqual(self.merge()["state"], "merged")
        self.assertEqual(self.verdicts(), {"T001": "recovered"})

    def test_dirty_and_conflicting_paths_are_preserved(self):
        self.edit()
        self.land()
        self.advance("app.py")
        scratch = self.bound / "my notes.txt"
        scratch.write_bytes(b"mine")
        self.assertIn(str(self.bound), self.merge("dirty.*my notes.txt.*save.*retry"))
        self.assertEqual(scratch.read_bytes(), b"mine")
        scratch.unlink()
        self.assertIn(str(self.bound), self.merge("conflict.*app.py.*ask.*retry"))
        self.assertEqual(git(self.bound, "show", "HEAD:app.py"), "v2")
        self.assertEqual(self.verdicts(), {"T001": "recovered"})

    def test_removed_origin_does_not_merge_local_work(self):
        self.advance()
        git(self.member, "remote", "remove", "origin")
        self.assertIn(str(self.member), self.merge("origin.*restore.*MEMBERS.md"))

    def test_recorded_resolution_cannot_hide_a_conflict(self):
        self.edit()
        self.edit("helper.py", "local helper\n")
        self.land()
        git(self.bound, "config", "rerere.enabled", "true")
        git(self.bound, "config", "rerere.autoupdate", "true")
        upstream = self.advance("app.py")
        git(self.bound, "merge", "--no-commit", upstream, check=False)
        self.assertEqual(git(self.bound, "rerere", "status"), "app.py")
        (self.bound / "app.py").write_bytes(b"recorded resolution\n")
        git(self.bound, "rerere")
        git(self.bound, "merge", "--abort")

        self.advance("helper.py", b"upstream helper\n")
        error = self.merge("conflict: .*app.py")
        self.assertIn("helper.py", error)
        self.assertIn("merge aborted", error)
        self.assertEqual(git(self.bound, "config", "rerere.enabled"), "true")

    def interrupt_merge(self, committed=False):
        upstream = self.advance()
        message = f"merge: member default branch main into gsd-path/acme-M001\n\nUpstream: {upstream}"
        # A kill in prepare-commit-msg leaves the automatic merge staged.
        git(self.bound, "merge", "--no-ff", "--no-commit", "-m", message, upstream)
        if committed:
            # post-merge runs after the ref moves but before Git removes MERGE_HEAD.
            tree = git(self.bound, "write-tree")
            tip = git(self.bound, "commit-tree", tree, "-p", "HEAD", "-p", upstream, "-m", message)
            git(self.bound, "update-ref", "HEAD", tip, self.member_base)
        return upstream

    def test_retry_interrupted_before_commit(self):
        upstream = self.interrupt_merge()
        self.assertEqual(self.merge()["state"], "merged")
        self.assertEqual(git(self.bound, "show", "-s", "--format=%P"), f"{self.member_base} {upstream}")
        self.assertEqual(git(self.bound, "status", "--porcelain"), "")

    def test_retry_interrupted_after_commit(self):
        self.interrupt_merge(committed=True)
        tip = self.bound_tip()
        self.assertEqual(self.merge()["state"], "current")
        self.assertEqual(self.bound_tip(), tip)
        self.assertNotEqual(isolation.run_git(self.bound, "rev-parse", "--verify", "MERGE_HEAD").returncode, 0)

    def test_retry_preserves_edits_after_interruption(self):
        self.interrupt_merge()
        (self.bound / "lib.py").write_bytes(b"mine\n")
        git(self.bound, "add", "lib.py")
        self.merge("unfinished merge.*lib.py.*owner.*finish or abort")
        self.assertEqual(git(self.bound, "show", ":lib.py"), "mine")

    def test_ignored_file_is_never_replaced_by_upstream(self):
        self.advance()
        (self.member / ".git/info/exclude").write_bytes(b"lib.py\n")
        (self.bound / "lib.py").write_bytes(b"mine")
        self.assertIn(str(self.bound), self.merge("ignored.*lib.py.*move.*retry"))
        self.assertEqual((self.bound / "lib.py").read_bytes(), b"mine")

    def test_failed_unlink_restores_partial_checkout_without_merge_head(self):
        self.edit()
        self.land()
        git(self.member, "rm", "src/old/base.py")
        self.advance("aaa.py")
        self.advance("helper.py")
        self.advance("zzz.py")
        (self.member / ".git/info/exclude").write_bytes(b"*.py\n")
        (self.bound / "mine.py").write_bytes(b"mine")
        original = isolation.run_git

        def locked(repo, *args, **kwargs):
            if "--no-ff" in args:
                # Git could not unlink helper.py and never wrote its new index.
                for name in ("aaa.py", "zzz.py"):
                    (repo / name).write_bytes(b"upstream\n")
                (repo / "src/old/base.py").unlink()
                return subprocess.CompletedProcess(args, 1, "", "unable to unlink old 'helper.py'")
            return original(repo, *args, **kwargs)

        before = self.bound_tip()
        with mock.patch.object(isolation, "run_git", locked), self.assertRaises(isolation.IsolationError) as error:
            isolation.merge_member_upstream(self.coordinator, "web")
        self.assertEqual(self.bound_tip(), before)
        self.assertFalse((self.bound / "aaa.py").exists())
        self.assertFalse((self.bound / "zzz.py").exists())
        self.assertEqual((self.bound / "mine.py").read_bytes(), b"mine")
        self.assertEqual(git(self.bound, "status", "--porcelain"), "")
        self.assertIn(str(self.bound), str(error.exception))
        self.assertRegex(str(error.exception), "helper.py.*close.*retry")

    def test_unfinished_merge_is_left_for_its_owner(self):
        upstream = self.advance()
        git(self.bound, "merge", "--no-ff", "--no-commit", upstream)
        error = self.merge("unfinished merge.*owner.*finish or abort")
        self.assertIn(str(self.bound), error)
        self.assertNotIn("MERGE_HEAD", error)
        self.assertEqual(git(self.bound, "rev-parse", "MERGE_HEAD"), upstream)
        self.assertEqual(git(self.bound, "show", ":lib.py"), "upstream")

    def test_rewrite_before_first_merge_and_rewind_after_merge(self):
        upstream = self.advance()
        ref = "refs/remotes/origin/main"
        unrelated = git(self.member, "commit-tree", "HEAD^{tree}", "-m", "replacement root")
        git(self.member, "update-ref", ref, unrelated)
        self.assertIn(str(self.member), self.merge("rewritten.*lib.py.*restore.*retry"))
        git(self.member, "update-ref", ref, upstream)
        self.merge()
        self.edit()
        self.land()
        git(self.member, "update-ref", ref, self.member_base)
        self.assertIn(str(self.member), self.merge("rewritten.*lib.py.*restore.*retry"))

    def test_missing_upstream_blob_is_not_fetched_from_promisor(self):
        upstream = self.advance()
        blob = git(self.member, "rev-parse", "HEAD:lib.py")
        origin = self.root / "origin.git"
        git(self.root, "clone", "--bare", "--no-local", str(self.member), str(origin))
        git(origin, "config", "uploadpack.allowFilter", "true")
        recorded = git(self.member, "config", "--get", "remote.origin.url")
        git(self.member, "config", f"url.{origin.as_uri()}.insteadOf", recorded)
        git(self.member, "config", "remote.origin.promisor", "true")
        loose_blob = self.member / ".git/objects" / blob[:2] / blob[2:]
        loose_blob.chmod(0o600)  # Windows refuses to delete read-only Git objects.
        loose_blob.unlink()
        with mock.patch.dict(os.environ, {"GIT_NO_LAZY_FETCH": "0"}):
            self.merge("lib.py|" + blob)
        git_environment = isolation._common.git_environment

        def older_git_environment():
            env = git_environment()
            env.pop("GIT_NO_LAZY_FETCH", None)
            return env

        errors = io.StringIO()
        with mock.patch.dict(os.environ, {"GIT_ALLOW_PROTOCOL": "file"}):
            with mock.patch.object(isolation._common, "git_environment", older_git_environment), \
                    contextlib.redirect_stderr(errors):
                code = isolation.main(["merge-member-upstream", "--repo", str(self.coordinator), "--member", "web"])
            self.assertEqual(os.environ["GIT_ALLOW_PROTOCOL"], "file")
        self.assertEqual(code, 1, errors.getvalue())
        self.assertEqual(self.bound_tip(), self.member_base)
        self.assertIn("?" + blob, git(self.member, "rev-list", "--objects", "--missing=print", upstream))

    def test_failed_prepare_hook_reports_aborted_merge(self):
        self.advance()
        hooks = self.root / "hooks"
        hooks.mkdir()
        git(self.member, "config", "core.hooksPath", hooks.as_posix())
        hook = hooks / "prepare-commit-msg"
        hook.write_bytes(b"#!/bin/sh\necho 'member preparation blocked' >&2\nexit 1\n")
        hook.chmod(0o755)
        error = self.merge("member preparation blocked")
        self.assertNotIn("git commit", error)
        self.assertIn("merge aborted", error)
        self.assertNotEqual(isolation.run_git(self.bound, "rev-parse", "--verify", "MERGE_HEAD").returncode, 0)

    def test_changed_origin_cannot_supply_a_descendant(self):
        git(self.member, "remote", "set-url", "origin", "https://github.com/fork/web.git")
        self.advance()
        self.merge("web.*origin.*MEMBERS.md")

    def test_other_remote_cannot_authorize_a_stale_origin_ref(self):
        git(self.member, "remote", "rename", "origin", "other")
        self.advance()
        self.merge("web.*origin.*MEMBERS.md")

    def test_missing_remote_ref_does_not_merge_local_work(self):
        self.advance()
        git(self.member, "update-ref", "-d", "refs/remotes/origin/main")
        self.assertIn(str(self.member), self.merge("origin/main.*fetch.*retry"))

    def test_member_cannot_move_after_build(self):
        self.advance()
        state = self.coordinator / ".project/STATE.md"
        state.write_bytes(state.read_bytes().replace(b"phase: build", b"phase: ship"))
        self.merge("build")

    def test_installed_guards_and_signing_rule(self):
        from scripts import guard_hook, install
        from tests.test_member_install import GUARD_LAUNCHER
        script = (ROOT / "scripts/isolation.py").as_posix()
        command = f'python3 -B "{script}" merge-member-upstream --repo "{self.coordinator.as_posix()}" --member web'
        self.assertIsNone(guard_hook.command_denial(command, [str(self.coordinator)]))
        self.assertIsNotNone(guard_hook.command_denial(command + " && git push --force", [str(self.coordinator)]))
        self.advance()
        launcher = self.coordinator / ".gsd-path/git_guard.py"
        launcher.parent.mkdir()
        launcher.write_bytes(GUARD_LAUNCHER.encode("utf-8"))
        install.install_member_hooks(self.coordinator, self.member)
        for args in (["commit", "--allow-empty", "-m", "hand"], ["merge", "--no-ff", "--no-edit", "main"]):
            refused = isolation.run_git(self.bound, *args)
            self.assertNotEqual(refused.returncode, 0)
            self.assertIn("direct commits on the member bound branch", refused.stderr)
        git(self.bound, "merge", "--abort")
        git(self.member, "config", "commit.gpgsign", "true")
        git(self.member, "config", "gpg.program", "missing-signing-program-599")
        self.merge("missing-signing-program-599")
        git(self.member, "config", "commit.gpgsign", "false")
        self.assertEqual(self.merge()["state"], "merged")


class MasterMemberLandingTests(unittest.TestCase):
    """A member whose recorded default branch is master builds and lands as a main member does."""
    member_default = "master"
    setUp = MemberLandingTests.setUp
    tearDown = MemberLandingTests.tearDown
    land = MemberLandingTests.land
    edit = MemberLandingTests.edit
    journal = MemberLandingTests.journal
    bound_tip = MemberLandingTests.bound_tip
    assert_landed_once = MemberLandingTests.assert_landed_once

    def test_member_task_lands_on_a_bound_branch_cut_from_the_recorded_default_branch(self) -> None:
        self.assertEqual(self.member_base, git(self.member, "rev-parse", "refs/remotes/origin/master"))
        self.assertEqual(git(self.member, "for-each-ref", "refs/remotes/origin/main", "refs/heads/main"), "")
        self.edit()
        self.assert_landed_once(self.land())


if __name__ == "__main__":
    unittest.main()
