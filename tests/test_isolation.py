import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Optional
from unittest import mock

from scripts import build_state, isolation, pipeline_git
from tests._platform import posix_permissions_only, requires_symlink


PROJECT_ROOT = Path(__file__).resolve().parents[1]
TASK_FILE = (
    "---\nid: T001\ntitle: add greeting\nwave: 1\ndeps: []\nstatus: in-progress\n"
    "agent: coder\nbase: null\nworktree: active\ntask_branch: active\n"
    "files:\n  - src/app.py\n---\ntask T001\n"
)
ISOLATION_SCRIPT = PROJECT_ROOT / "scripts" / "isolation.py"
BUNDLED_ISOLATION_SCRIPTS = tuple(
    PROJECT_ROOT / relative
    for relative in (
        "skills/gsd-path/scripts/isolation.py",
        "skills/gsd-path-build/scripts/isolation.py",
        "skills/gsd-path-inspect/scripts/isolation.py",
        "skills/gsd-path-docs-audit/scripts/isolation.py",
        "skills/gsd-path-ship/scripts/isolation.py",
    )
)


def git(root: Path, *arguments: str) -> str:
    result = subprocess.run(
        ("git", "-C", str(root), *arguments),
        encoding="utf-8", errors="replace",
        capture_output=True,
        check=True,
    )
    return result.stdout.strip()


class IsolationTests(unittest.TestCase):
    def test_long_path_prefix_handles_drive_unc_and_prefixed_roots(self):
        self.assertEqual(isolation._long_path("C:\\work\\tree"), "\\\\?\\C:\\work\\tree")
        self.assertEqual(
            isolation._long_path("\\\\server\\share\\tree"), "\\\\?\\UNC\\server\\share\\tree"
        )
        self.assertEqual(isolation._long_path("\\\\?\\C:\\work\\tree"), "\\\\?\\C:\\work\\tree")

    def write(self, root: Path, relative: str, content: str) -> None:
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content.encode("utf-8"))

    def init_bound_repo(self, root: Path) -> str:
        git(root, "init", "-b", "gsd-path/M001")
        git(root, "config", "user.email", "test@example.test")
        git(root, "config", "user.name", "Test")
        self.write(root, "src/app.py", "print('base')\n")
        self.write(root, ".project/tasks/T001.md", TASK_FILE)
        git(root, "add", "src/app.py", ".project/tasks/T001.md")
        git(root, "commit", "-q", "-m", "base")
        return git(root, "rev-parse", "HEAD")

    def run_cli(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            (sys.executable, str(ISOLATION_SCRIPT), *arguments),
            encoding="utf-8", errors="replace",
            capture_output=True,
            check=False,
        )

    @requires_symlink
    def test_prune_host_scratch_removes_only_file_free_claude_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            project = Path(temporary) / ".project"
            for relative in (".claude/.cc-writes", "research/.claude/.cc-writes", "research/sub/.claude",
                             "archive/001-old/research/.claude/.cc-writes",
                             "archive/002-now/research/.claude/.cc-writes"):
                (project / relative).mkdir(parents=True)
            self.write(project, "plan/.claude/.cc-writes/kept.txt", "x")
            (project / "discuss").mkdir()
            (project / "discuss" / ".claude").symlink_to(project / "research", target_is_directory=True)

            removed = isolation.prune_host_scratch(project, project / "archive" / "002-now")

            self.assertEqual(sorted(removed), [".claude", "archive/002-now/research/.claude",
                                               "research/.claude", "research/sub/.claude"])
            self.assertFalse((project / ".claude").exists())
            self.assertTrue((project / "research").is_dir())
            self.assertTrue((project / "plan/.claude/.cc-writes/kept.txt").is_file())
            self.assertTrue((project / "discuss/.claude").is_symlink())
            self.assertTrue((project / "archive/001-old/research/.claude/.cc-writes").is_dir())
            self.assertFalse((project / "archive/002-now/research/.claude").exists())

    def test_cli_refuses_a_ref_or_short_sha_and_names_git_rev_parse(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            base = self.init_bound_repo(repo)
            for value in ("HEAD", base[:12]):
                for arguments in (
                    ("isolate-verify", "--base", value, "--name", "probe"),
                    ("checkpoint", "--expected-head", value, "--subject", "build: probe",
                     "--body", "Why: probe", "--allow-path", ".project/STATE.md"),
                ):
                    with self.subTest(value=value, command=arguments[0]):
                        result = self.run_cli(arguments[0], "--repo", str(repo), *arguments[1:])
                        self.assertEqual(result.returncode, 1)
                        self.assertIn(f"must be a full 40-character SHA: {value}", result.stderr)
                        self.assertIn("git rev-parse", result.stderr)
            self.assertEqual(git(repo, "rev-parse", "HEAD"), base)
            self.assertEqual(git(repo, "branch", "--list", "gsd-path-verify/*"), "")

    def test_serial_isolate_uses_bound_branch(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            base = self.init_bound_repo(repo)
            result = isolation.isolate_task(repo, base, "T001", 1)
            self.assertEqual(result["mode"], "serial")
            self.assertIsNone(result["task_branch"])
            self.assertEqual(result["worktree"], str(repo.resolve()))
            self.assertFalse(result["detached"])
            self.assertEqual(git(repo, "branch", "--show-current"), "gsd-path/M001")
            listed = git(repo, "worktree", "list")
            self.assertNotIn("detached", listed)

    def test_parallel_isolate_creates_named_branch_not_detached(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            base = self.init_bound_repo(repo)
            first = isolation.isolate_task(repo, base, "T001", 2)
            second = isolation.isolate_task(repo, base, "T002", 2)
            self.assertEqual(first["mode"], "parallel")
            self.assertEqual(first["task_branch"], "gsd-path-task/T001")
            self.assertFalse(first["detached"])
            worktree = Path(first["worktree"])
            self.assertEqual(git(worktree, "branch", "--show-current"), "gsd-path-task/T001")
            self.assertEqual(git(worktree, "rev-parse", "HEAD"), base)
            self.assertEqual(git(repo, "branch", "--show-current"), "gsd-path/M001")
            listed = git(repo, "worktree", "list")
            self.assertNotIn("detached", listed)
            self.assertIn("gsd-path-task/T002", second["task_branch"])

    def test_parallel_worktree_authorization_requires_isolation_proof(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            base = self.init_bound_repo(repo)
            pending = (
                TASK_FILE.replace("status: in-progress", "status: pending")
                .replace("agent: coder", "agent: null")
                .replace("worktree: active", "worktree: null")
                .replace("task_branch: active", "task_branch: null")
            )
            (repo / ".project" / "tasks" / "T001.md").write_bytes(
                pending.encode("utf-8")
            )
            git(repo, "add", ".project/tasks/T001.md")
            git(repo, "commit", "--amend", "-q", "--no-edit")
            base = git(repo, "rev-parse", "HEAD")
            isolated = isolation.isolate_task(repo, base, "T001", 2)
            worktree = Path(isolated["worktree"])
            task = worktree / ".project" / "tasks" / "T001.md"
            task.write_bytes(
                pending.replace("status: pending", "status: in-progress")
                .replace("agent: null", "agent: coder")
                .replace("base: null", f"base: {base}")
                .replace("worktree: null", f"worktree: {worktree}")
                .replace("task_branch: null", "task_branch: gsd-path-task/T001").encode("utf-8"),
            )

            self.assertFalse(
                isolation.authorized_task_worktree(worktree, "gsd-path/M001")
            )
            task.write_bytes(pending.encode("utf-8"))
            result = isolation.activate_task(
                worktree,
                base,
                "T001",
                "coder",
                ".project/tasks/T001.md",
                "gsd-path-task/T001",
            )
            self.assertEqual("in-progress", result["status"])
            self.assertTrue(
                isolation.authorized_task_worktree(worktree, "gsd-path/M001")
            )
            git(
                worktree,
                "update-ref",
                "-d",
                isolation.task_authorization_ref("T001"),
            )
            self.assertFalse(
                isolation.authorized_task_worktree(worktree, "gsd-path/M001")
            )
            recovered = isolation.activate_task(
                worktree,
                base,
                "T001",
                "coder",
                ".project/tasks/T001.md",
                "gsd-path-task/T001",
            )
            self.assertEqual("in-progress", recovered["status"])
            self.assertTrue(
                isolation.authorized_task_worktree(worktree, "gsd-path/M001")
            )
            deactivated = isolation.deactivate_task(
                worktree, "T001", "gsd-path-task/T001"
            )
            self.assertEqual("deactivated", deactivated["status"])
            retried = isolation.deactivate_task(
                worktree, "T001", "gsd-path-task/T001"
            )
            self.assertEqual("deactivated", retried["status"])
            self.assertFalse(
                isolation.authorized_task_worktree(worktree, "gsd-path/M001")
            )
            self.assertTrue(worktree.exists())
            task.write_bytes(
                task.read_text(encoding="utf-8").replace(
                    f"worktree: {worktree}", "worktree: /tmp/unowned"
                ).encode("utf-8"),
            )
            self.assertFalse(
                isolation.authorized_task_worktree(worktree, "gsd-path/M001")
            )

    def test_parallel_isolation_does_not_remove_a_concurrent_worktree(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            base = self.init_bound_repo(repo)
            branch = isolation.task_branch_name("T001")
            destination = isolation.sidecar_root(repo.resolve(), "task", "T001")
            original = isolation.run_git
            raced = False

            def concurrent_reservation(primary, *arguments, **kwargs):
                nonlocal raced
                if arguments[:2] == ("update-ref", f"refs/heads/{branch}") and not raced:
                    raced = True
                    created = original(
                        primary,
                        "worktree",
                        "add",
                        "-b",
                        branch,
                        str(destination),
                        base,
                    )
                    self.assertEqual(created.returncode, 0, created.stderr)
                    (destination / "other-agent.txt").write_bytes(
                        "live work\n".encode("utf-8")
                    )
                return original(primary, *arguments, **kwargs)

            with mock.patch.object(
                isolation, "run_git", side_effect=concurrent_reservation
            ):
                with self.assertRaisesRegex(isolation.IsolationError, "branch already exists"):
                    isolation.create_named_worktree(repo.resolve(), branch, destination, base)

            self.assertTrue(raced)
            self.assertTrue((destination / "other-agent.txt").is_file())
            self.assertEqual(git(destination, "branch", "--show-current"), branch)
            self.assertEqual(
                git(repo, "show-ref", "--verify", f"refs/heads/{branch}").split()[0],
                base,
            )

    def test_parallel_task_isolation_rejects_a_stale_primary_base(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            base = self.init_bound_repo(repo)
            self.write(repo, ".project/STATE.md", "advanced\n")
            git(repo, "add", ".project/STATE.md")
            git(repo, "commit", "-q", "-m", "advanced")

            with self.assertRaisesRegex(isolation.IsolationError, "primary HEAD"):
                isolation.isolate_task(repo, base, "T001", 2)

    def test_task_isolation_requires_a_clean_primary(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            base = self.init_bound_repo(repo)
            self.write(repo, "src/app.py", "print('dirty')\n")

            with self.assertRaisesRegex(isolation.IsolationError, "clean primary"):
                isolation.isolate_task(repo, base, "T001", 2)

    def test_isolate_verify_names_sidecar_branch(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            base = self.init_bound_repo(repo)
            result = isolation.isolate_verify(repo, base, "wave-1-cycle-1")
            worktree = Path(result["worktree"])
            self.assertEqual(result["branch"], "gsd-path-verify/wave-1-cycle-1")
            self.assertFalse(result["detached"])
            self.assertEqual(
                git(worktree, "branch", "--show-current"),
                "gsd-path-verify/wave-1-cycle-1",
            )
            self.assertNotIn("detached", git(repo, "worktree", "list"))

    def test_verify_isolation_rejects_a_stale_primary_base(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            base = self.init_bound_repo(repo)
            self.write(repo, ".project/STATE.md", "advanced\n")
            git(repo, "add", ".project/STATE.md")
            git(repo, "commit", "-q", "-m", "advanced")

            with self.assertRaisesRegex(isolation.IsolationError, "primary HEAD"):
                isolation.isolate_verify(repo, base, "stale-review")

    def test_verify_isolation_rejects_product_dirt_but_allows_project_outputs(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            base = self.init_bound_repo(repo)
            self.write(repo, "src/app.py", "print('dirty')\n")
            with self.assertRaisesRegex(isolation.IsolationError, "non-.project"):
                isolation.isolate_verify(repo, base, "dirty-review")

            self.write(repo, "src/app.py", "print('base')\n")
            self.write(repo, ".project/review/existing.md", "collected\n")
            result = isolation.isolate_verify(repo, base, "project-dirt-review")
            self.assertEqual(result["base"], base)

    def test_serial_land_commits_on_bound_branch(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            base = self.init_bound_repo(repo)
            isolation.isolate_task(repo, base, "T001", 1)
            self.write(repo, "src/app.py", "print('done')\n")
            self.write(repo, ".project/tasks/T001.md", TASK_FILE + "log\n")
            result = isolation.land(
                repo,
                repo,
                base,
                "T001",
                "add greeting",
                ".project/tasks/T001.md",
                ["src/app.py"],
            )
            self.assertEqual(result["mode"], "serial")
            self.assertEqual(result["subject"], "T001: add greeting")
            self.assertEqual(git(repo, "branch", "--show-current"), "gsd-path/M001")
            self.assertEqual(git(repo, "log", "-1", "--format=%s"), "T001: add greeting")
            body = git(repo, "log", "-1", "--format=%b")
            self.assertIn("Task: .project/tasks/T001.md", body)
            self.assertIn("- src/app.py", body)
            self.assertEqual(git(repo, "rev-parse", "HEAD"), result["commit"])

    def swap_file_and_directory(self, repo: Path, before: str, after: str) -> None:
        """Replace the tracked file `before` with the file `after`; one is below the other."""
        (repo / before).unlink()
        if before.startswith(after + "/"):
            (repo / after).rmdir()
        self.write(repo, after, "the replacement holds other text\n")

    def test_runtime_hotfix_records_and_lands_the_pin(self) -> None:
        # Full recovery: a published replacement runtime, the command's
        # re-verified receipt in both the guard-owned ref and the task Log,
        # and a serial landing that includes the runtime pin (#480).
        with tempfile.TemporaryDirectory() as temporary:
            from unittest import mock as _mock
            home = Path(temporary) / "home"
            home.mkdir()
            environment = _mock.patch.dict(
                os.environ, {"HOME": str(home), "USERPROFILE": str(home)})
            environment.start()
            self.addCleanup(environment.stop)
            source = Path(temporary) / "pkg"
            (source / "scripts").mkdir(parents=True)
            (source / "package.json").write_text(
                '{"version": "9.9.9"}\n', encoding="utf-8")
            import runtime_store
            for name in (*runtime_store.RUNTIME_FILES, *runtime_store.GUARDS,
                         "status_runtime.py"):
                shutil.copyfile(
                    PROJECT_ROOT / "scripts" / name, source / "scripts" / name)
            pin = runtime_store.publish(source)
            repo = Path(temporary) / "repo"
            repo.mkdir()
            self.init_bound_repo(repo)
            pinned = {"schema": "gsd-path/runtime/v1", "version": "1.0.0",
                      "digest": "0" * 64}
            (repo / ".gsd-path").mkdir()
            (repo / ".gsd-path" / "runtime.json").write_text(
                json.dumps(pinned) + "\n", encoding="utf-8")
            git(repo, "add", ".gsd-path/runtime.json")
            git(repo, "commit", "-q", "-m", "pin runtime")
            base = git(repo, "rev-parse", "HEAD")
            # Activation edits stay uncommitted: the recorded base is the
            # committed layer, and the task file lands with the task.
            task = TASK_FILE.replace("base: null", f"base: {base}").replace(
                "worktree: active", f"worktree: {repo}") + (
                "\n## Verify\n\n```bash\ntest -f src/app.py\n```\n")
            self.write(repo, ".project/tasks/T001.md", task)
            self.write(repo, "src/app.py", "print('done')\n")

            result = isolation.runtime_hotfix(
                repo, "T001", pin["digest"], "owner ruling 2026-10-26")

            self.assertEqual(result["new_runtime"], pin["digest"])
            recorded = git(repo, "cat-file", "blob", result["authorization_ref"])
            self.assertIn("runtime-hotfix: task T001", recorded)
            log = (repo / ".project/tasks/T001.md").read_text(encoding="utf-8")
            self.assertIn(result["receipt"], log)
            # The pin change lands with the task under the receipt.
            self.write(repo, ".gsd-path/runtime.json",
                       json.dumps({**pin, "provenance": {"source": "hotfix"}}) + "\n")
            landed = isolation.land(
                repo, repo, result["base"], "T001", "add greeting",
                ".project/tasks/T001.md", ["src/app.py"],
            )
            changed = git(repo, "show", "--name-only", "--format=", landed["commit"]).split()
            self.assertIn(".gsd-path/runtime.json", changed)

    def test_runtime_hotfix_command_refusals(self) -> None:
        # The command refuses an unknown task, a non-active task, a base-less
        # task, a non-serial worktree, a malformed digest, an unpublished
        # runtime, and the already-pinned digest — before any receipt is
        # written (#480).
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            base = self.init_bound_repo(repo)
            # A properly activated serial task: base set, primary worktree.
            active = TASK_FILE.replace("base: null", f"base: {base}").replace(
                "worktree: active", f"worktree: {repo}") + (
                "\n## Verify\n\n```bash\ntest -f src/app.py\n```\n")
            self.write(repo, ".project/tasks/T001.md", active)
            hotfix = lambda *args: isolation.runtime_hotfix(repo, *args)
            with self.assertRaisesRegex(isolation.IsolationError, "missing or ambiguous"):
                hotfix("T999", "1" * 64, "owner ruling")
            with self.assertRaisesRegex(
                isolation.IsolationError, "64-hex digest"):
                hotfix("T001", "not-a-digest", "owner ruling")
            with self.assertRaisesRegex(
                isolation.IsolationError, "not published in the store"):
                hotfix("T001", "1" * 64, "owner ruling")
            with self.assertRaisesRegex(isolation.IsolationError, "one line"):
                hotfix("T001", "1" * 64, "owner\rruling")
            from unittest import mock as _mock
            home = Path(temporary) / "home"
            tampered = home / ".gsd-path" / "runtimes" / ("1" * 64)
            tampered.mkdir(parents=True)
            (tampered / "manifest.json").write_text('{"version": "1"}\n', encoding="utf-8")
            with _mock.patch.dict(os.environ, {"HOME": str(home), "USERPROFILE": str(home)}):
                with self.assertRaisesRegex(
                        isolation.IsolationError, "refused: .*manifest identity mismatch"):
                    hotfix("T001", "1" * 64, "owner ruling")
            pending = TASK_FILE.replace("status: in-progress", "status: pending").replace(
                "T001", "T002").replace("worktree: active", f"worktree: {repo}")
            self.write(repo, ".project/tasks/T002.md", pending)
            with self.assertRaisesRegex(isolation.IsolationError, "T002 is pending"):
                hotfix("T002", "1" * 64, "owner ruling")
            self.write(repo, ".project/tasks/T001.md", TASK_FILE.replace(
                "worktree: active", f"worktree: {repo}"))
            with self.assertRaisesRegex(isolation.IsolationError, "records no full base"):
                hotfix("T001", "1" * 64, "owner ruling")
            self.write(repo, ".project/tasks/T001.md", TASK_FILE.replace(
                "base: null", f"base: {base}"))
            with self.assertRaisesRegex(
                isolation.IsolationError, "working in the primary"):
                hotfix("T001", "1" * 64, "owner ruling")

    def test_serial_land_admits_runtime_pin_only_with_a_matching_receipt(self) -> None:
        # A runtime-hotfix receipt for exactly this task and base admits the
        # runtime pin path into the landing; anything else keeps the refusal.
        import runtime_store
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary) / "home"
            home.mkdir()
            from unittest import mock as _mock
            environment = _mock.patch.dict(
                os.environ, {"HOME": str(home), "USERPROFILE": str(home)})
            environment.start()
            self.addCleanup(environment.stop)
            source = Path(temporary) / "pkg"
            (source / "scripts").mkdir(parents=True)
            (source / "package.json").write_text(
                '{"version": "9.9.9"}\n', encoding="utf-8")
            for name in (*runtime_store.RUNTIME_FILES, *runtime_store.GUARDS,
                         "status_runtime.py"):
                shutil.copyfile(
                    PROJECT_ROOT / "scripts" / name, source / "scripts" / name)
            published = runtime_store.publish(source)
            OLD_RUNTIME, NEW_RUNTIME = "0" * 64, published["digest"]
            receipt = (
                "- 2026-10-26 — runtime-hotfix: task T001 base {base} "
                "runtime {old} -> {new} authorized by owner ruling 2026-26"
            ).replace("2026-26", "2026-10-26")
            repo = Path(temporary) / "repo"
            repo.mkdir()
            base = self.init_bound_repo(repo)
            isolation.isolate_task(repo, base, "T001", 1)
            self.write(repo, "src/app.py", "print('done')\n")
            hot_receipt = receipt.format(
                base=base, old=OLD_RUNTIME, new=NEW_RUNTIME)
            # The receipt rides uncommitted in the task Log, landing with the
            # task — but only because the guard-owned ref holds the same line.
            self.write(
                repo, ".project/tasks/T001.md",
                TASK_FILE + f"log\n\n{hot_receipt}\n")
            blob = subprocess.run(
                ("git", "-C", str(repo), "hash-object", "-w", "--stdin"),
                input=hot_receipt[2:], encoding="utf-8", capture_output=True, check=True,
            ).stdout.strip()
            git(repo, "update-ref",
                f"refs/gsd-path/runtime-hotfix/T001-{base}", blob)
            # The landed pin must name the receipt's published runtime.
            self.write(repo, ".gsd-path/runtime.json", json.dumps({
                "schema": published["schema"], "version": published["version"],
                "digest": NEW_RUNTIME}) + "\n")
            result = isolation.land(
                repo, repo, base, "T001", "add greeting",
                ".project/tasks/T001.md", ["src/app.py"],
            )
            self.assertEqual(result["mode"], "serial")
            changed = git(repo, "show", "--name-only", "--format=", result["commit"]).split()
            self.assertIn(".gsd-path/runtime.json", changed)

        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            base = self.init_bound_repo(repo)
            isolation.isolate_task(repo, base, "T001", 1)
            self.write(repo, "src/app.py", "print('done')\n")
            for bad in (
                receipt.format(base="9" * 40, old=OLD_RUNTIME, new=NEW_RUNTIME),  # wrong base
                receipt.format(base=base, old=OLD_RUNTIME, new=NEW_RUNTIME).replace(
                    "task T001", "task T002"),  # wrong task
                "- 2026-10-26 — runtime-hotfix mentioned for T001",  # bare mention
                hot_receipt.replace("authorized by", "signed by"),  # no matching ref line
            ):
                with self.subTest(bad=bad[:40]):
                    self.write(repo, ".project/tasks/T001.md",
                               TASK_FILE + f"log\n\n{bad}\n")
                    self.write(repo, ".gsd-path/runtime.json", json.dumps({
                        "schema": published["schema"],
                        "version": published["version"],
                        "digest": NEW_RUNTIME}) + "\n")
                    with self.assertRaisesRegex(
                        isolation.IsolationError, "unexpected paths.*runtime.json"
                    ):
                        isolation.land(
                            repo, repo, base, "T001", "add greeting",
                            ".project/tasks/T001.md", ["src/app.py"],
                        )
            # A matching receipt+ref pair whose landed pin carries a different
            # digest admits nothing.
            self.write(repo, ".project/tasks/T001.md",
                       TASK_FILE + f"log\n\n{hot_receipt}\n")
            self.write(repo, ".gsd-path/runtime.json",
                       '{"schema": "gsd-path/runtime/v1", "digest": "' + "2" * 64 + '"}\n')
            with self.assertRaisesRegex(
                isolation.IsolationError, "unexpected paths.*runtime.json"
            ):
                isolation.land(
                    repo, repo, base, "T001", "add greeting",
                    ".project/tasks/T001.md", ["src/app.py"],
                )

    def test_task_commit_deleting_the_runtime_pin_reports_an_undeclared_path(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            self.init_bound_repo(repo)
            self.write(repo, ".gsd-path/runtime.json", '{"digest": "' + "0" * 64 + '"}\n')
            git(repo, "add", ".gsd-path/runtime.json")
            git(repo, "commit", "-q", "-m", "pin runtime")
            base = git(repo, "rev-parse", "HEAD")
            self.write(repo, ".project/tasks/T001.md",
                       TASK_FILE.replace("base: null", f"base: {base}"))
            git(repo, "add", ".project/tasks/T001.md")
            git(repo, "rm", "-q", ".gsd-path/runtime.json")
            git(repo, "commit", "-q", "-m", "add greeting")
            sha = git(repo, "rev-parse", "HEAD")

            proved, reason = isolation._prove_task_commit(
                repo, sha, f"Base: {base}\n", ".project/tasks/T001.md", base, None)

            self.assertIsNone(proved)
            self.assertIn("undeclared paths: .gsd-path/runtime.json", reason)

    def test_serial_land_stages_a_file_and_directory_swap(self) -> None:
        # One `git add` for each path fails here: the first call drops the
        # other path from the index, and then its pathspec matches no file.
        for before, after in (("src/set/node/child", "src/set/node"), ("src/set/node", "src/set/node/child")):
            with self.subTest(before=before), tempfile.TemporaryDirectory() as temporary:
                repo = Path(temporary) / "repo"
                repo.mkdir()
                self.init_bound_repo(repo)
                self.write(repo, before, "base\n")
                self.write(repo, ".project/tasks/T001.md", TASK_FILE.replace("src/app.py", "src/set"))
                git(repo, "add", "-A")
                git(repo, "commit", "-q", "-m", "declare the set")
                base = git(repo, "rev-parse", "HEAD")
                isolation.isolate_task(repo, base, "T001", 1)
                self.swap_file_and_directory(repo, before, after)

                result = isolation.land(
                    repo, repo, base, "T001", "add greeting", ".project/tasks/T001.md", ["src/set"],
                )

                self.assertEqual(
                    git(repo, "diff-tree", "--no-commit-id", "--name-status", "-r", "--no-renames",
                        result["commit"]).splitlines(),
                    sorted(["M\t.project/tasks/T001.md", f"A\t{after}", f"D\t{before}"],
                           key=lambda line: line.split("\t")[1]),
                )
                self.assertEqual(git(repo, "status", "--porcelain"), "")

    @unittest.skipIf(os.name == "nt", "a Windows file name cannot hold a colon")
    def test_land_staging_takes_each_path_as_a_literal_name(self) -> None:
        # `:!b` is the exclude magic of a pathspec: in one `git add` it removes `b`.
        # The result must not depend on a global pathspec setting of the user.
        for setting in ("GIT_NOGLOB_PATHSPECS", "GIT_GLOB_PATHSPECS", "GIT_LITERAL_PATHSPECS"):
            with self.subTest(setting=setting), tempfile.TemporaryDirectory() as temporary:
                repo = Path(temporary) / "repo"
                repo.mkdir()
                self.init_bound_repo(repo)
                for name in (":!b", "b"):
                    self.write(repo, name, "base\n")
                git(repo, "add", "-A")
                git(repo, "commit", "-q", "-m", "names")
                base = git(repo, "rev-parse", "HEAD")
                for name in (":!b", "b"):
                    self.write(repo, name, "changed\n")

                with mock.patch.dict(os.environ, {setting: "1"}):
                    commit, _, _ = isolation.commit_allowed_changes(
                        repo, base, "T001: change the names", {":!b", "b"}, "Task: none")

                self.assertEqual(
                    git(repo, "show", "--name-only", "--format=", commit).splitlines(), [":!b", "b"])

    def test_checkpoint_stages_a_file_and_directory_swap(self) -> None:
        for before, after in ((".project/research/node/child", ".project/research/node"),
                              (".project/research/node", ".project/research/node/child")):
            with self.subTest(before=before), tempfile.TemporaryDirectory() as temporary:
                repo = Path(temporary) / "repo"
                repo.mkdir()
                self.init_bound_repo(repo)
                self.write(repo, before, "base\n")
                git(repo, "add", "-A")
                git(repo, "commit", "-q", "-m", "research")
                base = git(repo, "rev-parse", "HEAD")
                self.swap_file_and_directory(repo, before, after)

                result = isolation.checkpoint(
                    repo, base, "plan: build plan approved", "Why: approved plan checkpoint\nMilestone: M001",
                    [".project"],
                )

                self.assertEqual(result["paths"], sorted([before, after]))
                self.assertEqual(
                    git(repo, "diff-tree", "--no-commit-id", "--name-status", "-r", "--no-renames",
                        result["commit"]).splitlines(),
                    sorted([f"A\t{after}", f"D\t{before}"], key=lambda line: line.split("\t")[1]),
                )
                self.assertEqual(git(repo, "status", "--porcelain"), "")

    def serial_land_with_gitignore(self, repo: Path, gitignore: str) -> dict:
        task = TASK_FILE.replace("  - src/app.py\n", "  - src/app.py\n  - .gitignore\n")
        self.write(repo, ".project/tasks/T001.md", task)
        git(repo, "commit", "-q", "-am", "declare gitignore")
        base = git(repo, "rev-parse", "HEAD")
        isolation.isolate_task(repo, base, "T001", 1)
        self.write(repo, "src/app.py", "print('done')\n")
        self.write(repo, ".gitignore", gitignore)
        if ".DS_Store" in gitignore:
            self.write(repo, ".project/.DS_Store", "junk")
        return isolation.land(
            repo, repo, base, "T001", "add greeting", ".project/tasks/T001.md",
            ["src/app.py", ".gitignore"],
        )

    def test_land_rejects_a_rule_that_ignores_project_state(self) -> None:
        for rule, expected in (
            ("build/", r"\.gitignore:1:build/ excludes \.project/build/verify-ledger\.jsonl"),
            ("ROADMAP.md", r"\.gitignore:1:ROADMAP\.md excludes \.project/ROADMAP\.md"),
            ("PLAN.md", r"\.gitignore:1:PLAN\.md excludes \.project/plan/PLAN\.md"),
            ("*.jsonl\n!.project/build/*.jsonl", r"\.gitignore:1:\*\.jsonl excludes \.project/archive/001-probe/build/verify-ledger\.jsonl"),
        ):
            with self.subTest(rule=rule), tempfile.TemporaryDirectory() as temporary:
                repo = Path(temporary) / "repo"
                repo.mkdir()
                self.init_bound_repo(repo)
                with self.assertRaisesRegex(isolation.IsolationError, expected):
                    self.serial_land_with_gitignore(repo, f"{rule}\n")
                self.assertEqual(git(repo, "log", "-1", "--format=%s"), "declare gitignore")

    def test_land_accepts_anchored_negated_and_junk_rules(self) -> None:
        for gitignore in ("/build/\n", "*.jsonl\n!.project/**/*.jsonl\n", ".DS_Store\n"):
            with self.subTest(gitignore=gitignore), tempfile.TemporaryDirectory() as temporary:
                repo = Path(temporary) / "repo"
                repo.mkdir()
                self.init_bound_repo(repo)
                result = self.serial_land_with_gitignore(repo, gitignore)
                self.assertEqual(git(repo, "rev-parse", "HEAD"), result["commit"])

    def test_land_accepts_a_task_that_anchors_a_committed_rule(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            self.init_bound_repo(repo)
            self.write(repo, ".gitignore", "build/\n")
            git(repo, "add", ".gitignore")
            git(repo, "commit", "-q", "-m", "product rule")
            result = self.serial_land_with_gitignore(repo, "/build/\n")
            self.assertEqual(git(repo, "rev-parse", "HEAD"), result["commit"])

    def legacy_ignored_ledger_repo(self, root: Path, ledger: str = "") -> Path:
        # A milestone from before verify-record refused ignored ledgers: `build/` hid the ledger.
        repo = root / "repo"
        repo.mkdir()
        self.init_bound_repo(repo)
        self.write(repo, ".gitignore", "build/\n")
        git(repo, "add", ".gitignore")
        git(repo, "commit", "-q", "-m", "product rule")
        self.write(repo, isolation.VERIFY_LEDGER_PATH, ledger)
        self.assertEqual(git(repo, "status", "--porcelain"), "")
        return repo

    def test_build_checkpoint_commits_a_legacy_ignored_ledger_so_an_anchor_task_lands(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = self.legacy_ignored_ledger_repo(Path(temporary))
            base = git(repo, "rev-parse", "HEAD")
            result = isolation.checkpoint(
                repo, base, "build: record dispatch bookkeeping", "Why: commit the ledger", [".project"],
            )
            self.assertEqual(result["paths"], [isolation.VERIFY_LEDGER_PATH])
            self.assertEqual(git(repo, "ls-files", isolation.VERIFY_LEDGER_PATH), isolation.VERIFY_LEDGER_PATH)

            landed = self.serial_land_with_gitignore(repo, "/build/\n")
            self.assertEqual(
                git(repo, "show", "--name-only", "--format=", landed["commit"]).split(),
                [".gitignore", ".project/tasks/T001.md", "src/app.py"],
            )
            self.assertEqual(git(repo, "status", "--porcelain"), "")

    def test_build_checkpoint_retries_with_a_staged_legacy_ignored_ledger(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = self.legacy_ignored_ledger_repo(Path(temporary))
            base = git(repo, "rev-parse", "HEAD")
            git(repo, "add", "-f", isolation.VERIFY_LEDGER_PATH)
            self.assertEqual(git(repo, "diff", "--cached", "--name-only"), isolation.VERIFY_LEDGER_PATH)

            result = isolation.checkpoint(
                repo, base, "build: record dispatch bookkeeping", "Why: commit the ledger", [".project"],
            )

            self.assertEqual(result["paths"], [isolation.VERIFY_LEDGER_PATH])
            self.assertEqual(git(repo, "show", "--format=", "--name-only", "HEAD"), isolation.VERIFY_LEDGER_PATH)
            self.assertEqual(git(repo, "status", "--porcelain"), "")

    def test_non_build_checkpoint_leaves_a_legacy_ignored_ledger_alone(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = self.legacy_ignored_ledger_repo(Path(temporary))
            base = git(repo, "rev-parse", "HEAD")
            self.write(repo, ".project/STATE.md", "plan done\n")
            result = isolation.checkpoint(
                repo, base, "plan: build plan approved", "Why: approved plan checkpoint\nMilestone: M001",
                [".project"],
            )
            self.assertEqual(result["paths"], [".project/STATE.md"])
            self.assertEqual(git(repo, "ls-files", isolation.VERIFY_LEDGER_PATH), "")

    def test_build_checkpoint_refuses_a_malformed_legacy_ledger(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = self.legacy_ignored_ledger_repo(Path(temporary), "not json\n")
            base = git(repo, "rev-parse", "HEAD")
            with self.assertRaisesRegex(isolation.IsolationError, "line 1 is not JSON"):
                isolation.checkpoint(
                    repo, base, "build: record dispatch bookkeeping", "Why: commit the ledger", [".project"],
                )
            self.assertEqual(git(repo, "rev-parse", "HEAD"), base)

    def test_driver_checkpoints_a_legacy_ignored_ledger_before_dispatch(self) -> None:
        from scripts import dispatch_driver

        with tempfile.TemporaryDirectory() as temporary:
            repo = self.legacy_ignored_ledger_repo(Path(temporary))
            receipt = {"steps": []}
            commit = dispatch_driver.checkpoint_project(
                repo, receipt, "build: record dispatch bookkeeping", "Why: commit the ledger",
            )
            self.assertEqual(commit, git(repo, "rev-parse", "HEAD"))
            self.assertEqual(git(repo, "ls-files", isolation.VERIFY_LEDGER_PATH), isolation.VERIFY_LEDGER_PATH)

    def test_serial_land_rejects_hook_staged_path(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            base = self.init_bound_repo(repo)
            isolation.isolate_task(repo, base, "T001", 1)
            self.write(repo, "src/app.py", "print('done')\n")
            self.write(repo, ".project/tasks/T001.md", TASK_FILE + "log\n")
            hook = repo / ".git/hooks/pre-commit"
            hook.write_bytes(
                "#!/bin/sh\nprintf 'hooked\\n' > SECRET.md\ngit add SECRET.md\n".encode("utf-8"),
            )
            hook.chmod(0o755)

            with self.assertRaisesRegex(
                isolation.IsolationError, "undeclared paths: SECRET.md"
            ):
                isolation.land(
                    repo,
                    repo,
                    base,
                    "T001",
                    "add greeting",
                    ".project/tasks/T001.md",
                    ["src/app.py"],
                )

            self.assertEqual(git(repo, "rev-parse", "HEAD"), base)
            self.assertEqual(
                (repo / "src/app.py").read_text(encoding="utf-8"),
                "print('done')\n",
            )

    def test_serial_land_rejects_hook_mutated_declared_file(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            base = self.init_bound_repo(repo)
            isolation.isolate_task(repo, base, "T001", 1)
            self.write(repo, "src/app.py", "print('verified')\n")
            self.write(repo, ".project/tasks/T001.md", TASK_FILE + "log\n")
            hook = repo / ".git/hooks/pre-commit"
            hook.write_bytes(
                "#!/bin/sh\nprintf \"print('hooked')\\n\" > src/app.py\n"
                "git add src/app.py\n".encode("utf-8"),
            )
            hook.chmod(0o755)

            with self.assertRaisesRegex(
                isolation.IsolationError,
                "landing commit tree differs from the verified changes",
            ):
                isolation.land(
                    repo,
                    repo,
                    base,
                    "T001",
                    "add greeting",
                    ".project/tasks/T001.md",
                    ["src/app.py"],
                )

            self.assertEqual(git(repo, "rev-parse", "HEAD"), base)
            self.assertEqual(
                (repo / "src/app.py").read_text(encoding="utf-8"),
                "print('verified')\n",
            )

    def test_serial_land_accepts_plain_apostrophe_title_with_comment(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            self.init_bound_repo(repo)
            task_path = repo / ".project/tasks/T001.md"
            task_path.write_bytes(
                task_path.read_text(encoding="utf-8").replace(
                    "title: add greeting", "title: Don't regress # planning note"
                ).encode("utf-8"),
            )
            git(repo, "add", ".project/tasks/T001.md")
            git(repo, "commit", "--amend", "--no-edit", "-q")
            base = git(repo, "rev-parse", "HEAD")
            self.write(repo, "src/app.py", "print('done')\n")
            with task_path.open("a") as log:
                log.write("log\n")

            result = isolation.land(
                repo,
                repo,
                base,
                "T001",
                "Don't regress",
                ".project/tasks/T001.md",
                ["src/app.py"],
            )

            self.assertEqual(result["subject"], "T001: Don't regress")
            report = isolation.recover(repo, Path(".project/tasks"))["tasks"][0]
            self.assertEqual(report["verdict"], "recovered")

    def test_serial_land_rejects_head_past_the_recorded_base(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            base = self.init_bound_repo(repo)
            isolation.isolate_task(repo, base, "T001", 1)
            self.write(repo, "src/app.py", "print('committed')\n")
            git(repo, "add", "src/app.py")
            git(repo, "commit", "-q", "-m", "partial task work")
            committed = git(repo, "rev-parse", "HEAD")
            self.write(repo, ".project/tasks/T001.md", TASK_FILE + "log\n")

            with self.assertRaisesRegex(isolation.IsolationError, "HEAD to equal"):
                isolation.land(
                    repo,
                    repo,
                    base,
                    "T001",
                    "add greeting",
                    ".project/tasks/T001.md",
                    ["src/app.py"],
                )

            self.assertEqual(git(repo, "rev-parse", "HEAD"), committed)

    def test_serial_land_rejects_live_task_recorded_at_another_base(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            recorded_base = self.init_bound_repo(repo)
            self.write(repo, ".project/STATE.md", "advanced\n")
            git(repo, "add", ".project/STATE.md")
            git(repo, "commit", "-q", "-m", "build: advance base")
            current_base = git(repo, "rev-parse", "HEAD")
            task_path = repo / ".project/tasks/T001.md"
            task_path.write_bytes(
                (task_path.read_text(encoding="utf-8").replace(
                    "base: null", f"base: {recorded_base}"
                )
                + "log\n").encode("utf-8"),
            )
            self.write(repo, "src/app.py", "print('done')\n")
            task_before = task_path.read_bytes()

            with self.assertRaisesRegex(
                isolation.IsolationError,
                "task frontmatter base must be null or match landing base",
            ):
                isolation.land(
                    repo,
                    repo,
                    current_base,
                    "T001",
                    "add greeting",
                    ".project/tasks/T001.md",
                    ["src/app.py"],
                )

            self.assertEqual(git(repo, "rev-parse", "HEAD"), current_base)
            self.assertEqual(task_path.read_bytes(), task_before)
            self.assertIn(
                "status: in-progress",
                (repo / ".project/tasks/T001.md").read_text(encoding="utf-8"),
            )

    def test_serial_land_accepts_quoted_recorded_base(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            base = self.init_bound_repo(repo)
            isolation.isolate_task(repo, base, "T001", 1)
            task_path = repo / ".project/tasks/T001.md"
            task_path.write_bytes(
                (task_path.read_text(encoding="utf-8").replace(
                    "base: null", f"base: '{base}'"
                )
                + "log\n").encode("utf-8"),
            )
            self.write(repo, "src/app.py", "print('done')\n")
            result = isolation.land(
                repo,
                repo,
                base,
                "T001",
                "add greeting",
                ".project/tasks/T001.md",
                ["src/app.py"],
            )
            fields, error = isolation.task_frontmatter(
                task_path.read_text(encoding="utf-8")
            )

            self.assertIsNone(error)
            self.assertIsNotNone(fields)
            self.assertEqual(result["mode"], "serial")
            self.assertEqual(fields["base"], base)
            self.assertEqual(fields["status"], "done")

    def test_parallel_land_cherry_picks_onto_bound_branch(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            base = self.init_bound_repo(repo)
            isolated = isolation.isolate_task(repo, base, "T001", 2)
            source = Path(isolated["worktree"])
            self.write(repo, ".project/STATE.md", "dispatch\n")
            git(repo, "add", ".project/STATE.md")
            git(repo, "commit", "-q", "-m", "dispatch bookkeeping")
            self.write(source, "src/app.py", "print('done')\n")
            self.write(source, ".project/tasks/T001.md", TASK_FILE + "log\n")
            result = isolation.land(
                repo,
                source,
                base,
                "T001",
                "add greeting",
                ".project/tasks/T001.md",
                ["src/app.py"],
            )
            self.assertEqual(result["mode"], "parallel")
            self.assertEqual(git(repo, "log", "-1", "--format=%s"), "T001: add greeting")
            self.assertEqual(git(repo, "branch", "--show-current"), "gsd-path/M001")
            self.assertNotEqual(result["commit"], result["source_commit"])
            self.assertEqual(
                git(source, "branch", "--show-current"), "gsd-path-task/T001"
            )

    def test_parallel_land_accepts_one_clean_commit_from_base(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            base = self.init_bound_repo(repo)
            isolated = isolation.isolate_task(repo, base, "T001", 2)
            source = Path(isolated["worktree"])
            self.write(source, "src/app.py", "print('done')\n")
            landed_task = isolation._landed_task_text(TASK_FILE + "log\n", base)
            self.write(source, ".project/tasks/T001.md", landed_task)
            changed = {".project/tasks/T001.md", "src/app.py"}
            body = pipeline_git.task_commit_body(
                ".project/tasks/T001.md", changed, base
            )
            git(source, "add", *sorted(changed))
            git(source, "commit", "-q", "-m", "T001: add greeting", "-m", body)

            result = isolation.land(
                repo,
                source,
                base,
                "T001",
                "add greeting",
                ".project/tasks/T001.md",
                ["src/app.py"],
            )

            self.assertEqual(result["mode"], "parallel")
            self.assertEqual((repo / "src/app.py").read_text(encoding="utf-8"), "print('done')\n")

    def test_parallel_land_allows_only_bookkeeping_dirt_in_the_primary(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            base = self.init_bound_repo(repo)
            isolated = isolation.isolate_task(repo, base, "T001", 2)
            source = Path(isolated["worktree"])
            self.write(source, "src/app.py", "print('done')\n")
            self.write(source, ".project/tasks/T001.md", TASK_FILE + "log\n")
            self.write(repo, ".project/discuss/DIALOGUE.md", "## D001\nappended\n")
            self.write(repo, ".project/discuss/ANSWERS.md", "## A001\nappended\n")
            self.write(repo, isolation.VERIFY_LEDGER_PATH, "{}\n")
            self.write(repo, "notes.txt", "unrelated\n")

            with self.assertRaisesRegex(
                isolation.IsolationError,
                r"primary worktree is dirty; refusing to cherry-pick: notes\.txt;",
            ):
                isolation.land(
                    repo,
                    source,
                    base,
                    "T001",
                    "add greeting",
                    ".project/tasks/T001.md",
                    ["src/app.py"],
                )
            (repo / "notes.txt").unlink()

            result = isolation.land(
                repo,
                source,
                base,
                "T001",
                "add greeting",
                ".project/tasks/T001.md",
                ["src/app.py"],
            )

            self.assertEqual(result["mode"], "parallel")
            self.assertEqual((repo / "src/app.py").read_text(encoding="utf-8"), "print('done')\n")
            self.assertEqual(
                (repo / ".project/discuss/DIALOGUE.md").read_text(encoding="utf-8"), "## D001\nappended\n"
            )
            self.assertEqual(
                sorted(isolation.uncommitted_paths(repo)),
                [
                    ".project/build/verify-ledger.jsonl",
                    ".project/discuss/ANSWERS.md",
                    ".project/discuss/DIALOGUE.md",
                ],
            )

    @requires_symlink
    def test_parallel_land_rejects_a_symlink_task_in_a_clean_commit(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            base = self.init_bound_repo(repo)
            isolated = isolation.isolate_task(repo, base, "T001", 2)
            source = Path(isolated["worktree"])
            task_file = ".project/tasks/T001.md"
            landed_task = isolation._landed_task_text(TASK_FILE + "log\n", base)
            task_path = source / task_file
            task_path.unlink()
            task_path.symlink_to(landed_task)
            self.write(source, "src/app.py", "print('done')\n")
            changed = {task_file, "src/app.py"}
            body = pipeline_git.task_commit_body(task_file, changed, base)
            git(source, "add", *sorted(changed))
            git(source, "commit", "-q", "-m", "T001: add greeting", "-m", body)

            with self.assertRaisesRegex(isolation.IsolationError, "regular file"):
                isolation.land(
                    repo,
                    source,
                    base,
                    "T001",
                    "add greeting",
                    task_file,
                    ["src/app.py"],
                )

            self.assertFalse((repo / task_file).is_symlink())
            self.assertEqual((repo / "src/app.py").read_text(encoding="utf-8"), "print('base')\n")

    def test_parallel_land_rejects_dirty_source_past_base(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            base = self.init_bound_repo(repo)
            isolated = isolation.isolate_task(repo, base, "T001", 2)
            source = Path(isolated["worktree"])
            self.write(source, "src/app.py", "print('first')\n")
            git(source, "add", "src/app.py")
            git(source, "commit", "-q", "-m", "partial task work")
            source_head = git(source, "rev-parse", "HEAD")
            self.write(source, "src/app.py", "print('second')\n")
            self.write(source, ".project/tasks/T001.md", TASK_FILE + "log\n")

            with self.assertRaisesRegex(isolation.IsolationError, "HEAD must equal"):
                isolation.land(
                    repo,
                    source,
                    base,
                    "T001",
                    "add greeting",
                    ".project/tasks/T001.md",
                    ["src/app.py"],
                )

            self.assertEqual(git(repo, "rev-parse", "HEAD"), base)
            self.assertEqual(git(source, "rev-parse", "HEAD"), source_head)
            self.assertIn(
                "status: in-progress",
                (source / ".project/tasks/T001.md").read_text(encoding="utf-8"),
            )

    def test_parallel_land_rejects_two_clean_source_commits(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            base = self.init_bound_repo(repo)
            isolated = isolation.isolate_task(repo, base, "T001", 2)
            source = Path(isolated["worktree"])
            self.write(source, "src/app.py", "print('first')\n")
            git(source, "add", "src/app.py")
            git(source, "commit", "-q", "-m", "partial task work")
            task_file = ".project/tasks/T001.md"
            self.write(
                source,
                task_file,
                isolation._landed_task_text(TASK_FILE + "log\n", base),
            )
            body = pipeline_git.task_commit_body(
                task_file, {task_file, "src/app.py"}, base
            )
            git(source, "add", task_file)
            git(source, "commit", "-q", "-m", "T001: add greeting", "-m", body)

            with self.assertRaisesRegex(isolation.IsolationError, "parent must equal"):
                isolation.land(
                    repo,
                    source,
                    base,
                    "T001",
                    "add greeting",
                    task_file,
                    ["src/app.py"],
                )

            self.assertEqual(git(repo, "rev-parse", "HEAD"), base)
            self.assertEqual((repo / "src/app.py").read_text(encoding="utf-8"), "print('base')\n")

    def test_clean_source_commit_cannot_authorize_an_extra_path(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            base = self.init_bound_repo(repo)
            isolated = isolation.isolate_task(repo, base, "T001", 2)
            source = Path(isolated["worktree"])
            task_file = ".project/tasks/T001.md"
            expanded = TASK_FILE.replace(
                "  - src/app.py\n", "  - src/app.py\n  - SECRET.md\n"
            )
            self.write(
                source,
                task_file,
                isolation._landed_task_text(expanded + "log\n", base),
            )
            self.write(source, "SECRET.md", "secret\n")
            changed = {task_file, "SECRET.md"}
            body = pipeline_git.task_commit_body(task_file, changed, base)
            git(source, "add", *sorted(changed))
            git(source, "commit", "-q", "-m", "T001: add greeting", "-m", body)

            with self.assertRaises(isolation.IsolationError):
                isolation.land(
                    repo,
                    source,
                    base,
                    "T001",
                    "add greeting",
                    task_file,
                    ["src/app.py"],
                )

            self.assertEqual(git(repo, "rev-parse", "HEAD"), base)
            self.assertFalse((repo / "SECRET.md").exists())

    def test_clean_source_commit_obeys_cli_allow_list(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            base = self.init_bound_repo(repo)
            isolated = isolation.isolate_task(repo, base, "T001", 2)
            source = Path(isolated["worktree"])
            task_file = ".project/tasks/T001.md"
            self.write(source, "src/app.py", "print('done')\n")
            self.write(
                source,
                task_file,
                isolation._landed_task_text(TASK_FILE + "log\n", base),
            )
            changed = {task_file, "src/app.py"}
            body = pipeline_git.task_commit_body(task_file, changed, base)
            git(source, "add", *sorted(changed))
            git(source, "commit", "-q", "-m", "T001: add greeting", "-m", body)

            with self.assertRaisesRegex(isolation.IsolationError, "allow-list"):
                isolation.land(
                    repo,
                    source,
                    base,
                    "T001",
                    "add greeting",
                    task_file,
                    [],
                )

            self.assertEqual(git(repo, "rev-parse", "HEAD"), base)

    def test_quoted_hash_title_lands_and_recovers(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            self.init_bound_repo(repo)
            task_path = repo / ".project/tasks/T001.md"
            task_path.write_bytes(
                task_path.read_text(encoding="utf-8").replace(
                    "title: add greeting\n", 'title: "Fix #123"\n'
                ).encode("utf-8")
            )
            git(repo, "add", ".project/tasks/T001.md")
            git(repo, "commit", "-q", "-m", "plan: quote task title")
            base = git(repo, "rev-parse", "HEAD")
            self.write(repo, "src/app.py", "print('done')\n")
            with task_path.open("a") as log:
                log.write("log\n")

            landed = isolation.land(
                repo,
                repo,
                base,
                "T001",
                "Fix #123",
                ".project/tasks/T001.md",
                ["src/app.py"],
            )
            report = isolation.recover(repo, Path(".project/tasks"))["tasks"][0]

            self.assertEqual(report["verdict"], "recovered")
            self.assertEqual(report["commit"], landed["commit"])

    def test_quoted_hash_inline_file_lands_and_recovers(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            self.init_bound_repo(repo)
            task_path = repo / ".project/tasks/T001.md"
            task_path.write_bytes(
                task_path.read_text(encoding="utf-8").replace(
                    "files:\n  - src/app.py",
                    "files: ['src/plan #1.py'] # planning note",
                ).encode("utf-8"),
            )
            self.write(repo, "src/plan #1.py", "base\n")
            git(repo, "add", ".project/tasks/T001.md", "src/plan #1.py")
            git(repo, "commit", "--amend", "--no-edit", "-q")
            base = git(repo, "rev-parse", "HEAD")
            self.write(repo, "src/plan #1.py", "done\n")
            with task_path.open("a") as log:
                log.write("log\n")

            landed = isolation.land(
                repo,
                repo,
                base,
                "T001",
                "add greeting",
                ".project/tasks/T001.md",
                ["src/plan #1.py"],
            )
            report = isolation.recover(repo, Path(".project/tasks"))["tasks"][0]

            self.assertEqual(report["verdict"], "recovered")
            self.assertEqual(report["commit"], landed["commit"])

    @requires_symlink
    def test_land_rejects_a_symlink_task_without_writing_its_target(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            repo = root / "repo"
            repo.mkdir()
            base = self.init_bound_repo(repo)
            task_path = repo / ".project/tasks/T001.md"
            target = root / "outside-task.md"
            target.write_bytes((TASK_FILE + "log\n").encode("utf-8"))
            target_before = target.read_bytes()
            task_path.unlink()
            task_path.symlink_to(target)
            self.write(repo, "src/app.py", "print('done')\n")

            with self.assertRaisesRegex(isolation.IsolationError, "regular file"):
                isolation.land(
                    repo,
                    repo,
                    base,
                    "T001",
                    "add greeting",
                    ".project/tasks/T001.md",
                    ["src/app.py"],
                )

            self.assertEqual(target.read_bytes(), target_before)
            self.assertEqual(git(repo, "rev-parse", "HEAD"), base)

    def test_land_replaces_the_task_file_instead_of_writing_through_it(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            repo = root / "repo"
            repo.mkdir()
            base = self.init_bound_repo(repo)
            self.write(repo, "src/app.py", "print('done')\n")
            task_path = repo / ".project/tasks/T001.md"
            self.write(repo, ".project/tasks/T001.md", TASK_FILE + "log\n")
            task_path.chmod(0o640)
            original_mode = stat.S_IMODE(task_path.stat().st_mode)
            linked_copy = root / "linked-task.md"
            os.link(task_path, linked_copy)

            isolation.land(
                repo,
                repo,
                base,
                "T001",
                "add greeting",
                ".project/tasks/T001.md",
                ["src/app.py"],
            )

            self.assertIn("status: done", task_path.read_text(encoding="utf-8"))
            self.assertEqual(stat.S_IMODE(task_path.stat().st_mode), original_mode)
            self.assertIn(
                "status: in-progress", linked_copy.read_text(encoding="utf-8")
            )

    def test_parallel_land_rejects_a_bodyless_source_commit(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            base = self.init_bound_repo(repo)
            isolated = isolation.isolate_task(repo, base, "T001", 2)
            source = Path(isolated["worktree"])
            self.write(source, "src/app.py", "print('done')\n")
            self.write(source, ".project/tasks/T001.md", TASK_FILE + "log\n")
            git(source, "add", "src/app.py", ".project/tasks/T001.md")
            git(source, "commit", "-q", "-m", "T001: add greeting")

            with self.assertRaisesRegex(isolation.IsolationError, "commit body"):
                isolation.land(
                    repo,
                    source,
                    base,
                    "T001",
                    "add greeting",
                    ".project/tasks/T001.md",
                    ["src/app.py"],
                )

    def test_parallel_land_rejects_multiple_precommitted_source_commits(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            base = self.init_bound_repo(repo)
            isolated = isolation.isolate_task(repo, base, "T001", 2)
            source = Path(isolated["worktree"])
            self.write(source, "src/app.py", "print('first')\n")
            git(source, "add", "src/app.py")
            git(source, "commit", "-q", "-m", "partial work")
            self.write(
                source,
                ".project/tasks/T001.md",
                isolation._landed_task_text(TASK_FILE + "log\n", base),
            )
            paths = [".project/tasks/T001.md", "src/app.py"]
            git(source, "add", ".project/tasks/T001.md")
            git(
                source,
                "commit",
                "-q",
                "-m",
                "T001: add greeting",
                "-m",
                isolation.task_commit_body(paths[0], paths, base),
            )

            with self.assertRaisesRegex(isolation.IsolationError, "parent must equal"):
                isolation.land(
                    repo,
                    source,
                    base,
                    "T001",
                    "add greeting",
                    paths[0],
                    ["src/app.py"],
                )

            self.assertEqual(git(repo, "rev-parse", "HEAD"), base)

    def test_parallel_land_rejects_pending_work_after_a_source_commit(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            base = self.init_bound_repo(repo)
            isolated = isolation.isolate_task(repo, base, "T001", 2)
            source = Path(isolated["worktree"])
            self.write(source, "src/app.py", "print('committed')\n")
            git(source, "add", "src/app.py")
            git(source, "commit", "-q", "-m", "partial work")
            self.write(source, ".project/tasks/T001.md", TASK_FILE + "log\n")

            with self.assertRaisesRegex(isolation.IsolationError, "dirty parallel source"):
                isolation.land(
                    repo,
                    source,
                    base,
                    "T001",
                    "add greeting",
                    ".project/tasks/T001.md",
                    ["src/app.py"],
                )

            self.assertEqual(git(repo, "rev-parse", "HEAD"), base)

    def test_land_rejects_unexpected_paths(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            base = self.init_bound_repo(repo)
            isolation.isolate_task(repo, base, "T001", 1)
            self.write(repo, "src/app.py", "print('done')\n")
            self.write(repo, "SECRET.md", "nope\n")
            task_path = repo / ".project/tasks/T001.md"
            task_before = task_path.read_bytes()
            status_before = git(repo, "status", "--porcelain", "--untracked-files=all")
            with self.assertRaises(isolation.IsolationError) as raised:
                isolation.land(
                    repo,
                    repo,
                    base,
                    "T001",
                    "add greeting",
                    ".project/tasks/T001.md",
                    ["src/app.py"],
                )
            self.assertIn("unexpected paths: SECRET.md", str(raised.exception))
            self.assertEqual(git(repo, "rev-parse", "HEAD"), base)
            self.assertEqual(task_path.read_bytes(), task_before)
            self.assertEqual(
                git(repo, "status", "--porcelain", "--untracked-files=all"),
                status_before,
            )

    def test_land_accepts_declared_non_ascii_paths(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            self.init_bound_repo(repo)
            # The reporter's default config: git C-quotes non-ASCII paths in
            # listings unless told otherwise (#545).
            git(repo, "config", "core.quotepath", "true")
            declared = "docs/4-决策/0007-notes.md"
            task = TASK_FILE.replace("  - src/app.py\n", f"  - {declared}\n")
            self.write(repo, ".project/tasks/T001.md", task)
            git(repo, "commit", "-q", "-am", "declare non-ascii file")
            base = git(repo, "rev-parse", "HEAD")
            isolation.isolate_task(repo, base, "T001", 1)
            self.write(repo, declared, "notes\n")
            isolation.land(
                repo,
                repo,
                base,
                "T001",
                "add greeting",
                ".project/tasks/T001.md",
                [declared],
            )
            self.assertIn(declared, git(repo, "log", "-1", "--format=%b"))
            self.assertIn(declared, isolation.committed_paths_since(repo, base))

    def test_allowed_changes_accept_files_under_a_declared_directory(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            base = self.init_bound_repo(repo)
            isolation.validate_allowed_changes(
                repo, base, {"fixtures/set/a.json", "fixtures/set/deep/b.json"}, {"fixtures/set"}
            )
            # A sibling, the repository root and a path below a base file stay undeclared.
            for path, declared in (
                ("fixtures/setx.json", "fixtures/set"),
                ("fixtures/set/a.json", "."),
                ("src/app.py/a.json", "src/app.py"),
            ):
                with self.subTest(path=path, declared=declared):
                    with self.assertRaises(isolation.IsolationError) as raised:
                        isolation.validate_allowed_changes(repo, base, {path}, {declared})
                    self.assertIn(f"unexpected paths: {path};", str(raised.exception))

    def refuse_crlf_staging(self, repo: Path) -> None:
        """Make `git add` fail for a CRLF file; status and diff only warn."""
        # An attribute, not core.autocrlf: the test runner sets that in the
        # environment, and the environment overrides repository config.
        self.write(repo, ".git/info/attributes", "* text eol=lf\n")
        git(repo, "config", "core.safecrlf", "true")

    def test_land_staging_failure_reports_git_stderr(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            base = self.init_bound_repo(repo)
            self.refuse_crlf_staging(repo)
            isolation.isolate_task(repo, base, "T001", 1)
            self.write(repo, "src/app.py", "print('done')\r\n")
            with self.assertRaisesRegex(
                isolation.IsolationError,
                r"could not stage the change set: .*CRLF would be replaced by LF in src/app\.py",
            ):
                isolation.land(
                    repo, repo, base, "T001", "add greeting", ".project/tasks/T001.md", ["src/app.py"]
                )
            self.assertEqual(git(repo, "rev-parse", "HEAD"), base)

    def test_checkpoint_staging_failure_reports_git_stderr(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            base = self.init_bound_repo(repo)
            self.refuse_crlf_staging(repo)
            self.write(repo, ".project/STATE.md", "roadmap done\r\n")
            with self.assertRaisesRegex(
                isolation.IsolationError,
                r"could not stage the change set: .*CRLF would be replaced by LF in \.project/STATE\.md",
            ):
                isolation.checkpoint(
                    repo, base, "roadmap: program roadmap approved",
                    "Why: approved roadmap checkpoint", [".project"],
                )
            self.assertEqual(git(repo, "rev-parse", "HEAD"), base)

    def test_failed_commit_restores_task_and_index(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            base = self.init_bound_repo(repo)
            isolation.isolate_task(repo, base, "T001", 1)
            self.write(repo, "src/app.py", "print('staged')\n")
            git(repo, "add", "src/app.py")
            self.write(repo, "src/app.py", "print('unstaged')\n")
            self.write(repo, ".project/tasks/T001.md", TASK_FILE + "log\n")
            hook = repo / ".git/hooks/pre-commit"
            observed = repo / ".git/pre-commit-task-state"
            hook.write_bytes(
                "#!/bin/sh\n"
                "sed -n 's/^status: //p' .project/tasks/T001.md > "
                ".git/pre-commit-task-state\n"
                "exit 1\n".encode("utf-8"),
            )
            hook.chmod(0o755)
            task_path = repo / ".project/tasks/T001.md"
            task_before = task_path.read_bytes()
            cached_before = git(repo, "diff", "--cached", "--binary")
            working_before = git(repo, "diff", "--binary")

            with self.assertRaises(isolation.IsolationError):
                isolation.land(
                    repo,
                    repo,
                    base,
                    "T001",
                    "add greeting",
                    ".project/tasks/T001.md",
                    ["src/app.py"],
                )

            self.assertEqual(git(repo, "rev-parse", "HEAD"), base)
            self.assertEqual(task_path.read_bytes(), task_before)
            self.assertEqual(git(repo, "diff", "--cached", "--binary"), cached_before)
            self.assertEqual(git(repo, "diff", "--binary"), working_before)
            self.assertEqual(observed.read_text(encoding="utf-8").strip(), "done")

    def test_keyboard_interrupt_restores_task_and_index(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            base = self.init_bound_repo(repo)
            isolation.isolate_task(repo, base, "T001", 1)
            self.write(repo, "src/app.py", "print('staged')\n")
            git(repo, "add", "src/app.py")
            self.write(repo, "src/app.py", "print('unstaged')\n")
            self.write(repo, ".project/tasks/T001.md", TASK_FILE + "log\n")
            task_path = repo / ".project/tasks/T001.md"
            task_before = task_path.read_bytes()
            cached_before = git(repo, "diff", "--cached", "--binary")
            working_before = git(repo, "diff", "--binary")

            def interrupt(*_args: object, **_kwargs: object) -> str:
                git(repo, "add", "-A")
                raise KeyboardInterrupt

            with mock.patch.object(
                isolation, "commit_allowed_changes", side_effect=interrupt
            ):
                with self.assertRaises(KeyboardInterrupt):
                    isolation.land(
                        repo,
                        repo,
                        base,
                        "T001",
                        "add greeting",
                        ".project/tasks/T001.md",
                        ["src/app.py"],
                    )

            self.assertEqual(git(repo, "rev-parse", "HEAD"), base)
            self.assertEqual(task_path.read_bytes(), task_before)
            self.assertEqual(git(repo, "diff", "--cached", "--binary"), cached_before)
            self.assertEqual(git(repo, "diff", "--binary"), working_before)

    def test_parallel_land_rejects_a_precommitted_product_only_change(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            base = self.init_bound_repo(repo)
            isolated = isolation.isolate_task(repo, base, "T001", 2)
            source = Path(isolated["worktree"])
            self.write(source, "src/app.py", "print('done')\n")
            git(source, "add", "src/app.py")
            git(
                source,
                "commit",
                "-q",
                "-m",
                "T001: add greeting",
                "-m",
                isolation.task_commit_body(
                    ".project/tasks/T001.md", ["src/app.py"], base
                ),
            )

            with self.assertRaisesRegex(isolation.IsolationError, "does not touch the task file"):
                isolation.land(
                    repo,
                    source,
                    base,
                    "T001",
                    "add greeting",
                    ".project/tasks/T001.md",
                    ["src/app.py"],
                )

            self.assertEqual(git(repo, "rev-parse", "HEAD"), base)

    def test_land_rejects_a_non_append_task_change(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            base = self.init_bound_repo(repo)
            self.write(repo, "src/app.py", "print('done')\n")
            self.write(
                repo,
                ".project/tasks/T001.md",
                TASK_FILE.replace("task T001", "changed task") + "log\n",
            )

            with self.assertRaisesRegex(isolation.IsolationError, "append-only"):
                isolation.land(
                    repo,
                    repo,
                    base,
                    "T001",
                    "add greeting",
                    ".project/tasks/T001.md",
                    ["src/app.py"],
                )

            self.assertEqual(git(repo, "rev-parse", "HEAD"), base)

    def test_parallel_conflict_aborts_and_keeps_primary_clean(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            base = self.init_bound_repo(repo)
            isolated = isolation.isolate_task(repo, base, "T001", 2)
            source = Path(isolated["worktree"])
            self.write(repo, "src/app.py", "print('primary')\n")
            git(repo, "add", "src/app.py")
            git(repo, "commit", "-q", "-m", "bookkeeping overlap")
            self.write(source, "src/app.py", "print('task')\n")
            self.write(source, ".project/tasks/T001.md", TASK_FILE + "log\n")
            with self.assertRaises(isolation.IsolationError) as raised:
                isolation.land(
                    repo,
                    source,
                    base,
                    "T001",
                    "add greeting",
                    ".project/tasks/T001.md",
                    ["src/app.py"],
                )
            self.assertIn("conflict:", str(raised.exception))
            self.assertEqual(git(repo, "branch", "--show-current"), "gsd-path/M001")
            self.assertFalse(git(repo, "status", "--porcelain"))
            in_progress = subprocess.run(
                ("git", "-C", str(repo), "rev-parse", "-q", "--verify", "CHERRY_PICK_HEAD"),
                capture_output=True,
                check=False,
            )
            self.assertNotEqual(in_progress.returncode, 0)

    def test_retire_serial_is_noop(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            base = self.init_bound_repo(repo)
            isolation.isolate_task(repo, base, "T001", 1)
            result = isolation.retire(repo, repo, None, False)
            self.assertFalse(result["retired"])
            self.assertEqual(result["reason"], "serial")
            self.assertEqual(git(repo, "branch", "--show-current"), "gsd-path/M001")

    def test_retire_removes_named_sidecar(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            base = self.init_bound_repo(repo)
            isolated = isolation.isolate_verify(repo, base, "inspect-codebase")
            worktree = Path(isolated["worktree"])
            isolation.retire(repo, worktree, isolated["branch"], False)
            self.assertFalse(worktree.exists())
            missing = subprocess.run(
                (
                    "git",
                    "-C",
                    str(repo),
                    "show-ref",
                    "--verify",
                    "--quiet",
                    "refs/heads/gsd-path-verify/inspect-codebase",
                ),
                check=False,
            )
            self.assertNotEqual(missing.returncode, 0)
            self.assertEqual(git(repo, "branch", "--show-current"), "gsd-path/M001")

    def test_retire_unused_verify_preserves_uncommitted_sidecar_work(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            base = self.init_bound_repo(repo)
            isolated = isolation.isolate_verify(repo, base, "blocked-task")
            worktree = Path(isolated["worktree"])
            unexpected = worktree / "unexpected.txt"
            unexpected.write_bytes(b"preserve this\n")

            with self.assertRaisesRegex(isolation.IsolationError, "uncommitted files; preserving it"):
                isolation.retire_unused_verify(repo, worktree, base, isolated["branch"])

            self.assertTrue(unexpected.is_file())
            self.assertTrue(worktree.is_dir())
            self.assertEqual(git(worktree, "rev-parse", "HEAD"), base)
            self.assertEqual(
                git(repo, "rev-parse", "refs/heads/gsd-path-verify/blocked-task"), base
            )

    def test_retire_unused_verify_preserves_advanced_head_and_ignored_files(self) -> None:
        for kind in ("advanced", "ignored"):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as temporary:
                repo = Path(temporary) / "repo"
                repo.mkdir()
                base = self.init_bound_repo(repo)
                if kind == "ignored":
                    self.write(repo, ".gitignore", "ignored.txt\n")
                    git(repo, "add", ".gitignore")
                    git(repo, "commit", "-q", "-m", "ignore Verify output")
                    base = git(repo, "rev-parse", "HEAD")
                isolated = isolation.isolate_verify(repo, base, f"blocked-{kind}")
                worktree = Path(isolated["worktree"])
                if kind == "advanced":
                    self.write(worktree, ".project/unexpected.md", "preserve committed output\n")
                    git(worktree, "add", ".project/unexpected.md")
                    git(worktree, "commit", "-q", "-m", "unexpected Verify output")
                    expected = "HEAD changed; preserving it"
                else:
                    self.write(worktree, "ignored.txt", "preserve ignored output\n")
                    expected = "uncommitted files; preserving it"

                with self.assertRaisesRegex(isolation.IsolationError, expected):
                    isolation.retire_unused_verify(repo, worktree, base, isolated["branch"])

                preserved = (worktree / ".project/unexpected.md" if kind == "advanced"
                             else worktree / "ignored.txt")
                self.assertTrue(preserved.is_file())
                self.assertTrue(worktree.is_dir())

    def test_retire_unused_verify_preserves_advanced_and_ignored_sidecar_work(self) -> None:
        for kind in ("advanced", "ignored"):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as temporary:
                repo = Path(temporary) / "repo"
                repo.mkdir()
                base = self.init_bound_repo(repo)
                if kind == "ignored":
                    self.write(repo, ".gitignore", "ignored.txt\n")
                    git(repo, "add", ".gitignore")
                    git(repo, "commit", "-q", "-m", "ignore Verify output")
                    base = git(repo, "rev-parse", "HEAD")
                isolated = isolation.isolate_verify(repo, base, f"blocked-{kind}")
                worktree = Path(isolated["worktree"])
                if kind == "advanced":
                    self.write(worktree, ".project/unexpected.md", "preserve committed output\n")
                    git(worktree, "add", ".project/unexpected.md")
                    git(worktree, "commit", "-q", "-m", "unexpected Verify output")
                    expected = "HEAD changed; preserving it"
                else:
                    self.write(worktree, "ignored.txt", "preserve ignored output\n")
                    expected = "uncommitted files; preserving it"

                with self.assertRaisesRegex(isolation.IsolationError, expected):
                    isolation.retire_unused_verify(repo, worktree, base, isolated["branch"])

                preserved = (worktree / ".project/unexpected.md" if kind == "advanced"
                             else worktree / "ignored.txt")
                self.assertTrue(preserved.is_file())
                self.assertTrue(worktree.is_dir())

    def test_collect_artifact_copies_only_the_expected_real_file(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            base = self.init_bound_repo(repo)
            isolated = isolation.isolate_verify(repo, base, "review-final")
            source = Path(isolated["worktree"])
            self.write(source, ".project/review/FINAL.md", "reviewed\n")

            result = isolation.collect_artifact(
                repo,
                source,
                base,
                isolated["branch"],
                ".project/review/FINAL.md",
                ".project/review/FINAL.md",
            )
            retried = isolation.collect_artifact(
                repo,
                source,
                base,
                isolated["branch"],
                ".project/review/FINAL.md",
                ".project/review/FINAL.md",
            )

            self.assertEqual(
                (repo / ".project/review/FINAL.md").read_text(encoding="utf-8"),
                "reviewed\n",
            )
            self.assertEqual(result["bytes"], 9)
            self.assertEqual(len(result["sha256"]), 64)
            self.assertEqual(result, retried)
            self.assertFalse(git(source, "status", "--porcelain"))
            self.assertTrue(source.exists())

    def test_collect_artifact_rejects_extra_sidecar_changes(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            base = self.init_bound_repo(repo)
            isolated = isolation.isolate_verify(repo, base, "review-final")
            source = Path(isolated["worktree"])
            self.write(source, ".project/review/FINAL.md", "reviewed\n")
            self.write(source, "unexpected.txt", "no\n")

            with self.assertRaisesRegex(isolation.IsolationError, "unexpected sidecar paths"):
                isolation.collect_artifact(
                    repo,
                    source,
                    base,
                    isolated["branch"],
                    ".project/review/FINAL.md",
                    ".project/review/FINAL.md",
                )
            self.assertFalse((repo / ".project/review/FINAL.md").exists())

    def test_collect_artifact_rejects_a_stale_primary_head(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            base = self.init_bound_repo(repo)
            isolated = isolation.isolate_verify(repo, base, "stale-review")
            source = Path(isolated["worktree"])
            self.write(source, ".project/review/FINAL.md", "reviewed\n")
            self.write(repo, ".project/STATE.md", "advanced\n")
            git(repo, "add", ".project/STATE.md")
            git(repo, "commit", "-q", "-m", "advance primary")

            with self.assertRaisesRegex(isolation.IsolationError, "primary worktree HEAD"):
                isolation.collect_artifact(
                    repo,
                    source,
                    base,
                    isolated["branch"],
                    ".project/review/FINAL.md",
                    ".project/review/FINAL.md",
                )

            self.assertFalse((repo / ".project/review/FINAL.md").exists())

    def test_collect_artifact_refuses_to_overwrite_different_content(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            base = self.init_bound_repo(repo)
            isolated = isolation.isolate_verify(repo, base, "existing-review")
            source = Path(isolated["worktree"])
            self.write(source, ".project/review/FINAL.md", "new review\n")
            self.write(repo, ".project/review/FINAL.md", "existing review\n")

            with self.assertRaisesRegex(isolation.IsolationError, "proven expected version"):
                isolation.collect_artifact(
                    repo,
                    source,
                    base,
                    isolated["branch"],
                    ".project/review/FINAL.md",
                    ".project/review/FINAL.md",
                )

            self.assertEqual(
                (repo / ".project/review/FINAL.md").read_text(encoding="utf-8"),
                "existing review\n",
            )

    def test_collect_artifact_replaces_a_destination_proven_at_base(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            self.init_bound_repo(repo)
            self.write(repo, ".project/review/FINAL.md", "old review\n")
            git(repo, "add", ".project/review/FINAL.md")
            git(repo, "commit", "-q", "-m", "old review")
            base = git(repo, "rev-parse", "HEAD")
            isolated = isolation.isolate_verify(repo, base, "replace-base-review")
            source = Path(isolated["worktree"])
            self.write(source, ".project/review/FINAL.md", "new review\n")

            result = isolation.collect_artifact(
                repo,
                source,
                base,
                isolated["branch"],
                ".project/review/FINAL.md",
                ".project/review/FINAL.md",
                "base",
            )
            retried = isolation.collect_artifact(
                repo,
                source,
                base,
                isolated["branch"],
                ".project/review/FINAL.md",
                ".project/review/FINAL.md",
                "base",
            )

            self.assertTrue(result["replaced"])
            self.assertEqual(result, retried)
            self.assertFalse(git(source, "status", "--porcelain"))
            self.assertEqual(
                (repo / ".project/review/FINAL.md").read_text(encoding="utf-8"),
                "new review\n",
            )

    def test_collect_artifact_retries_with_the_prior_collected_hash(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            base = self.init_bound_repo(repo)
            first = isolation.isolate_verify(repo, base, "first-review")
            first_source = Path(first["worktree"])
            self.write(first_source, ".project/review/FINAL.md", "first review\n")
            first_result = isolation.collect_artifact(
                repo,
                first_source,
                base,
                first["branch"],
                ".project/review/FINAL.md",
                ".project/review/FINAL.md",
            )
            second = isolation.isolate_verify(repo, base, "second-review")
            second_source = Path(second["worktree"])
            self.write(second_source, ".project/review/FINAL.md", "fixed review\n")

            result = isolation.collect_artifact(
                repo,
                second_source,
                base,
                second["branch"],
                ".project/review/FINAL.md",
                ".project/review/FINAL.md",
                first_result["sha256"],
            )

            self.assertEqual(result["previous_sha256"], first_result["sha256"])
            self.assertEqual(
                (repo / ".project/review/FINAL.md").read_text(encoding="utf-8"),
                "fixed review\n",
            )

    def test_collect_artifact_rejects_a_stale_expected_hash(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            base = self.init_bound_repo(repo)
            isolated = isolation.isolate_verify(repo, base, "stale-hash-review")
            source = Path(isolated["worktree"])
            self.write(source, ".project/review/FINAL.md", "new review\n")
            self.write(repo, ".project/review/FINAL.md", "current review\n")

            with self.assertRaisesRegex(
                isolation.IsolationError, "changed after its expected version"
            ):
                isolation.collect_artifact(
                    repo,
                    source,
                    base,
                    isolated["branch"],
                    ".project/review/FINAL.md",
                    ".project/review/FINAL.md",
                    "0" * 64,
                )

            self.assertEqual(
                (repo / ".project/review/FINAL.md").read_text(encoding="utf-8"),
                "current review\n",
            )

    def test_collect_artifact_cleans_a_staged_new_artifact(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            base = self.init_bound_repo(repo)
            isolated = isolation.isolate_verify(repo, base, "staged-review")
            source = Path(isolated["worktree"])
            self.write(source, ".project/review/FINAL.md", "reviewed\n")
            git(source, "add", ".project/review/FINAL.md")

            isolation.collect_artifact(
                repo,
                source,
                base,
                isolated["branch"],
                ".project/review/FINAL.md",
                ".project/review/FINAL.md",
            )

            self.assertFalse(git(source, "status", "--porcelain"))
            self.assertEqual(
                (repo / ".project/review/FINAL.md").read_text(encoding="utf-8"),
                "reviewed\n",
            )

    def test_checkpoint_commits_only_allowlisted_paths_with_canonical_message(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            base = self.init_bound_repo(repo)
            self.write(repo, ".project/STATE.md", "roadmap done\n")

            result = isolation.checkpoint(
                repo,
                base,
                "roadmap: program roadmap approved",
                "Why: approved roadmap checkpoint",
                [".project"],
            )

            self.assertEqual(result["paths"], [".project/STATE.md"])
            self.assertEqual(git(repo, "log", "-1", "--format=%s"), result["subject"])
            self.assertEqual(
                git(repo, "log", "-1", "--format=%b"),
                "Why: approved roadmap checkpoint",
            )

    def test_checkpoint_refuses_unsupported_project_entries(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            base = self.init_bound_repo(repo)
            self.write(repo, ".project/STATE.md", "roadmap done\n")
            self.write(repo, ".project/.DS_Store", "junk\n")

            with self.assertRaisesRegex(isolation.IsolationError, r"unsupported \.project artifacts: \.DS_Store"):
                isolation.checkpoint(
                    repo, base, "roadmap: program roadmap approved", "Why: approved roadmap checkpoint", [".project"],
                )
            self.assertEqual(git(repo, "rev-parse", "HEAD"), base)

    def test_checkpoint_commits_a_staged_removal_of_an_unsupported_entry(self) -> None:
        # Issue #466: a tracked unsupported entry (cloud-bootstrap leftover)
        # must be removable through the checkpoint itself, not a plain commit.
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            base = self.init_bound_repo(repo)
            self.write(repo, ".project/STATE.md", "roadmap done\n")
            (repo / ".project" / "handoff").mkdir()
            self.write(repo, ".project/handoff/bundle.md", "bundle\n")
            git(repo, "add", "-A")
            git(repo, "commit", "-q", "-m", "bootstrap leftover")
            base = git(repo, "rev-parse", "HEAD")
            self.write(repo, ".project/STATE.md", "roadmap approved\n")
            git(repo, "rm", "-rq", ".project/handoff")

            commit = isolation.checkpoint(
                repo, base, "roadmap: program roadmap approved",
                "Why: approved roadmap checkpoint", [".project"],
            )

            self.assertEqual(git(repo, "rev-parse", "HEAD"), commit["commit"])
            remaining = git(repo, "ls-tree", "--name-only", "HEAD", ".project/").split()
            self.assertNotIn(".project/handoff", remaining)

    def test_checkpoint_still_refuses_an_index_only_removal(self) -> None:
        # rm --cached keeps the worktree file; the checkpoint would re-stage
        # and commit it, so it still blocks (#466).
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            base = self.init_bound_repo(repo)
            self.write(repo, ".project/STATE.md", "roadmap done\n")
            (repo / ".project" / "handoff").mkdir()
            self.write(repo, ".project/handoff/bundle.md", "bundle\n")
            git(repo, "add", "-A")
            git(repo, "commit", "-q", "-m", "bootstrap leftover")
            base = git(repo, "rev-parse", "HEAD")
            self.write(repo, ".project/STATE.md", "roadmap approved\n")
            git(repo, "rm", "-rq", "--cached", ".project/handoff")

            with self.assertRaisesRegex(
                isolation.IsolationError, "unsupported .project artifacts: handoff"
            ):
                isolation.checkpoint(
                    repo, base, "roadmap: program roadmap approved",
                    "Why: approved roadmap checkpoint", [".project"],
                )

    def test_checkpoint_retry_returns_the_exact_existing_commit(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            base = self.init_bound_repo(repo)
            self.write(repo, ".project/STATE.md", "roadmap done\n")
            first = isolation.checkpoint(
                repo,
                base,
                "roadmap: program roadmap approved",
                "Why: approved roadmap checkpoint",
                [".project"],
            )

            retried = isolation.checkpoint(
                repo,
                base,
                "roadmap: program roadmap approved",
                "Why: approved roadmap checkpoint",
                [".project"],
            )

            self.assertEqual(first["commit"], retried["commit"])
            self.assertEqual("committed", first["status"])
            self.assertEqual("already-complete", retried["status"])
            self.assertEqual("2", git(repo, "rev-list", "--count", "HEAD"))

    def test_checkpoint_retry_rejects_a_different_message_or_dirty_tree(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            base = self.init_bound_repo(repo)
            self.write(repo, ".project/STATE.md", "roadmap done\n")
            isolation.checkpoint(
                repo,
                base,
                "roadmap: program roadmap approved",
                "Why: approved roadmap checkpoint",
                [".project"],
            )

            with self.assertRaisesRegex(isolation.IsolationError, "HEAD differs"):
                isolation.checkpoint(
                    repo,
                    base,
                    "build: dispatch wave 1",
                    "Why: a different checkpoint",
                    [".project"],
                )

            self.write(repo, ".project/dirty.md", "unfinished\n")
            with self.assertRaisesRegex(isolation.IsolationError, "HEAD differs"):
                isolation.checkpoint(
                    repo,
                    base,
                    "roadmap: program roadmap approved",
                    "Why: approved roadmap checkpoint",
                    [".project"],
                )

    def state_text(self, phase: str, status: str) -> str:
        return f"---\npipeline: gsd-path/v2\nphase: {phase}   # comment\nstatus: {status}\n---\n\n## Log\n"

    def committed_state(self, repo: Path, phase: str, status: str) -> str:
        self.write(repo, ".project/STATE.md", self.state_text(phase, status))
        git(repo, "add", ".project/STATE.md")
        git(repo, "commit", "-q", "-m", f"state {phase}/{status}")
        return git(repo, "rev-parse", "HEAD")

    def test_build_checkpoint_refuses_final_review_outputs_during_ship(self) -> None:
        for phase, status in (("ship", "active"), ('"ship"', "'active'")):
            with self.subTest(phase=phase, status=status), tempfile.TemporaryDirectory() as temporary:
                repo = Path(temporary) / "repo"
                repo.mkdir()
                self.init_bound_repo(repo)
                head = self.committed_state(repo, phase, status)
                self.write(repo, ".project/review/FINAL.md", "# Final Review\n")

                with self.assertRaisesRegex(isolation.IsolationError, "no pre-ship commit"):
                    isolation.checkpoint(
                        repo, head, "build: record final review artifacts",
                        "Why: Commit FINAL.md before archive.", [".project"],
                    )
                self.assertEqual(git(repo, "rev-parse", "HEAD"), head)
                self.assertEqual(git(repo, "diff", "--cached", "--name-only"), "")
                self.assertEqual(
                    (repo / ".project/review/FINAL.md").read_text(encoding="utf-8"), "# Final Review\n"
                )

    def test_checkpoint_outside_ship_active_still_commits(self) -> None:
        cases = (
            ("build", "active", "build: complete milestone", "Why: build done"),
            ("ship", "blocked", "build: record patch findings", "Why: patch build"),
            ("ship", "active", "plan: build plan approved",
             "Why: approved plan checkpoint\nMilestone: M001"),
        )
        for phase, status, subject, body in cases:
            with self.subTest(phase=phase, status=status, subject=subject), \
                    tempfile.TemporaryDirectory() as temporary:
                repo = Path(temporary) / "repo"
                repo.mkdir()
                self.init_bound_repo(repo)
                head = self.committed_state(repo, phase, status)
                # HEAD decides: the working-tree STATE may already be ship/active.
                self.write(repo, ".project/STATE.md", self.state_text("ship", "active"))
                self.write(repo, ".project/review/FINAL.md", "# Final Review\n")

                result = isolation.checkpoint(repo, head, subject, body, [".project"])

                self.assertEqual(result["status"], "committed")
                self.assertEqual(git(repo, "rev-parse", "HEAD^"), head)

    def patch_reentry_state(self, phase: str, status: str, log: str) -> str:
        return f"---\npipeline: gsd-path/v2\nphase: {phase}\nstatus: {status}\n---\n\n## Log\n{log}"

    PATCH_REENTRY_LOG = (
        "- 2026-10-25 — ship — final review blocked; gap final-gap-1 verdict: blocked\n"
        "- 2026-10-25 — plan — patch plan reopened\n"
        "- 2026-10-25 — plan — patch plan approved\n"
        "- 2026-10-25 — build — build started\n"
    )

    def test_build_checkpoint_accepts_patch_reentry_after_ship_active_head(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            self.init_bound_repo(repo)
            # `build: complete milestone` left HEAD at ship/active; the blocked
            # final review went through the patch plan uncommitted (#526).
            head = self.committed_state(repo, "ship", "active")
            self.write(
                repo, ".project/STATE.md",
                self.patch_reentry_state("build", "active", self.PATCH_REENTRY_LOG),
            )
            self.write(repo, ".project/review/PATCH-FINDINGS.md", "# Patch findings\n")
            self.write(repo, ".project/review/final-gap-1.md", "# Gap\n")

            result = isolation.checkpoint(
                repo, head, "build: start patch wave 6",
                "Why: commit the final-review finding set with the approved patch plan",
                [".project"],
            )

            self.assertEqual(result["status"], "committed")
            self.assertEqual(git(repo, "rev-parse", "HEAD^"), head)
            committed = git(repo, "show", "--stat", "--format=", "HEAD")
            self.assertIn(".project/STATE.md", committed)
            self.assertIn(".project/review/PATCH-FINDINGS.md", committed)

    def test_build_checkpoint_accepts_resumed_patch_planner_reentry(self) -> None:
        # A blocked patch planner resumed inside the plan stay: the extra
        # `patch planning blocked` / `planning resumed` events stay between
        # the reopen and the approval (#531).
        log = (
            "- 2026-10-25 — ship — final review blocked; gap final-gap-1 verdict: blocked\n"
            "- 2026-10-25 — plan — patch plan reopened\n"
            "- 2026-10-25 — plan — patch planning blocked: NEEDS-USER ruling pending\n"
            "- 2026-10-25 — plan — planning resumed\n"
            "- 2026-10-25 — plan — patch plan approved\n"
            "- 2026-10-25 — build — build started\n"
        )
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            self.init_bound_repo(repo)
            head = self.committed_state(repo, "ship", "active")
            self.write(
                repo, ".project/STATE.md",
                self.patch_reentry_state("build", "active", log),
            )
            self.write(repo, ".project/review/PATCH-FINDINGS.md", "# Patch findings\n")
            self.write(repo, ".project/review/final-gap-1.md", "# Gap\n")

            result = isolation.checkpoint(
                repo, head, "build: start patch wave 6",
                "Why: commit the final-review finding set with the approved patch plan",
                [".project"],
            )

            self.assertEqual(result["status"], "committed")
            self.assertEqual(git(repo, "rev-parse", "HEAD^"), head)

    def test_build_checkpoint_still_refused_without_patch_reentry_log(self) -> None:
        stale_logs = (
            # A hand-flipped build/active during final review: no patch loop.
            "- 2026-10-25 — ship — final review blocked; gap final-gap-1 verdict: blocked\n",
            # The patch plan reopened but never approved; build never restarted.
            "- 2026-10-25 — plan — patch plan reopened\n"
            "- 2026-10-25 — plan — patch plan approved\n",
            # The patch loop ran, but a later event moved on: not the re-entry tail.
            self.PATCH_REENTRY_LOG + "- 2026-10-25 — build — build done; final review pending\n",
            # Approved and started, but the plan stay never opened with a reopen.
            "- 2026-10-25 — plan — patch plan approved\n"
            "- 2026-10-25 — build — build started\n",
            # A plan stay that opens with `planning resumed` alone never
            # entered through the patch plan.
            "- 2026-10-25 — plan — planning resumed\n"
            "- 2026-10-25 — plan — patch plan approved\n"
            "- 2026-10-25 — build — build started\n",
        )
        for log in stale_logs:
            with tempfile.TemporaryDirectory() as temporary:
                repo = Path(temporary) / "repo"
                repo.mkdir()
                self.init_bound_repo(repo)
                head = self.committed_state(repo, "ship", "active")
                self.write(
                    repo, ".project/STATE.md",
                    self.patch_reentry_state("build", "active", log),
                )
                self.write(repo, ".project/review/FINAL.md", "# Final Review\n")

                with self.assertRaisesRegex(isolation.IsolationError, "no pre-ship commit"):
                    isolation.checkpoint(
                        repo, head, "build: record final review artifacts",
                        "Why: Commit FINAL.md before archive.", [".project"],
                    )
                self.assertEqual(git(repo, "rev-parse", "HEAD"), head)

    def test_checkpoint_rejects_unrelated_changes_without_moving_head(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            base = self.init_bound_repo(repo)
            self.write(repo, ".project/STATE.md", "roadmap done\n")
            self.write(repo, "notes.txt", "user change\n")

            with self.assertRaisesRegex(isolation.IsolationError, "unexpected paths"):
                isolation.checkpoint(
                    repo,
                    base,
                    "roadmap: program roadmap approved",
                    "Why: approved roadmap checkpoint",
                    [".project"],
                )
            self.assertEqual(git(repo, "rev-parse", "HEAD"), base)
            self.assertTrue((repo / "notes.txt").exists())

    def test_build_checkpoint_rejects_task_brief_deletion_or_rename(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            base = self.init_bound_repo(repo)
            task = repo / ".project/tasks/T001.md"
            task.unlink()
            self.write(repo, ".project/tasks/T001.md/part.md", TASK_FILE)

            with self.assertRaisesRegex(
                isolation.IsolationError,
                "never delete or rename task briefs: .project/tasks/T001.md",
            ):
                isolation.checkpoint(
                    repo,
                    base,
                    "build: split T001 into parts",
                    "Why: replace brief with directory",
                    [".project"],
                )
            self.assertEqual(git(repo, "rev-parse", "HEAD"), base)

            (task / "part.md").unlink()
            task.rmdir()
            self.write(repo, ".project/tasks/T001.md", TASK_FILE)
            task.rename(repo / ".project/tasks/T001-split.md")

            with self.assertRaisesRegex(
                isolation.IsolationError, "never delete or rename task briefs: .project/tasks/T001.md"
            ):
                isolation.checkpoint(
                    repo,
                    base,
                    "build: split T001 contracts",
                    "Why: replan disguised as a plan defect",
                    [".project"],
                )
            self.assertEqual(git(repo, "rev-parse", "HEAD"), base)

            (repo / ".project/tasks/T001-split.md").unlink()
            self.write(repo, ".project/archive/001-demo/tasks/T001.md", TASK_FILE)
            with self.assertRaisesRegex(
                isolation.IsolationError,
                "never delete or rename task briefs: .project/tasks/T001.md",
            ):
                isolation.checkpoint(
                    repo,
                    base,
                    "build: repair T001 contract",
                    "Why: unrelated archive entry",
                    [".project"],
                )
            self.assertEqual(git(repo, "rev-parse", "HEAD"), base)

            result = isolation.checkpoint(
                repo,
                base,
                "build: abandon milestone demo",
                "Why: user ruling",
                [".project"],
            )
            self.assertEqual(result["status"], "committed")

    def test_checkpoint_rejects_a_non_bound_primary_branch(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            base = self.init_bound_repo(repo)
            git(repo, "switch", "-q", "-c", "main")
            self.write(repo, ".project/STATE.md", "roadmap done\n")

            with self.assertRaisesRegex(
                isolation.IsolationError,
                "primary branch must be canonical",
            ):
                isolation.checkpoint(
                    repo,
                    base,
                    "roadmap: program roadmap approved",
                    "Why: approved roadmap checkpoint",
                    [".project"],
                )
            self.assertEqual(git(repo, "rev-parse", "HEAD"), base)

    def test_abandon_checkpoint_requires_one_normalized_ruling_line(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            base = self.init_bound_repo(repo)
            self.write(repo, ".project/STATE.md", "abandoned\n")

            with self.assertRaisesRegex(
                isolation.IsolationError, "one Why line"
            ):
                isolation.checkpoint(
                    repo,
                    base,
                    "build: abandon milestone demo",
                    "Why: user ruling\nTasks: none",
                    [".project"],
                )
            with self.assertRaisesRegex(
                isolation.IsolationError, "reason must be normalized"
            ):
                isolation.checkpoint(
                    repo,
                    base,
                    "build: abandon milestone demo",
                    "Why: user  ruling",
                    [".project"],
                )

    def test_retire_refuses_a_dirty_sidecar_without_force(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            base = self.init_bound_repo(repo)
            isolated = isolation.isolate_verify(repo, base, "dirty")
            worktree = Path(isolated["worktree"])
            self.write(worktree, "dirty.txt", "keep\n")

            with self.assertRaisesRegex(isolation.IsolationError, "worktree is dirty"):
                isolation.retire(repo, worktree, isolated["branch"], False)
            self.assertTrue(worktree.exists())

    def test_retire_refuses_a_task_branch_with_unlanded_commits(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            base = self.init_bound_repo(repo)
            isolated = isolation.isolate_task(repo, base, "T001", 2)
            worktree = Path(isolated["worktree"])
            self.write(worktree, "src/app.py", "print('unlanded')\n")
            git(worktree, "add", "src/app.py")
            git(worktree, "commit", "-q", "-m", "T001: add greeting")
            unlanded = git(worktree, "rev-parse", "HEAD")

            for force in (False, True):
                with self.subTest(force=force), self.assertRaisesRegex(
                    isolation.IsolationError,
                    rf"not landed on gsd-path/M001: {unlanded}.*recover --repo",
                ):
                    isolation.retire(repo, worktree, isolated["task_branch"], force)
                self.assertTrue(worktree.exists())
                self.assertEqual(git(repo, "rev-parse", isolated["task_branch"]), unlanded)

    def test_retire_removes_a_landed_task_worktree(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            base = self.init_bound_repo(repo)
            isolated = isolation.isolate_task(repo, base, "T001", 2)
            worktree = Path(isolated["worktree"])
            self.write(worktree, "src/app.py", "print('done')\n")
            self.write(worktree, ".project/tasks/T001.md", TASK_FILE + "log\n")
            isolation.land(
                repo,
                worktree,
                base,
                "T001",
                "add greeting",
                ".project/tasks/T001.md",
                ["src/app.py"],
            )

            result = isolation.retire(repo, worktree, isolated["task_branch"], False)

            self.assertEqual(result["reason"], "removed")
            self.assertFalse(worktree.exists())
            missing = subprocess.run(
                ("git", "-C", str(repo), "rev-parse", "--verify", "--quiet", isolated["task_branch"]),
                check=False,
            )
            self.assertNotEqual(missing.returncode, 0)

    def test_retire_refuses_the_bound_branch(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            self.init_bound_repo(repo)

            with self.assertRaisesRegex(isolation.IsolationError, "bound branch"):
                isolation.retire(repo, repo, "gsd-path/M001", False)

    def test_retire_refuses_a_mismatched_branch_name(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            base = self.init_bound_repo(repo)
            isolated = isolation.isolate_verify(repo, base, "expected")
            worktree = Path(isolated["worktree"])

            with self.assertRaisesRegex(
                isolation.IsolationError,
                "expected gsd-path-verify/other",
            ):
                isolation.retire(
                    repo,
                    worktree,
                    "gsd-path-verify/other",
                    False,
                )
            self.assertTrue(worktree.exists())

    def test_retire_refuses_an_unrecognized_branch(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            base = self.init_bound_repo(repo)
            worktree = Path(temporary) / "feature"
            git(repo, "worktree", "add", "-q", "-b", "feature", str(worktree), base)

            with self.assertRaisesRegex(isolation.IsolationError, "unrecognized branch"):
                isolation.retire(repo, worktree, "feature", False)
            self.assertTrue(worktree.exists())

    def test_retire_refuses_an_unrecognized_branch_when_worktree_is_absent(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            base = self.init_bound_repo(repo)
            git(repo, "branch", "feature", base)
            missing = Path(temporary) / "missing-feature-worktree"

            with self.assertRaisesRegex(isolation.IsolationError, "unrecognized branch"):
                isolation.retire(repo, missing, "feature", True)

            self.assertEqual(git(repo, "rev-parse", "feature"), base)

    def test_retire_removes_a_merged_task_branch_when_worktree_is_absent(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            base = self.init_bound_repo(repo)
            branch = "gsd-path-task/T001"
            git(repo, "branch", branch, base)
            missing = isolation.sidecar_root(repo.resolve(), "task", "T001")

            result = isolation.retire(repo, missing, branch, True)

            self.assertEqual(result["reason"], "branch-only")
            self.assertNotEqual(
                subprocess.run(
                    ("git", "-C", str(repo), "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"),
                    check=False,
                ).returncode,
                0,
            )

    def test_retire_cleans_authorization_when_branch_is_already_absent(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            base = self.init_bound_repo(repo)
            branch = "gsd-path-task/T001"
            authorization = isolation.task_authorization_ref("T001")
            git(repo, "update-ref", authorization, base)
            missing = isolation.sidecar_root(repo.resolve(), "task", "T001")

            result = isolation.retire(repo, missing, branch, True)

            self.assertEqual("already-absent", result["reason"])
            self.assertNotEqual(
                subprocess.run(
                    (
                        "git",
                        "-C",
                        str(repo),
                        "show-ref",
                        "--verify",
                        "--quiet",
                        authorization,
                    ),
                    check=False,
                ).returncode,
                0,
            )

    def half_retired_task(self, repo: Path) -> tuple[str, str, Path, str]:
        base = self.init_bound_repo(repo)
        isolated = isolation.isolate_task(repo, base, "T001", 2)
        worktree = Path(isolated["worktree"])
        self.write(worktree, "src/app.py", "print('done')\n")
        self.write(worktree, ".project/tasks/T001.md", TASK_FILE + "log\n")
        landed = isolation.land(
            repo, worktree, base, "T001", "add greeting", ".project/tasks/T001.md", ["src/app.py"]
        )
        # The checkout is gone but Git could not delete its registration.
        shutil.rmtree(worktree)
        return base, isolated["task_branch"], worktree, landed["commit"]

    def registered_branch(self, repo: Path, worktree: Path) -> Optional[str]:
        return isolation._registered_worktrees(repo).get(worktree.resolve())

    def test_retire_recovers_a_half_retired_task_worktree(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            _, branch, worktree, landed = self.half_retired_task(repo)

            result = isolation.retire(repo, None, branch, True, landed_commit=landed)

            self.assertEqual(result["reason"], "branch-only")
            self.assertIsNone(self.registered_branch(repo, worktree))
            self.assertNotEqual(
                subprocess.run(
                    ("git", "-C", str(repo), "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"),
                    check=False,
                ).returncode,
                0,
            )

    def test_retire_keeps_a_half_retired_registration_when_proof_fails(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            _, branch, worktree, _ = self.half_retired_task(repo)

            # The task is not failed or blocked, so the task-file proof rejects the branch.
            with self.assertRaisesRegex(isolation.IsolationError, "failed or blocked"):
                isolation.retire(repo, None, branch, True, task_file=".project/tasks/T001.md")

            self.assertEqual(self.registered_branch(repo, worktree), f"refs/heads/{branch}")
            git(repo, "rev-parse", "--verify", branch)

    def test_retire_refuses_a_locked_half_retired_registration(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            _, branch, worktree, landed = self.half_retired_task(repo)
            git(repo, "worktree", "lock", str(worktree))

            with self.assertRaisesRegex(isolation.IsolationError, "locked"):
                isolation.retire(repo, None, branch, True, landed_commit=landed)

            self.assertEqual(self.registered_branch(repo, worktree), f"refs/heads/{branch}")
            git(repo, "rev-parse", "--verify", branch)

    def test_retire_refuses_a_foreign_worktree(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            self.init_bound_repo(repo)
            foreign = Path(temporary) / "foreign"
            foreign.mkdir()
            git(foreign, "init", "-b", "gsd-path-verify/foreign")
            git(foreign, "config", "user.email", "test@example.test")
            git(foreign, "config", "user.name", "Test")
            self.write(foreign, "README.md", "foreign\n")
            git(foreign, "add", "README.md")
            git(foreign, "commit", "-q", "-m", "foreign base")

            with self.assertRaisesRegex(isolation.IsolationError, "another repository"):
                isolation.retire(
                    repo,
                    foreign,
                    "gsd-path-verify/foreign",
                    False,
                )
            self.assertTrue(foreign.exists())

    def test_cli_isolate_task_json(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            base = self.init_bound_repo(repo)
            completed = self.run_cli(
                "isolate-task",
                "--repo",
                str(repo),
                "--base",
                base,
                "--task-id",
                "T001",
                "--round-size",
                "1",
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)
            payload = json.loads(completed.stdout)
            self.assertEqual(payload["mode"], "serial")
            self.assertFalse(payload["detached"])

    def test_cli_land_json(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            base = self.init_bound_repo(repo)
            self.write(repo, "src/app.py", "print('done')\n")
            self.write(repo, ".project/tasks/T001.md", TASK_FILE + "log\n")

            completed = self.run_cli(
                "land",
                "--repo",
                str(repo),
                "--source",
                str(repo),
                "--base",
                base,
                "--task-id",
                "T001",
                "--title",
                "add greeting",
                "--task-file",
                ".project/tasks/T001.md",
                "--allow-path",
                "src/app.py",
            )

            self.assertEqual(completed.returncode, 0, completed.stderr)
            payload = json.loads(completed.stdout)
            self.assertEqual(payload["mode"], "serial")
            self.assertEqual(git(repo, "rev-parse", "HEAD"), payload["commit"])

    def test_cli_checkpoint_json(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            base = self.init_bound_repo(repo)
            self.write(repo, ".project/STATE.md", "roadmap done\n")

            completed = self.run_cli(
                "checkpoint",
                "--repo",
                str(repo),
                "--expected-head",
                base,
                "--subject",
                "roadmap: program roadmap approved",
                "--body",
                "Why: approved roadmap checkpoint",
                "--allow-path",
                ".project",
            )

            self.assertEqual(completed.returncode, 0, completed.stderr)
            payload = json.loads(completed.stdout)
            self.assertEqual(payload["paths"], [".project/STATE.md"])
            self.assertEqual(git(repo, "rev-parse", "HEAD"), payload["commit"])

    def test_cli_collect_and_retire_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            base = self.init_bound_repo(repo)
            created = self.run_cli(
                "isolate-verify",
                "--repo",
                str(repo),
                "--base",
                base,
                "--name",
                "cli-review",
            )
            self.assertEqual(created.returncode, 0, created.stderr)
            isolated = json.loads(created.stdout)
            source = Path(isolated["worktree"])
            self.write(source, ".project/review/FINAL.md", "reviewed\n")

            collected = self.run_cli(
                "collect-artifact",
                "--repo",
                str(repo),
                "--source",
                str(source),
                "--base",
                base,
                "--branch",
                isolated["branch"],
                "--source-path",
                ".project/review/FINAL.md",
                "--destination-path",
                ".project/review/FINAL.md",
            )
            self.assertEqual(collected.returncode, 0, collected.stderr)
            retired = self.run_cli(
                "retire",
                "--repo",
                str(repo),
                "--worktree",
                str(source),
                "--branch",
                isolated["branch"],
            )
            self.assertEqual(retired.returncode, 0, retired.stderr)
            self.assertFalse(source.exists())


    def test_activate_refuses_serial_activation_while_parallel_worktree_is_live(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            base = self.init_bound_repo(repo)
            pending = (
                TASK_FILE.replace("status: in-progress", "status: pending")
                .replace("agent: coder", "agent: null")
                .replace("worktree: active", "worktree: null")
                .replace("task_branch: active", "task_branch: null")
            )
            (repo / ".project" / "tasks" / "T001.md").write_bytes(
                pending.encode("utf-8")
            )
            git(repo, "add", ".project/tasks/T001.md")
            git(repo, "commit", "--amend", "-q", "--no-edit")
            base = git(repo, "rev-parse", "HEAD")
            isolated = isolation.isolate_task(repo, base, "T001", 2)
            worktree = Path(isolated["worktree"])
            isolation.activate_task(
                worktree, base, "T001", "coder",
                ".project/tasks/T001.md", "gsd-path-task/T001",
            )

            with self.assertRaisesRegex(
                isolation.IsolationError, "active parallel worktree"
            ):
                isolation.activate_task(
                    repo, base, "T001", "coder", ".project/tasks/T001.md", None
                )

    def test_serial_land_tolerates_primary_bookkeeping_dirt(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            base = self.init_bound_repo(repo)
            self.write(repo, "src/app.py", "print('done')\n")
            self.write(repo, ".project/tasks/T001.md", TASK_FILE + "- log\n")
            self.write(repo, ".project/discuss/ANSWERS.md", "## A001\nruling\n")

            result = isolation.land(
                repo, repo, base, "T001", "add greeting",
                ".project/tasks/T001.md", ["src/app.py"],
            )

            self.assertEqual(result["mode"], "serial")
            changed = git(
                repo, "show", "--name-only", "--format=", result["commit"]
            ).split()
            self.assertIn("src/app.py", changed)
            self.assertNotIn(".project/discuss/ANSWERS.md", changed)
            self.assertIn(
                ".project/discuss/ANSWERS.md", isolation.uncommitted_paths(repo)
            )

    def test_serial_land_still_refuses_unrelated_project_dirt(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            base = self.init_bound_repo(repo)
            self.write(repo, "src/app.py", "print('done')\n")
            self.write(repo, ".project/tasks/T001.md", TASK_FILE + "- log\n")
            self.write(repo, ".project/intent/INTENT.md", "scope\n")

            with self.assertRaisesRegex(
                isolation.IsolationError,
                r"unexpected paths: \.project/intent/INTENT\.md; landing allows",
            ):
                isolation.land(
                    repo, repo, base, "T001", "add greeting",
                    ".project/tasks/T001.md", ["src/app.py"],
                )

    def test_ensure_verify_sidecar_recreates_a_deleted_sidecar(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            base = self.init_bound_repo(repo)
            created = isolation.isolate_verify(repo, base, "task-t001-verify")
            sidecar = Path(created["worktree"])
            branch = str(created["branch"])
            shutil.rmtree(sidecar)

            ensured = isolation.ensure_verify_sidecar(repo, base, branch)

            self.assertEqual(ensured["worktree"], str(sidecar))
            self.assertEqual(git(sidecar, "branch", "--show-current"), branch)
            self.assertEqual(git(sidecar, "rev-parse", "HEAD"), base)
            reused = isolation.ensure_verify_sidecar(repo, base, branch)
            self.assertEqual(reused["worktree"], str(sidecar))

    def test_ensure_verify_sidecar_refuses_a_foreign_directory(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            base = self.init_bound_repo(repo)
            created = isolation.isolate_verify(repo, base, "task-t001-verify")
            sidecar = Path(created["worktree"])
            branch = str(created["branch"])
            shutil.rmtree(sidecar)
            sidecar.mkdir()
            (sidecar / "keep.txt").write_bytes(b"user data\n")

            with self.assertRaisesRegex(
                isolation.IsolationError, "ownership changed"
            ):
                isolation.ensure_verify_sidecar(repo, base, branch)
            self.assertTrue((sidecar / "keep.txt").exists())

    def test_retire_removes_a_clean_sidecar_with_initialized_submodules(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            base = self.init_bound_repo(repo)
            vendor = Path(temporary) / "vendor"
            vendor.mkdir()
            git(vendor, "init", "-b", "main")
            git(vendor, "config", "user.email", "t@example.test")
            git(vendor, "config", "user.name", "T")
            (vendor / "lib.txt").write_bytes(b"lib\n")
            git(vendor, "add", "lib.txt")
            git(vendor, "commit", "-q", "-m", "lib")
            created = isolation.isolate_verify(repo, base, "task-t001-verify")
            sidecar = Path(created["worktree"])
            git(sidecar, "-c", "protocol.file.allow=always",
                "submodule", "add", str(vendor), "vendor/sub")
            git(sidecar, "commit", "-q", "-m", "vendor the dependency")

            refused = subprocess.run(
                ("git", "-C", str(repo), "worktree", "remove", str(sidecar)),
                capture_output=True, encoding="utf-8", errors="replace", check=False,
            )
            self.assertNotEqual(refused.returncode, 0, refused.stdout + refused.stderr)

            result = isolation.retire(repo, sidecar, str(created["branch"]), False)

            self.assertEqual(result["reason"], "removed")
            self.assertFalse(sidecar.exists())
            self.assertNotIn(
                "gsd-path-verify/task-t001-verify",
                git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads/"),
            )

    def test_retire_unlinks_a_directory_link_in_the_sidecar_without_touching_its_target(self) -> None:
        # git worktree remove on Git for Windows older than 2.54 recurses
        # through junctions; a gitignored link passes the cleanliness check
        # (#462). Removal must unlink the link and never touch the target.
        for ignored in (True, False):
            with self.subTest(ignored=ignored), tempfile.TemporaryDirectory() as temporary:
                repo = Path(temporary) / "repo"
                repo.mkdir()
                base = self.init_bound_repo(repo)
                if ignored:
                    (repo / ".gitignore").write_bytes(b"build/\n")
                    git(repo, "add", ".gitignore")
                    git(repo, "commit", "-q", "-m", "ignore build")
                    base = git(repo, "rev-parse", "HEAD")
                precious = Path(temporary) / "outside"
                precious.mkdir()
                (precious / "sdk.dll").write_bytes(b"\x00SDK")
                created = isolation.isolate_verify(repo, base, "task-t001-verify")
                sidecar = Path(created["worktree"])
                (sidecar / "build").symlink_to(precious, target_is_directory=True)

                result = isolation.retire(repo, sidecar, str(created["branch"]), True)

                self.assertEqual(result["reason"], "removed")
                self.assertFalse(sidecar.exists())
                self.assertFalse((precious / "sdk.dll").is_symlink())
                self.assertEqual((precious / "sdk.dll").read_bytes(), b"\x00SDK")
                self.assertEqual(list(precious.iterdir()), [precious / "sdk.dll"])

    def test_unlink_link_like_removes_links_and_spares_targets(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            target_dir = root / "target-dir"
            target_dir.mkdir()
            (target_dir / "keep.txt").write_text("keep\n")
            target_file = root / "target.bin"
            target_file.write_bytes(b"\x00BIN")
            tree = root / "disposable"
            tree.mkdir()
            (tree / "regular.txt").write_text("x\n")
            (tree / "build").symlink_to(target_dir, target_is_directory=True)
            (tree / "tool.cfg").symlink_to(target_file)
            nested = tree / "sub"
            nested.mkdir()
            (nested / "link").symlink_to(target_dir, target_is_directory=True)

            isolation._unlink_link_like(tree)

            for gone in (tree / "build", tree / "tool.cfg", nested / "link"):
                self.assertFalse(gone.exists(), gone)
            self.assertTrue((tree / "regular.txt").exists())
            self.assertTrue(nested.is_dir())
            self.assertEqual((target_dir / "keep.txt").read_text(), "keep\n")
            self.assertEqual(target_file.read_bytes(), b"\x00BIN")

    def test_unlink_link_like_spares_tracked_symlinks_so_a_clean_retire_succeeds(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            self.init_bound_repo(repo)
            (repo / "src-link").symlink_to("src", target_is_directory=True)
            git(repo, "add", "src-link")
            git(repo, "commit", "-q", "-m", "track a symlink")
            base = git(repo, "rev-parse", "HEAD")
            precious = Path(temporary) / "outside"
            precious.mkdir()
            (precious / "sdk.dll").write_bytes(b"\x00SDK")
            created = isolation.isolate_verify(repo, base, "task-t001-verify")
            sidecar = Path(created["worktree"])
            (sidecar / "build").symlink_to(precious, target_is_directory=True)

            isolation._unlink_link_like(sidecar)

            self.assertTrue((sidecar / "src-link").is_symlink())
            self.assertFalse((sidecar / "build").is_symlink())
            self.assertEqual(git(sidecar, "status", "--porcelain", "--untracked-files=all"), "")

            result = isolation.retire(repo, sidecar, str(created["branch"]), False)

            self.assertEqual(result["reason"], "removed")
            self.assertFalse(sidecar.exists())
            self.assertEqual((precious / "sdk.dll").read_bytes(), b"\x00SDK")
            self.assertEqual((repo / "src" / "app.py").read_text(), "print('base')\n")

    def test_unlink_link_like_unlinks_a_symlink_replacing_a_tracked_file(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            base = self.init_bound_repo(repo)
            precious = Path(temporary) / "outside"
            precious.mkdir()
            (precious / "sdk.dll").write_bytes(b"\x00SDK")
            created = isolation.isolate_verify(repo, base, "task-t001-verify")
            sidecar = Path(created["worktree"])
            (sidecar / "src" / "app.py").unlink()
            (sidecar / "src" / "app.py").symlink_to(precious, target_is_directory=True)

            isolation._unlink_link_like(sidecar)

            self.assertFalse(os.path.lexists(sidecar / "src" / "app.py"))
            self.assertEqual(list(precious.iterdir()), [precious / "sdk.dll"])
            self.assertEqual((precious / "sdk.dll").read_bytes(), b"\x00SDK")
            self.assertEqual(
                git(sidecar, "status", "--porcelain", "--untracked-files=all"), "D src/app.py")

    def test_unlink_link_like_aborts_on_an_unscannable_directory(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            tree = Path(temporary) / "disposable"
            locked = tree / "locked"
            locked.mkdir(parents=True)
            (locked / "hidden.txt").write_text("x\n")
            locked.chmod(0)
            try:
                try:
                    os.listdir(locked)
                except PermissionError:
                    pass
                else:
                    self.skipTest("platform grants access to a mode-000 directory")

                with self.assertRaisesRegex(isolation.IsolationError, "could not scan"):
                    isolation._unlink_link_like(tree)
            finally:
                locked.chmod(stat.S_IRWXU)

    def test_unlink_link_like_fails_loud_when_a_link_cannot_be_unlinked(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            target_dir = root / "target-dir"
            target_dir.mkdir()
            sentinel = target_dir / "sentinel.txt"
            sentinel.write_text("keep\n")
            inner = target_dir / "inner"
            inner.symlink_to(sentinel)
            tree = root / "disposable"
            tree.mkdir()
            (tree / "regular.txt").write_text("x\n")
            stuck = tree / "stuck"
            stuck.symlink_to(target_dir, target_is_directory=True)
            real_unlink = os.unlink

            def unlink(path, *args, **kwargs):
                if os.path.basename(os.fspath(path)) == "stuck":
                    raise PermissionError("read-only link")
                return real_unlink(path, *args, **kwargs)

            with mock.patch.object(isolation.os, "unlink", side_effect=unlink), \
                    mock.patch.object(isolation.os, "rmdir", side_effect=OSError("not a dir")):
                with self.assertRaisesRegex(
                    isolation.IsolationError, "could not unlink link-like entries"
                ):
                    isolation._unlink_link_like(tree)

            self.assertTrue(stuck.is_symlink())
            self.assertTrue(inner.is_symlink())
            self.assertEqual(sentinel.read_text(), "keep\n")
            self.assertTrue((tree / "regular.txt").exists())

    # Above the process argument limit of every supported platform (#412):
    # Windows 32 KiB per command, Linux 128 KiB per argument, macOS 1 MiB in all.
    OVERSIZED_BODY = "Task: .project/tasks/T001.md\nFiles:\n" + "- src/removed.py\n" * 130000

    def test_commit_pending_takes_a_body_above_the_argument_limit(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.init_bound_repo(root)
            self.write(root, "src/app.py", "print('changed')\n")

            commit = isolation._commit_pending(
                root, {"src/app.py"}, "T001: change", self.OVERSIZED_BODY
            )

            self.assertEqual(commit, git(root, "rev-parse", "HEAD"))
            self.assertEqual(
                git(root, "log", "-1", "--format=%B"),
                "T001: change\n\n" + self.OVERSIZED_BODY.strip(),
            )

    def test_landing_commit_takes_a_body_above_the_argument_limit(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            base = self.init_bound_repo(root)
            self.write(root, "src/app.py", "print('changed')\n")

            commit, _, _ = isolation.commit_allowed_changes(
                root, base, "T001: change", {"src/app.py"}, self.OVERSIZED_BODY
            )

            self.assertEqual(commit, git(root, "rev-parse", "HEAD"))
            self.assertEqual(
                git(root, "log", "-1", "--format=%B"),
                "T001: change\n\n" + self.OVERSIZED_BODY.strip(),
            )

    def test_commit_message_ends_its_last_line_as_a_message_argument_does(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.init_bound_repo(root)
            git(root, "config", "commit.cleanup", "verbatim")
            self.write(root, "src/app.py", "print('changed')\n")

            isolation._commit_pending(root, {"src/app.py"}, "T001: change", "Files:\n- src/app.py")

            raw = subprocess.run(
                ("git", "-C", str(root), "cat-file", "commit", "HEAD"), capture_output=True, check=True
            ).stdout
            self.assertTrue(raw.endswith(b"\n\nT001: change\n\nFiles:\n- src/app.py\n"), raw)

    def test_serial_land_accepts_a_delete_with_a_similar_add(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            repo.mkdir()
            self.init_bound_repo(repo)
            task = TASK_FILE.replace("  - src/app.py\n", "  - src/app.py\n  - src/main.py\n")
            self.write(repo, ".project/tasks/T001.md", task)
            git(repo, "commit", "-q", "-am", "declare the new name")
            git(repo, "config", "diff.renames", "true")
            base = git(repo, "rev-parse", "HEAD")
            isolation.isolate_task(repo, base, "T001", 1)
            (repo / "src/app.py").rename(repo / "src/main.py")

            result = isolation.land(
                repo, repo, base, "T001", "add greeting", ".project/tasks/T001.md",
                ["src/app.py", "src/main.py"],
            )

            self.assertEqual(
                git(repo, "diff-tree", "--no-commit-id", "--name-status", "-r",
                    "--no-renames", result["commit"]).splitlines(),
                ["M\t.project/tasks/T001.md", "D\tsrc/app.py", "A\tsrc/main.py"],
            )


class RecoverTests(unittest.TestCase):
    TASK = (
        "---\nid: T001\ntitle: add greeting\nwave: {wave}\ndeps: []\nstatus: {status}\n"
        "agent: {agent}\nbase: {base}\nworktree: {worktree}\ntask_branch: {task_branch}\n"
        "files:\n{files}\n---\n\n# T001\n\n## Verify\n\n```bash\n"
        "python3 -c 'print(1)'\n```\n\n## Log\n{log}"
    )
    VERIFY = "python3 -c 'print(1)'"

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name) / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-b", "gsd-path/M001")
        git(self.repo, "config", "user.email", "t@example.test")
        git(self.repo, "config", "user.name", "T")
        (self.repo / "src").mkdir()
        (self.repo / "src/app.py").write_bytes("print('base')\n".encode("utf-8"))
        self.write_task("pending", "null")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-q", "-m", "base")
        self.base = git(self.repo, "rev-parse", "HEAD")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def write_task(
        self,
        status: str,
        base: str,
        *,
        root: Optional[Path] = None,
        agent: str = "null",
        worktree: str = "null",
        task_branch: str = "null",
        files: tuple[str, ...] = ("src/app.py",),
        wave: int = 1,
        log: str = "",
    ) -> None:
        path = (root or self.repo) / ".project/tasks/T001.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(
            self.TASK.format(
                status=status,
                agent=agent,
                base=base,
                worktree=worktree,
                task_branch=task_branch,
                files="\n".join(f"  - {item}" for item in files),
                wave=wave,
                log=log,
            ).encode("utf-8"),
        )

    def dispatch(
        self, root: Optional[Path] = None, task_branch: str = "null"
    ) -> None:
        task_root = root or self.repo
        self.write_task(
            "in-progress",
            self.base,
            root=task_root,
            agent="coder",
            worktree=str(task_root),
            task_branch=task_branch,
        )

    def land(self, *, dispatch: bool = True) -> str:
        if dispatch:
            self.dispatch()
        (self.repo / "src/app.py").write_bytes("print('hello')\n".encode("utf-8"))
        with (self.repo / ".project/tasks/T001.md").open("a") as log:
            log.write("- done\n")
        return isolation.land(
            self.repo, self.repo, self.base, "T001", "add greeting",
            ".project/tasks/T001.md", ["src/app.py"],
        )["commit"]

    def land_parallel(self, content: bytes) -> Path:
        isolated = isolation.isolate_task(self.repo, self.base, "T001", 2)
        source = Path(isolated["worktree"])
        self.dispatch(source, isolated["task_branch"])
        (source / "src/app.py").write_bytes(content)
        with (source / ".project/tasks/T001.md").open("a") as log:
            log.write("- done\n")
        isolation.land(
            self.repo,
            source,
            self.base,
            "T001",
            "add greeting",
            ".project/tasks/T001.md",
            ["src/app.py"],
        )
        return source

    def recover(self) -> dict:
        return isolation.recover(self.repo, Path(".project/tasks"))["tasks"][0]

    def commit_candidate(
        self, *, files: tuple[str, ...] = ("src/app.py",), wave: int = 1
    ) -> str:
        self.write_task(
            "done",
            self.base,
            agent="coder",
            files=files,
            wave=wave,
            log="- done\n",
        )
        (self.repo / "src/app.py").write_bytes("print('hello')\n".encode("utf-8"))
        for path in files:
            if path != "src/app.py":
                (self.repo / path).write_bytes("candidate\n".encode("utf-8"))
        changed = {".project/tasks/T001.md", *files}
        git(self.repo, "add", *sorted(changed))
        body = pipeline_git.task_commit_body(
            ".project/tasks/T001.md", changed, self.base
        )
        git(
            self.repo,
            "commit",
            "-q",
            "-m",
            "T001: add greeting",
            "-m",
            body,
        )
        return git(self.repo, "rev-parse", "HEAD")

    def commit_outside_land(self, base: str) -> str:
        """Hand-mark T001 done and commit its work without isolation.py land."""
        self.write_task("done", base, agent="coder", log="- done\n")
        (self.repo / "src/app.py").write_bytes("print('hello')\n".encode("utf-8"))
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-q", "-m", "feat: direct commit outside land")
        return git(self.repo, "rev-parse", "HEAD")

    def record_verify_pass(self, head: str) -> None:
        build_state.verify_record(str(self.repo), self.VERIFY, head, "pass")

    def test_historical_verify_recovers_landing_after_head_advances(self) -> None:
        landed = self.land()
        (self.repo / "note.txt").write_bytes("later task\n".encode("utf-8"))
        git(self.repo, "add", "note.txt")
        git(self.repo, "commit", "-q", "-m", "later task")
        head = git(self.repo, "rev-parse", "HEAD")
        result = subprocess.run(
            [sys.executable, str(PROJECT_ROOT / "scripts/isolation.py"), "isolate-verify",
             "--repo", str(self.repo), "--base", landed, "--name", "historical",
             "--historical-task", "T001"], capture_output=True, encoding="utf-8", errors="replace",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        sidecar = json.loads(result.stdout)
        root = Path(sidecar["worktree"])
        self.assertEqual(git(root, "rev-parse", "HEAD"), landed)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), head)
        self.assertFalse((root / "note.txt").exists())
        self.assertEqual(subprocess.run([sys.executable, "src/app.py"], cwd=root, capture_output=True, encoding="utf-8", errors="replace").stdout, "hello\n")
        for invalid_commit, task in [(head, "T001"), (landed, "T002"), (self.base, "T001")]:
            with self.assertRaises(isolation.IsolationError):
                isolation.isolate_verify(self.repo, invalid_commit, "invalid", historical_task=task)
        isolation.retire(self.repo, root, sidecar["branch"], False)
        self.assertFalse(root.exists())
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), head)

    def test_legacy_attestation_remains_recoverable(self) -> None:
        head = self.commit_outside_land(self.base)
        self.record_verify_pass(head)
        isolation.attest(self.repo, ".project/tasks/T001.md", "old ruling")
        ledger = self.repo / isolation.VERIFY_LEDGER_PATH
        entry = json.loads(ledger.read_text(encoding="utf-8"))
        entry.pop("schema")
        ledger.write_bytes((json.dumps(entry) + "\n").encode("utf-8"))
        body = pipeline_git.attest_commit_body(".project/tasks/T001.md", self.base, head,
                                               ["src/app.py"], self.VERIFY, "old ruling", legacy=True)
        git(self.repo, "add", str(ledger))
        git(self.repo, "commit", "--amend", "-q", "-m", "attest: T001 — add greeting", "-m", body)
        self.assertEqual(self.recover()["verdict"], "attested")

    def test_attest_preserves_multiline_verify(self) -> None:
        original = self.VERIFY
        self.VERIFY = "test 'a  b' = 'a  b'\nprintf '%s\\n' done"
        self.TASK = self.TASK.replace(original, self.VERIFY)
        self.write_task("pending", "null")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-q", "-m", "multiline contract")
        self.base = git(self.repo, "rev-parse", "HEAD")
        head = self.commit_outside_land(self.base)
        self.record_verify_pass(head)
        result = isolation.attest(self.repo, ".project/tasks/T001.md", "owner ruling")
        self.assertEqual(self.recover()["verdict"], "attested")
        fields, _ = isolation._attest_body_fields(git(self.repo, "log", "-1", "--format=%b", result["commit"]))
        self.assertEqual(json.loads(fields["Verify-JSON"]), self.VERIFY)

    def test_attest_refuses_legacy_ledger_for_new_attestation(self) -> None:
        head = self.commit_outside_land(self.base)
        self.record_verify_pass(head)
        ledger = self.repo / isolation.VERIFY_LEDGER_PATH
        entry = json.loads(ledger.read_text(encoding="utf-8"))
        entry.pop("schema", None)
        ledger.write_bytes((json.dumps(entry) + "\n").encode("utf-8"))
        with self.assertRaisesRegex(isolation.IsolationError, "no passing run"):
            isolation.attest(self.repo, ".project/tasks/T001.md", "owner ruling")

    def test_attest_stands_in_for_a_missing_landing_commit(self) -> None:
        head = self.commit_outside_land(self.base[:9])  # abbreviated recorded base
        self.assertEqual(self.recover()["verdict"], "block")
        self.record_verify_pass(head)

        attested = isolation.attest(
            self.repo, ".project/tasks/T001.md", "owner ruling:  landed by hand "
        )

        self.assertEqual(attested["verdict"], "attested")
        self.assertEqual(attested["base"], self.base)
        self.assertEqual(attested["files"], ["src/app.py"])
        commit = attested["commit"]
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), commit)
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")
        changed = set(git(self.repo, "diff-tree", "--no-commit-id", "--name-only", "-r", commit).splitlines())
        self.assertEqual(changed, {".project/tasks/T001.md", isolation.VERIFY_LEDGER_PATH})
        self.assertEqual(git(self.repo, "log", "-1", "--format=%s", commit), "attest: T001 — add greeting")
        body = git(self.repo, "log", "-1", "--format=%b", commit)
        self.assertIn(f"Base: {self.base}", body)
        self.assertIn(f"Head: {head}", body)
        self.assertIn("Ruling: owner ruling: landed by hand", body)
        task = (self.repo / ".project/tasks/T001.md").read_text(encoding="utf-8")
        self.assertIn(f"base: {self.base}", task)
        self.assertTrue(task.endswith("- attested: owner ruling: landed by hand\n"))

        report = self.recover()
        self.assertEqual(report["verdict"], "attested")
        self.assertEqual(report["commit"], commit)
        proven = isolation.verify_landed_task_files(
            self.repo, [self.repo / ".project/tasks/T001.md"], ".project/tasks", commit
        )
        self.assertEqual(proven["tasks"][0]["verdict"], "attested")
        with self.assertRaisesRegex(isolation.IsolationError, "already attested"):
            isolation.attest(self.repo, ".project/tasks/T001.md", "again")

    def test_attest_requires_verify_evidence_and_a_real_change(self) -> None:
        head = self.commit_outside_land(self.base)
        with self.assertRaisesRegex(isolation.IsolationError, "verify ledger has no passing run"):
            isolation.attest(self.repo, ".project/tasks/T001.md", "ruling")
        with self.assertRaisesRegex(isolation.IsolationError, "ruling must not be empty"):
            isolation.attest(self.repo, ".project/tasks/T001.md", "   ")
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), head)

        # A task dispatched at an in-progress base and marked done without any
        # product change has nothing to attest.
        self.write_task("in-progress", "null", agent="coder")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-q", "-m", "build: dispatch again")
        base = git(self.repo, "rev-parse", "HEAD")
        self.write_task("done", base, agent="coder", log="- done\n")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-q", "-m", "docs: mark done without work")
        self.record_verify_pass(git(self.repo, "rev-parse", "HEAD"))
        with self.assertRaisesRegex(isolation.IsolationError, "no declared file changed"):
            isolation.attest(self.repo, ".project/tasks/T001.md", "ruling")

    def test_attest_refuses_a_proven_landing_and_a_tampered_attestation(self) -> None:
        commit = self.land()
        self.record_verify_pass(commit)
        with self.assertRaisesRegex(isolation.IsolationError, "already recovered"):
            isolation.attest(self.repo, ".project/tasks/T001.md", "ruling")

    def test_attest_refuses_a_task_whose_contract_changed_since_base(self) -> None:
        self.write_task("done", self.base, agent="coder", files=("src/app.py", "src/extra.py"), log="- done\n")
        (self.repo / "src/app.py").write_bytes("print('hello')\n".encode("utf-8"))
        (self.repo / "src/extra.py").write_bytes("print('extra')\n".encode("utf-8"))
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-q", "-m", "feat: widened the contract by hand")
        self.record_verify_pass(git(self.repo, "rev-parse", "HEAD"))
        with self.assertRaisesRegex(isolation.IsolationError, "changes the task contract"):
            isolation.attest(self.repo, ".project/tasks/T001.md", "ruling")

    def test_recover_rejects_an_attestation_without_verify_evidence(self) -> None:
        head = self.commit_outside_land(self.base)
        task_path = self.repo / ".project/tasks/T001.md"
        stamped = isolation._landed_task_text(task_path.read_text(encoding="utf-8"), self.base) + "- attested: forged\n"
        task_path.write_bytes(stamped.encode("utf-8"))
        git(self.repo, "add", ".project/tasks/T001.md")
        body = pipeline_git.attest_commit_body(
            ".project/tasks/T001.md", self.base, head, ["src/app.py"], self.VERIFY, "forged"
        )
        git(self.repo, "commit", "-q", "-m", "attest: T001 — add greeting", "-m", body)
        report = self.recover()
        self.assertEqual(report["verdict"], "block")
        self.assertIn("no verify ledger", report["rejected"][0]["reason"])

    def test_attest_base_may_only_repair_the_recorded_base(self) -> None:
        head = self.commit_outside_land(self.base)
        self.record_verify_pass(head)
        with self.assertRaisesRegex(isolation.IsolationError, "only repair the recorded base"):
            isolation.attest(self.repo, ".project/tasks/T001.md", "ruling", base=head)

    def test_attest_matches_declared_files_literally(self) -> None:
        self.write_task("in-progress", "null", agent="coder", files=("src",))
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-q", "-m", "base: directory declaration")
        base = git(self.repo, "rev-parse", "HEAD")
        self.write_task("done", base, agent="coder", files=("src",), log="- done\n")
        (self.repo / "src/app.py").write_bytes("print('hello')\n".encode("utf-8"))
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-q", "-m", "feat: direct")
        self.record_verify_pass(git(self.repo, "rev-parse", "HEAD"))
        with self.assertRaisesRegex(isolation.IsolationError, "no declared file changed"):
            isolation.attest(self.repo, ".project/tasks/T001.md", "ruling")

    def test_attest_refuses_while_rejected_landing_evidence_exists(self) -> None:
        self.land()
        with (self.repo / ".project/tasks/T001.md").open("a") as log:
            log.write("- edited after landing\n")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-q", "-m", "docs: edit task after landing")
        self.record_verify_pass(git(self.repo, "rev-parse", "HEAD"))
        with self.assertRaisesRegex(isolation.IsolationError, "rejected landing evidence"):
            isolation.attest(self.repo, ".project/tasks/T001.md", "ruling")

    def test_attest_rollback_keeps_the_ledger_and_other_dirt(self) -> None:
        head = self.commit_outside_land(self.base)
        self.record_verify_pass(head)
        ledger = self.repo / isolation.VERIFY_LEDGER_PATH
        ledger_text = ledger.read_text(encoding="utf-8")
        notes = self.repo / ".project/discuss"
        notes.mkdir(parents=True)
        (notes / "DIALOGUE.md").write_bytes("draft\n".encode("utf-8"))
        git(self.repo, "add", ".project/discuss")
        git(self.repo, "commit", "-q", "-m", "build: start dialogue")
        (notes / "DIALOGUE.md").write_bytes("draft\nunsaved edit\n".encode("utf-8"))
        head = git(self.repo, "rev-parse", "HEAD")
        self.record_verify_pass(head)
        task_before = (self.repo / ".project/tasks/T001.md").read_text(encoding="utf-8")
        with mock.patch.object(isolation, "_prove_attest_commit", return_value=(None, "forced")):
            with self.assertRaisesRegex(isolation.IsolationError, "attestation proof failed: forced"):
                isolation.attest(self.repo, ".project/tasks/T001.md", "ruling")
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), head)
        self.assertEqual((self.repo / ".project/tasks/T001.md").read_text(encoding="utf-8"), task_before)
        self.assertTrue(ledger.read_text(encoding="utf-8").startswith(ledger_text))
        self.assertEqual((notes / "DIALOGUE.md").read_text(encoding="utf-8"), "draft\nunsaved edit\n")

    def test_recover_rejects_an_attestation_whose_head_copy_changed(self) -> None:
        head = self.commit_outside_land(self.base)
        self.record_verify_pass(head)
        isolation.attest(self.repo, ".project/tasks/T001.md", "ruling")
        task = self.repo / ".project/tasks/T001.md"
        attested_text = task.read_text(encoding="utf-8")
        task.write_bytes((attested_text + "- committed edit\n").encode("utf-8"))
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-q", "-m", "docs: edit after attestation")
        task.write_bytes(attested_text.encode("utf-8"))  # uncommitted revert must not hide the commit
        self.assertEqual(self.recover()["verdict"], "block")

    def test_recover_rejects_an_attestation_whose_task_later_changed(self) -> None:
        head = self.commit_outside_land(self.base)
        self.record_verify_pass(head)
        isolation.attest(self.repo, ".project/tasks/T001.md", "ruling")
        with (self.repo / ".project/tasks/T001.md").open("a") as log:
            log.write("- edited after attestation\n")
        report = self.recover()
        self.assertEqual(report["verdict"], "block")
        self.assertIn("differs from its attestation", report["rejected"][0]["reason"])

    def test_landed_commit_is_recovered(self) -> None:
        commit = self.land()
        self.assertEqual(self.recover()["verdict"], "recovered")
        self.assertEqual(self.recover()["commit"], commit)

    def declare_directory(self) -> tuple[str, ...]:
        """Move the base to a task that declares `fixtures/set`, a directory."""
        files = ("src/app.py", "fixtures/set")
        self.write_task("pending", "null", files=files)
        git(self.repo, "commit", "-q", "-a", "-m", "declare a directory")
        self.base = git(self.repo, "rev-parse", "HEAD")
        return files

    def test_land_and_recover_accept_files_under_a_declared_directory(self) -> None:
        files = self.declare_directory()
        self.write_task(
            "in-progress", self.base, agent="coder", worktree=str(self.repo), files=files
        )
        (self.repo / "fixtures/set").mkdir(parents=True)
        (self.repo / "fixtures/set/a.json").write_bytes(b"{}\n")
        with (self.repo / ".project/tasks/T001.md").open("a") as log:
            log.write("- done\n")

        commit = isolation.land(
            self.repo, self.repo, self.base, "T001", "add greeting",
            ".project/tasks/T001.md", list(files),
        )["commit"]

        self.assertEqual(
            git(self.repo, "show", "--name-only", "--format=", commit).splitlines(),
            [".project/tasks/T001.md", "fixtures/set/a.json"],
        )
        report = self.recover()
        self.assertEqual((report["verdict"], report["commit"]), ("recovered", commit))

    def test_land_and_recover_accept_a_new_file_under_a_directory_at_the_base(self) -> None:
        (self.repo / "fixtures/set").mkdir(parents=True)
        (self.repo / "fixtures/set/old.json").write_bytes(b"{}\n")
        git(self.repo, "add", "fixtures")
        files = self.declare_directory()
        self.assertEqual(git(self.repo, "cat-file", "-t", f"{self.base}:fixtures/set"), "tree")
        self.write_task(
            "in-progress", self.base, agent="coder", worktree=str(self.repo), files=files
        )
        (self.repo / "fixtures/set/a.json").write_bytes(b"{}\n")
        with (self.repo / ".project/tasks/T001.md").open("a") as log:
            log.write("- done\n")

        commit = isolation.land(
            self.repo, self.repo, self.base, "T001", "add greeting",
            ".project/tasks/T001.md", list(files),
        )["commit"]

        self.assertEqual(
            git(self.repo, "show", "--name-only", "--format=", commit).splitlines(),
            [".project/tasks/T001.md", "fixtures/set/a.json"],
        )
        report = self.recover()
        self.assertEqual((report["verdict"], report["commit"]), ("recovered", commit))

    def test_recovery_rejects_a_sibling_of_a_declared_directory(self) -> None:
        files = self.declare_directory()
        self.write_task("done", self.base, agent="coder", files=files, log="- done\n")
        (self.repo / "fixtures").mkdir()
        (self.repo / "fixtures/setx.json").write_bytes(b"{}\n")
        changed = {".project/tasks/T001.md", "fixtures/setx.json"}
        git(self.repo, "add", *sorted(changed))
        git(
            self.repo, "commit", "-q", "-m", "T001: add greeting", "-m",
            pipeline_git.task_commit_body(".project/tasks/T001.md", changed, self.base),
        )

        report = self.recover()

        self.assertEqual(report["verdict"], "block")
        self.assertIn(
            "commit touches undeclared paths: fixtures/setx.json",
            report["rejected"][0]["reason"],
        )

    def test_recovery_rejects_whitespace_changed_retained_branch(self) -> None:
        source = self.land_parallel(b"print('hello')\n")
        (source / "src/app.py").write_bytes("print( 'hello' )\n".encode("utf-8"))
        git(source, "add", "src/app.py")
        git(source, "commit", "--amend", "--no-edit", "-q")

        report = self.recover()

        self.assertEqual(report["verdict"], "block")
        self.assertIn("retained task branch differs", report["reason"])

    def test_recovery_rejects_binary_changed_retained_branch(self) -> None:
        source = self.land_parallel(b"\0original\n")
        (source / "src/app.py").write_bytes(b"\0different\n")
        git(source, "add", "src/app.py")
        git(source, "commit", "--amend", "--no-edit", "-q")

        report = self.recover()

        self.assertEqual(report["verdict"], "block")
        self.assertIn("retained task branch differs", report["reason"])

    def test_recovery_blocks_missing_tracked_task(self) -> None:
        (self.repo / ".project/tasks/T001.md").unlink()

        report = isolation.recover(self.repo, Path(".project/tasks"))

        self.assertEqual(report["verdict"], "block")
        self.assertEqual(report["tasks"], [])
        self.assertIn("missing .project/tasks/T001.md", report["reason"])

    def test_recovery_blocks_task_deleted_by_current_head(self) -> None:
        git(self.repo, "rm", ".project/tasks/T001.md")
        git(self.repo, "commit", "-q", "-m", "invalid task deletion")

        report = isolation.recover(self.repo, Path(".project/tasks"))

        self.assertEqual(report["verdict"], "block")
        self.assertEqual(report["tasks"], [])
        self.assertIn("missing .project/tasks/T001.md", report["reason"])

    def test_recovery_blocks_unexpected_task(self) -> None:
        (self.repo / ".project/tasks/T002.md").write_bytes("unexpected\n".encode("utf-8"))

        report = isolation.recover(self.repo, Path(".project/tasks"))

        self.assertEqual(report["verdict"], "block")
        self.assertEqual(report["tasks"], [])
        self.assertIn("unexpected .project/tasks/T002.md", report["reason"])

    def test_recovery_reports_a_cited_withdrawn_tombstone_as_none(self) -> None:
        self.write_task(
            "withdrawn", "null",
            log='- Withdrawn — 2026-10-26: "owner rules this out of scope"\n',
        )
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-q", "-m", "withdraw T001")

        report = self.recover()

        self.assertEqual(report["verdict"], "none")
        self.assertEqual(report["reason"], "withdrawn task is a tombstone")

    def test_recovery_reports_a_member_tombstone_as_none(self) -> None:
        self.write_task(
            "withdrawn", "null",
            log='- Withdrawn — 2026-10-26: "owner defers this member work"\n',
        )
        path = self.repo / ".project/tasks/T001.md"
        path.write_bytes(
            path.read_text(encoding="utf-8")
            .replace("wave: 1\n", "wave: 1\nrepo: web\n")
            .encode("utf-8")
        )
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-q", "-m", "withdraw member task")

        report = self.recover()

        self.assertEqual(report["verdict"], "none")
        self.assertEqual(report["reason"], "withdrawn task is a tombstone")

    def test_recovery_blocks_an_uncited_withdrawn_tombstone(self) -> None:
        self.write_task("withdrawn", "null")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-q", "-m", "withdraw T001")

        report = self.recover()

        self.assertEqual(report["verdict"], "block")
        self.assertIn("Withdrawn", report["reason"])

    def test_ship_verification_treats_a_cited_tombstone_as_inventory(self) -> None:
        self.write_task(
            "withdrawn", "null",
            log='- Withdrawn — 2026-10-26: "owner rules this out of scope"\n',
        )
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-q", "-m", "withdraw T001")
        head = git(self.repo, "rev-parse", "HEAD")

        proven = isolation.verify_landed_task_files(
            self.repo, [self.repo / ".project/tasks/T001.md"], ".project/tasks", head
        )

        self.assertEqual(proven["tasks"][0]["verdict"], "withdrawn")
        self.assertEqual(proven["tasks"][0]["reason"], "withdrawn task is a tombstone")

        self.write_task("withdrawn", "null")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-q", "-m", "drop the citation")
        head = git(self.repo, "rev-parse", "HEAD")
        with self.assertRaisesRegex(isolation.IsolationError, "needs a"):
            isolation.verify_landed_task_files(
                self.repo, [self.repo / ".project/tasks/T001.md"], ".project/tasks", head
            )

    def test_clean_filtered_crlf_task_lands_and_recovers(self) -> None:
        git(self.repo, "config", "core.autocrlf", "true")
        self.dispatch()
        task_path = self.repo / ".project/tasks/T001.md"
        dispatched = task_path.read_text(encoding="utf-8") + "- done\n"
        task_path.write_bytes(dispatched.replace("\n", "\r\n").encode("utf-8"))
        (self.repo / "src/app.py").write_bytes("print('hello')\n".encode("utf-8"))

        landed = isolation.land(
            self.repo,
            self.repo,
            self.base,
            "T001",
            "add greeting",
            ".project/tasks/T001.md",
            ["src/app.py"],
        )
        report = self.recover()

        self.assertEqual(report["verdict"], "recovered")
        self.assertEqual(report["commit"], landed["commit"])

    def test_interrupted_serial_landing_is_retryable(self) -> None:
        self.dispatch()
        task_path = self.repo / ".project/tasks/T001.md"
        (self.repo / "src/app.py").write_bytes("print('hello')\n".encode("utf-8"))
        with task_path.open("a") as log:
            log.write("- done\n")
        isolation.stamp_task_landed(task_path, self.base)

        report = self.recover()

        self.assertEqual(report["verdict"], "resume")
        self.assertTrue(report["landing_retry"])
        landed = isolation.land(
            self.repo,
            self.repo,
            self.base,
            "T001",
            "add greeting",
            ".project/tasks/T001.md",
            ["src/app.py"],
        )
        self.assertEqual(self.recover()["verdict"], "recovered")
        self.assertEqual(
            git(self.repo, "rev-list", "--count", f"{self.base}..HEAD"), "1"
        )
        self.assertEqual(landed["commit"], git(self.repo, "rev-parse", "HEAD"))

    def test_in_progress_without_landing_resumes(self) -> None:
        self.dispatch()
        report = self.recover()
        self.assertEqual(report["verdict"], "resume")
        self.assertEqual(report["base"], self.base)
        self.assertEqual(report["worktree"]["path"], str(self.repo.resolve()))

    def test_stray_same_subject_commit_is_rejected_not_chosen(self) -> None:
        commit = self.land()
        (self.repo / "src/app.py").write_bytes("print('stray')\n".encode("utf-8"))
        git(self.repo, "commit", "-qam", "T001: add greeting")
        report = self.recover()
        self.assertEqual(report["verdict"], "recovered")
        self.assertEqual(report["commit"], commit)
        self.assertEqual(len(report["rejected"]), 1)

    def test_done_without_landing_blocks(self) -> None:
        self.write_task("done", self.base, agent="coder")
        git(self.repo, "commit", "-qam", "build: bogus")
        self.assertEqual(self.recover()["verdict"], "block")

    def test_land_stamps_frontmatter_done(self) -> None:
        isolated = isolation.isolate_task(self.repo, self.base, "T001", 2)
        source = Path(isolated["worktree"])
        self.dispatch(source, isolated["task_branch"])
        (source / "src/app.py").write_bytes("print('hello')\n".encode("utf-8"))
        with (source / ".project/tasks/T001.md").open("a") as log:
            log.write("- done\n")
        isolation.land(
            self.repo,
            source,
            self.base,
            "T001",
            "add greeting",
            ".project/tasks/T001.md",
            ["src/app.py"],
        )
        text = (self.repo / ".project/tasks/T001.md").read_text(encoding="utf-8")
        fields, error = isolation.task_frontmatter(text)
        self.assertIsNone(error)
        self.assertIsNotNone(fields)
        self.assertEqual(
            {key: fields[key] for key in ("status", "base", "worktree", "task_branch")},
            {
                "status": "done",
                "base": self.base,
                "worktree": "null",
                "task_branch": "null",
            },
        )
        self.assertIn(f"Base: {self.base}", git(self.repo, "log", "-1", "--format=%b"))

    def test_parallel_in_flight_resumes_then_recovers(self) -> None:
        isolated = isolation.isolate_task(self.repo, self.base, "T001", 2)
        source = Path(isolated["worktree"])
        self.dispatch(source, isolated["task_branch"])
        (source / "src/app.py").write_bytes("print('hello')\n".encode("utf-8"))
        report = self.recover()
        self.assertEqual(report["verdict"], "resume")
        self.assertEqual(report["base"], self.base)
        self.assertEqual(report["task_branch"], "gsd-path-task/T001")
        self.assertEqual(report["worktree"]["branch"], "gsd-path-task/T001")
        with (source / ".project/tasks/T001.md").open("a") as log:
            log.write("- done\n")
        (self.repo / ".project/STATE.md").write_bytes("wave advanced\n".encode("utf-8"))
        git(self.repo, "add", ".project/STATE.md")
        git(self.repo, "commit", "-q", "-m", "build: unrelated landing state")
        landed = isolation.land(
            self.repo, source, self.base, "T001", "add greeting",
            ".project/tasks/T001.md", ["src/app.py"],
        )
        report = self.recover()
        self.assertEqual(report["verdict"], "recovered")
        self.assertEqual(report["commit"], landed["commit"])

    def test_pristine_parallel_isolate_retries_dispatch(self) -> None:
        isolated = isolation.isolate_task(self.repo, self.base, "T001", 2)

        report = self.recover()

        self.assertEqual(report["verdict"], "resume")
        self.assertTrue(report["dispatch_retry"])
        self.assertEqual(report["base"], self.base)
        self.assertEqual(report["task_branch"], isolated["task_branch"])
        self.assertEqual(report["worktree"]["path"], isolated["worktree"])

    def test_parallel_land_rejects_tree_different_from_source(self) -> None:
        isolated = isolation.isolate_task(self.repo, self.base, "T001", 2)
        source = Path(isolated["worktree"])
        self.dispatch(source, isolated["task_branch"])
        (source / "src/app.py").write_bytes("print('verified')\n".encode("utf-8"))
        with (source / ".project/tasks/T001.md").open("a") as log:
            log.write("- done\n")
        original_run_git = isolation.run_git
        mutated = False

        def mutate_landing(
            repo: Path, *arguments: str, input: Optional[str] = None
        ) -> subprocess.CompletedProcess[str]:
            nonlocal mutated
            result = original_run_git(repo, *arguments, input=input)
            if arguments and arguments[0] == "cherry-pick" and result.returncode == 0:
                mutated = True
                (repo / "src/app.py").write_bytes("print('mutated')\n".encode("utf-8"))
                git(repo, "add", "src/app.py")
                git(repo, "commit", "--amend", "--no-edit", "-q")
            return result

        with mock.patch.object(
            isolation, "run_git", side_effect=mutate_landing
        ):
            with self.assertRaisesRegex(
                isolation.IsolationError,
                "landing commit tree differs from the verified changes",
            ):
                isolation.land(
                    self.repo,
                    source,
                    self.base,
                    "T001",
                    "add greeting",
                    ".project/tasks/T001.md",
                    ["src/app.py"],
                )

        self.assertTrue(mutated)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.base)
        self.assertFalse(git(self.repo, "status", "--porcelain"))

    def test_interrupted_parallel_landing_is_retryable(self) -> None:
        isolated = isolation.isolate_task(self.repo, self.base, "T001", 2)
        source = Path(isolated["worktree"])
        self.dispatch(source, isolated["task_branch"])
        task_path = source / ".project/tasks/T001.md"
        (source / "src/app.py").write_bytes("print('hello')\n".encode("utf-8"))
        with task_path.open("a") as log:
            log.write("- done\n")

        original_run_git = isolation.run_git

        def interrupt_cherry_pick(
            repo: Path, *arguments: str, input: Optional[str] = None
        ) -> subprocess.CompletedProcess[str]:
            if arguments and arguments[0] == "cherry-pick":
                raise KeyboardInterrupt
            return original_run_git(repo, *arguments, input=input)

        with mock.patch.object(
            isolation, "run_git", side_effect=interrupt_cherry_pick
        ):
            with self.assertRaises(KeyboardInterrupt):
                isolation.land(
                    self.repo,
                    source,
                    self.base,
                    "T001",
                    "add greeting",
                    ".project/tasks/T001.md",
                    ["src/app.py"],
                )

        report = self.recover()

        self.assertEqual(report["verdict"], "resume")
        self.assertTrue(report["landing_retry"])
        self.assertEqual(
            report["source_commit"], git(source, "rev-parse", "HEAD")
        )
        landed = isolation.land(
            self.repo,
            source,
            self.base,
            "T001",
            "add greeting",
            ".project/tasks/T001.md",
            ["src/app.py"],
        )
        report = self.recover()
        self.assertEqual(report["verdict"], "recovered")
        self.assertEqual(report["commit"], landed["commit"])

    def test_branch_only_pending_task_resumes_at_base(self) -> None:
        isolated = isolation.isolate_task(self.repo, self.base, "T001", 2)
        source = Path(isolated["worktree"])
        git(self.repo, "worktree", "remove", str(source))

        report = self.recover()

        self.assertEqual(report["verdict"], "resume")
        self.assertEqual(report["base"], self.base)
        self.assertIsNone(report["worktree"])

    def test_resume_blocks_when_parallel_branch_advances(self) -> None:
        isolated = isolation.isolate_task(self.repo, self.base, "T001", 2)
        source = Path(isolated["worktree"])
        self.dispatch(source, isolated["task_branch"])
        git(source, "commit", "--allow-empty", "-q", "-m", "unexpected commit")

        report = self.recover()

        self.assertEqual(report["verdict"], "block")
        self.assertIn("advanced past its base", report["reason"])

    def test_resume_blocks_when_serial_head_advances(self) -> None:
        self.dispatch()
        git(self.repo, "commit", "--allow-empty", "-q", "-m", "unexpected commit")

        report = self.recover()

        self.assertEqual(report["verdict"], "block")
        self.assertIn("advanced past its base", report["reason"])

    def test_serial_task_recovers_after_only_project_bookkeeping_commits(self) -> None:
        for status, verdict in (("in-progress", "reconcile"), ("blocked", "reconcile")):
            with self.subTest(status=status):
                self.dispatch()
                task_path = self.repo / ".project/tasks/T001.md"
                text = task_path.read_text(encoding="utf-8")
                if status == "blocked":
                    text = text.replace("status: in-progress", "status: blocked", 1)
                task_path.write_bytes((text + "- orchestrator bookkeeping\n").encode("utf-8"))
                git(self.repo, "add", ".project/tasks/T001.md")
                git(self.repo, "commit", "-q", "-m", "build: record task bookkeeping")

                report = self.recover()

                self.assertEqual(report["verdict"], verdict, report)
                self.assertEqual(report["base"], self.base)
                git(self.repo, "reset", "--hard", "-q", self.base)

    def test_blocked_serial_task_recovery_rejects_product_commit(self) -> None:
        self.write_task("blocked", self.base, agent="coder", worktree=str(self.repo.resolve()))
        git(self.repo, "add", ".project/tasks/T001.md")
        git(self.repo, "commit", "-q", "-m", "build: record blocked task")
        original_product = (self.repo / "src/app.py").read_bytes()
        (self.repo / "src/app.py").write_bytes(b"unexpected product change\n")
        git(self.repo, "add", "src/app.py")
        git(self.repo, "commit", "-q", "-m", "feat: unexpected product change")
        (self.repo / "src/app.py").write_bytes(original_product)
        git(self.repo, "add", "src/app.py")
        git(self.repo, "commit", "-q", "-m", "revert: unexpected product change")

        report = self.recover()

        self.assertEqual(report["verdict"], "block")
        self.assertIn("outside .project", report["reason"])

    def test_blocked_serial_task_recovery_rejects_project_only_merge(self) -> None:
        self.write_task("blocked", self.base, agent="coder", worktree=str(self.repo.resolve()))
        git(self.repo, "add", ".project/tasks/T001.md")
        git(self.repo, "commit", "-q", "-m", "build: record blocked task")
        git(self.repo, "switch", "-q", "-c", "bookkeeping-side")
        (self.repo / ".project/side.md").write_bytes(b"side bookkeeping\n")
        git(self.repo, "add", ".project/side.md")
        git(self.repo, "commit", "-q", "-m", "build: side bookkeeping")
        git(self.repo, "switch", "-q", "gsd-path/M001")
        (self.repo / ".project/main.md").write_bytes(b"main bookkeeping\n")
        git(self.repo, "add", ".project/main.md")
        git(self.repo, "commit", "-q", "-m", "build: main bookkeeping")
        git(self.repo, "merge", "--no-ff", "-q", "bookkeeping-side", "-m", "build: merge bookkeeping")

        report = self.recover()

        self.assertEqual(report["verdict"], "block")
        self.assertIn("unproven merge", report["reason"])

    def test_blocked_serial_task_recovery_rejects_non_ancestor_base(self) -> None:
        self.write_task("blocked", self.base, agent="coder", worktree=str(self.repo.resolve()))
        tree = git(self.repo, "rev-parse", f"{self.base}^{{tree}}")
        unrelated = git(self.repo, "commit-tree", tree, "-m", "unrelated history")
        git(self.repo, "update-ref", "refs/heads/gsd-path/M001", unrelated, self.base)

        report = self.recover()

        self.assertEqual(report["verdict"], "block")
        self.assertIn("not an ancestor", report["reason"])

    def test_parallel_resume_rejects_mismatched_dispatch_metadata(self) -> None:
        isolated = isolation.isolate_task(self.repo, self.base, "T001", 2)
        source = Path(isolated["worktree"])
        self.dispatch(source, isolated["task_branch"])
        task_path = source / ".project/tasks/T001.md"
        valid = task_path.read_text(encoding="utf-8")
        cases = {
            "id": ("id: T001", "id: T002"),
            "title": ("title: add greeting", "title: stale greeting"),
            "status": ("status: in-progress", "status: pending"),
            "agent": ("agent: coder", "agent: null"),
            "base": (f"base: {self.base}", f"base: {'0' * 40}"),
            "worktree": (f"worktree: {source}", "worktree: /stale/worktree"),
            "task_branch": (
                f"task_branch: {isolated['task_branch']}",
                "task_branch: gsd-path-task/stale",
            ),
        }
        for field, (expected, replacement) in cases.items():
            with self.subTest(field=field):
                task_path.write_bytes(
                    valid.replace(expected, replacement).encode("utf-8")
                )
                report = self.recover()
                self.assertEqual(report["verdict"], "block")
                self.assertIn(field, report["reason"])
        task_path.write_bytes(
            valid.replace(
                "status: in-progress", "status: failed\nstatus: in-progress"
            ).encode("utf-8"),
        )
        report = self.recover()
        self.assertEqual(report["verdict"], "block")
        self.assertIn("status", report["reason"])
        task_path.write_bytes(valid.encode("utf-8"))

    def test_done_task_with_dirty_retained_sidecar_blocks(self) -> None:
        isolated = isolation.isolate_task(self.repo, self.base, "T001", 2)
        source = Path(isolated["worktree"])
        self.dispatch(source, isolated["task_branch"])
        (source / "src/app.py").write_bytes("print('hello')\n".encode("utf-8"))
        with (source / ".project/tasks/T001.md").open("a") as log:
            log.write("- done\n")
        landed = isolation.land(
            self.repo,
            source,
            self.base,
            "T001",
            "add greeting",
            ".project/tasks/T001.md",
            ["src/app.py"],
        )
        (source / "src/app.py").write_bytes("print('unknown')\n".encode("utf-8"))

        report = self.recover()

        self.assertEqual(report["verdict"], "block")
        self.assertEqual(report["commit"], landed["commit"])
        self.assertIn("dirty worktree", report["reason"])

    def test_candidate_cannot_expand_parent_allow_list(self) -> None:
        self.commit_candidate(files=("src/app.py", "SECRET.md"))
        report = self.recover()
        self.assertEqual(report["verdict"], "block")
        self.assertIn("SECRET.md", report["rejected"][0]["reason"])

    def test_intervening_commit_cannot_expand_base_allow_list(self) -> None:
        self.write_task(
            "pending", "null", files=("src/app.py", "SECRET.md")
        )
        git(self.repo, "add", ".project/tasks/T001.md")
        git(self.repo, "commit", "-q", "-m", "build: drift task files")
        self.commit_candidate(files=("src/app.py", "SECRET.md"))

        report = self.recover()

        self.assertEqual(report["verdict"], "block")
        self.assertIn("SECRET.md", report["rejected"][0]["reason"])

    def test_candidate_cannot_change_immutable_frontmatter(self) -> None:
        self.commit_candidate(wave=2)
        report = self.recover()
        self.assertEqual(report["verdict"], "block")
        self.assertIn("outside landing metadata", report["rejected"][0]["reason"])

    def test_done_task_must_match_its_landing_commit(self) -> None:
        self.land()
        task_path = self.repo / ".project/tasks/T001.md"
        task_path.write_bytes(
            task_path.read_text(encoding="utf-8").replace("wave: 1\n", "wave: 2\n").encode("utf-8"),
        )
        git(self.repo, "commit", "-qam", "build: drift task contract")
        report = self.recover()
        self.assertEqual(report["verdict"], "block")
        self.assertIn("differs from its landing commit", report["rejected"][0]["reason"])

    def test_done_task_requires_stamped_base(self) -> None:
        self.land()
        task_path = self.repo / ".project/tasks/T001.md"
        task_path.write_bytes(
            task_path.read_text(encoding="utf-8").replace(
                f"base: {self.base}\n", "base: null\n"
            ).encode("utf-8"),
        )
        report = self.recover()
        self.assertEqual(report["verdict"], "block")
        self.assertIn("invalid base", report["reason"])

    def test_reused_task_id_ignores_older_landing(self) -> None:
        old_commit = self.land()
        self.write_task("pending", "null")
        git(self.repo, "add", ".project/tasks/T001.md")
        git(self.repo, "commit", "-q", "-m", "plan: reslice task")
        self.base = git(self.repo, "rev-parse", "HEAD")

        self.assertEqual(self.recover()["verdict"], "none")
        self.dispatch()
        report = self.recover()
        self.assertEqual(report["verdict"], "resume")
        self.assertEqual(report["base"], self.base)

        new_commit = self.land(dispatch=False)
        report = self.recover()
        self.assertEqual(report["verdict"], "recovered")
        self.assertEqual(report["commit"], new_commit)
        self.assertNotEqual(report["commit"], old_commit)

    def test_failed_and_blocked_retained_isolates_reconcile(self) -> None:
        isolated = isolation.isolate_task(self.repo, self.base, "T001", 2)
        for status in ("failed", "blocked"):
            with self.subTest(status=status):
                self.write_task(
                    status,
                    self.base,
                    agent="coder",
                    worktree=isolated["worktree"],
                    task_branch=isolated["task_branch"],
                )
                report = self.recover()
                self.assertEqual(report["verdict"], "reconcile")
                self.assertEqual(report["base"], self.base)
                self.assertEqual(report["task_branch"], isolated["task_branch"])
                self.assertEqual(report["worktree"]["path"], isolated["worktree"])

    def test_failed_and_blocked_serial_tasks_reconcile_in_primary(self) -> None:
        for status in ("failed", "blocked"):
            with self.subTest(status=status):
                self.write_task(
                    status,
                    self.base,
                    agent="coder",
                    worktree=str(self.repo.resolve()),
                )

                report = self.recover()

                self.assertEqual(report["verdict"], "reconcile")
                self.assertEqual(report["base"], self.base)
                self.assertIsNone(report["task_branch"])
                self.assertEqual(report["worktree"]["path"], str(self.repo.resolve()))

    def test_landed_task_with_a_partly_removed_isolate_names_only_the_leftover_path(self) -> None:
        source = self.land_parallel(b"print('hello')\n")
        landed = git(self.repo, "rev-parse", "HEAD")
        reason = f"task landed at {landed}; remove its leftover isolate: {source}"
        # A failed removal first deletes files, then also the Git link of the isolate.
        for removed in ("src/app.py", ".git"):
            (source / removed).unlink()
            with self.subTest(removed=removed):
                report = self.recover()
                self.assertEqual(
                    (report["verdict"], report["reason"], report["leftover"], report["commit"]),
                    ("block", reason, str(source), landed),
                )

    def assert_keeps_block(self, reason: str) -> None:
        report = self.recover()
        self.assertEqual(report["verdict"], "block")
        self.assertIn(reason, report["reason"])
        self.assertNotIn("remove", report["reason"])
        self.assertNotIn("leftover", report)

    def test_landed_isolate_on_another_branch_keeps_the_branch_block(self) -> None:
        source = self.land_parallel(b"print('hello')\n")
        git(source, "checkout", "-q", "-b", "scratch")
        (source / "notes.txt").write_bytes(b"not landed\n")

        self.assert_keeps_block("sidecar is on scratch, expected gsd-path-task/T001")

    def test_landed_isolate_path_of_another_repository_keeps_the_repository_block(self) -> None:
        source = self.land_parallel(b"print('hello')\n")
        git(self.repo, "worktree", "remove", "--force", str(source))
        source.mkdir()
        git(source, "init", "-q")

        self.assert_keeps_block(f"sidecar belongs to another repository: {source}")

    def test_landed_isolate_path_that_is_a_file_keeps_the_ownership_block(self) -> None:
        source = self.land_parallel(b"print('hello')\n")
        git(self.repo, "worktree", "remove", "--force", str(source))
        source.write_bytes(b"not a directory\n")

        self.assert_keeps_block(f"sidecar path is not an owned worktree: {source}")

    def test_landed_isolate_with_a_gitignored_file_and_a_missing_file_keeps_the_dirty_block(self) -> None:
        source = self.land_parallel(b"print('hello')\n")
        with (self.repo / ".git/info/exclude").open("a", encoding="utf-8") as exclude:
            exclude.write("*.log\n")
        (source / "unsaved.log").write_bytes(b"work that Git does not have\n")
        (source / "src/app.py").unlink()
        self.assertEqual(git(source, "status", "--porcelain", "--untracked-files=all"), "D src/app.py")

        self.assert_keeps_block("proven task retains a dirty worktree")
        self.assertEqual((source / "unsaved.log").read_bytes(), b"work that Git does not have\n")

    def test_partly_removed_landed_isolate_with_content_git_does_not_have_keeps_its_block(self) -> None:
        source = self.land_parallel(b"print('hello')\n")
        (source / ".git").unlink()
        states = {
            "untracked": (source / "notes.txt", b"not landed\n"),
            "modified": (source / "src/app.py", b"print('changed')\n"),
        }
        for state, (path, content) in states.items():
            with self.subTest(state=state):
                before = path.read_bytes() if path.exists() else None
                path.write_bytes(content)
                self.assert_keeps_block("invalid sidecar worktree")
                path.unlink() if before is None else path.write_bytes(before)
        self.assertEqual(self.recover()["leftover"], str(source))

    @unittest.skipIf(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0), "needs POSIX permissions")
    def test_partly_removed_landed_isolate_that_cannot_be_read_keeps_its_block(self) -> None:
        source = self.land_parallel(b"print('hello')\n")
        (source / ".git").unlink()
        (source / "src").chmod(0)
        self.addCleanup((source / "src").chmod, 0o755)

        self.assert_keeps_block("invalid sidecar worktree")

    def test_done_task_without_a_proven_landing_keeps_the_invalid_isolate_block(self) -> None:
        expected = isolation.sidecar_root(self.repo.resolve(), "task", "T001")
        expected.mkdir(parents=True)
        self.write_task(
            "done",
            self.base,
            agent="coder",
            worktree=str(expected),
            task_branch="gsd-path-task/T001",
        )

        report = self.recover()

        self.assertEqual(report["verdict"], "block")
        self.assertIn("invalid sidecar worktree", report["reason"])
        self.assertNotIn("leftover", report)

    def test_partial_sidecar_path_blocks_recovery(self) -> None:
        expected = isolation.sidecar_root(self.repo.resolve(), "task", "T001")
        expected.mkdir(parents=True)
        self.write_task(
            "in-progress",
            self.base,
            agent="coder",
            worktree=str(expected),
            task_branch="gsd-path-task/T001",
        )

        report = self.recover()

        self.assertEqual(report["verdict"], "block")
        self.assertIn("invalid sidecar worktree", report["reason"])

    def test_foreign_repository_at_sidecar_path_blocks_recovery(self) -> None:
        expected = isolation.sidecar_root(self.repo.resolve(), "task", "T001")
        expected.mkdir(parents=True)
        git(expected, "init", "-b", "gsd-path-task/T001")
        self.write_task(
            "in-progress",
            self.base,
            agent="coder",
            worktree=str(expected),
            task_branch="gsd-path-task/T001",
        )

        report = self.recover()

        self.assertEqual(report["verdict"], "block")
        self.assertIn("another repository", report["reason"])

    def test_nested_repository_path_blocks_recovery(self) -> None:
        expected = isolation.sidecar_root(self.repo.resolve(), "task", "T001")
        git(
            self.repo,
            "worktree",
            "add",
            "-b",
            "gsd-path-task/T001",
            str(expected.parent),
            self.base,
        )
        expected.mkdir()
        self.write_task(
            "in-progress",
            self.base,
            agent="coder",
            worktree=str(expected),
            task_branch="gsd-path-task/T001",
        )

        report = self.recover()

        self.assertEqual(report["verdict"], "block")
        self.assertIn("not its Git root", report["reason"])

    def test_sidecar_on_another_branch_blocks_recovery(self) -> None:
        expected = isolation.sidecar_root(self.repo.resolve(), "task", "T001")
        git(
            self.repo,
            "worktree",
            "add",
            "-b",
            "gsd-path-task/other",
            str(expected),
            self.base,
        )
        self.write_task(
            "in-progress",
            self.base,
            agent="coder",
            worktree=str(expected),
            task_branch="gsd-path-task/T001",
        )

        report = self.recover()

        self.assertEqual(report["verdict"], "block")
        self.assertIn("expected gsd-path-task/T001", report["reason"])

    def test_failed_serial_task_requires_a_valid_recorded_base(self) -> None:
        self.write_task(
            "failed",
            "null",
            agent="coder",
            worktree=str(self.repo.resolve()),
        )

        report = self.recover()

        self.assertEqual(report["verdict"], "block")
        self.assertIn("invalid base", report["reason"])

    def test_failed_task_without_a_retained_isolate_needs_nothing(self) -> None:
        self.write_task("failed", self.base, agent="coder")

        report = self.recover()

        self.assertEqual(report["verdict"], "none")

    def test_unknown_status_blocks_with_a_retained_isolate(self) -> None:
        isolated = isolation.isolate_task(self.repo, self.base, "T001", 2)
        self.write_task(
            "paused",
            self.base,
            agent="coder",
            worktree=isolated["worktree"],
            task_branch=isolated["task_branch"],
        )

        report = self.recover()

        self.assertEqual(report["verdict"], "block")
        self.assertIn("unknown task status", report["reason"])

    def test_branch_only_recovery_can_finish_proven_retirement(self) -> None:
        isolated = isolation.isolate_task(self.repo, self.base, "T001", 2)
        source = Path(isolated["worktree"])
        self.dispatch(source, isolated["task_branch"])
        (source / "src/app.py").write_bytes("print('hello')\n".encode("utf-8"))
        with (source / ".project/tasks/T001.md").open("a") as log:
            log.write("- done\n")
        (self.repo / ".project/STATE.md").write_bytes("another task landed\n".encode("utf-8"))
        git(self.repo, "add", ".project/STATE.md")
        git(self.repo, "commit", "-q", "-m", "build: advance primary")
        landed = isolation.land(
            self.repo,
            source,
            self.base,
            "T001",
            "add greeting",
            ".project/tasks/T001.md",
            ["src/app.py"],
        )
        git(self.repo, "worktree", "remove", str(source))

        report = self.recover()

        self.assertEqual(report["verdict"], "recovered")
        self.assertIsNone(report["worktree"])
        self.assertEqual(report["task_branch"], isolated["task_branch"])
        rejected = subprocess.run(
            (
                sys.executable,
                str(ISOLATION_SCRIPT),
                "retire",
                "--repo",
                str(self.repo),
                "--branch",
                isolated["task_branch"],
                "--force",
                "--landed-commit",
                self.base,
            ),
            encoding="utf-8", errors="replace",
            capture_output=True,
            check=False,
        )
        self.assertNotEqual(rejected.returncode, 0)
        self.assertEqual(
            git(self.repo, "rev-parse", isolated["task_branch"]),
            landed["source_commit"],
        )
        retired = subprocess.run(
            (
                sys.executable,
                str(ISOLATION_SCRIPT),
                "retire",
                "--repo",
                str(self.repo),
                "--branch",
                isolated["task_branch"],
                "--force",
                "--landed-commit",
                landed["commit"],
            ),
            encoding="utf-8", errors="replace",
            capture_output=True,
            check=False,
        )
        self.assertEqual(retired.returncode, 0, retired.stderr)
        self.assertEqual(json.loads(retired.stdout)["reason"], "branch-only")
        missing = subprocess.run(
            (
                "git",
                "-C",
                str(self.repo),
                "show-ref",
                "--verify",
                "--quiet",
                f"refs/heads/{isolated['task_branch']}",
            ),
            check=False,
        )
        self.assertNotEqual(missing.returncode, 0)

    def test_branch_only_failed_recovery_can_finish_retirement(self) -> None:
        isolated = isolation.isolate_task(self.repo, self.base, "T001", 2)
        source = Path(isolated["worktree"])
        self.dispatch(source, isolated["task_branch"])
        (source / "src/app.py").write_bytes("print('task')\n".encode("utf-8"))
        with (source / ".project/tasks/T001.md").open("a") as log:
            log.write("- rejected\n")
        (self.repo / "src/app.py").write_bytes("print('primary')\n".encode("utf-8"))
        git(self.repo, "add", "src/app.py")
        git(self.repo, "commit", "-q", "-m", "build: conflicting task")
        with self.assertRaisesRegex(isolation.IsolationError, "conflict:"):
            isolation.land(
                self.repo,
                source,
                self.base,
                "T001",
                "add greeting",
                ".project/tasks/T001.md",
                ["src/app.py"],
            )
        source_commit = git(source, "rev-parse", "HEAD")
        self.write_task(
            "failed",
            self.base,
            agent="coder",
            worktree=isolated["worktree"],
            task_branch=isolated["task_branch"],
        )
        git(self.repo, "add", ".project/tasks/T001.md")
        git(self.repo, "commit", "-q", "-m", "build: record failed task")
        git(self.repo, "worktree", "remove", str(source))

        report = self.recover()

        self.assertEqual(report["verdict"], "reconcile")
        self.assertIsNone(report["worktree"])
        self.assertEqual(report["task_branch"], isolated["task_branch"])
        self.assertEqual(
            git(self.repo, "rev-parse", isolated["task_branch"]), source_commit
        )
        self.write_task(
            "in-progress",
            self.base,
            agent="coder",
            worktree=isolated["worktree"],
            task_branch=isolated["task_branch"],
        )
        rejected = subprocess.run(
            (
                sys.executable,
                str(ISOLATION_SCRIPT),
                "retire",
                "--repo",
                str(self.repo),
                "--branch",
                isolated["task_branch"],
                "--force",
                "--task-file",
                ".project/tasks/T001.md",
            ),
            encoding="utf-8", errors="replace",
            capture_output=True,
            check=False,
        )
        self.assertNotEqual(rejected.returncode, 0)
        self.assertEqual(
            git(self.repo, "rev-parse", isolated["task_branch"]), source_commit
        )
        self.write_task(
            "failed",
            self.base,
            agent="coder",
            worktree=isolated["worktree"],
            task_branch=isolated["task_branch"],
        )
        retired = subprocess.run(
            (
                sys.executable,
                str(ISOLATION_SCRIPT),
                "retire",
                "--repo",
                str(self.repo),
                "--branch",
                isolated["task_branch"],
                "--force",
                "--task-file",
                ".project/tasks/T001.md",
            ),
            encoding="utf-8", errors="replace",
            capture_output=True,
            check=False,
        )
        self.assertEqual(retired.returncode, 0, retired.stderr)
        self.assertEqual(json.loads(retired.stdout)["reason"], "branch-only")
        missing = subprocess.run(
            (
                "git",
                "-C",
                str(self.repo),
                "show-ref",
                "--verify",
                "--quiet",
                f"refs/heads/{isolated['task_branch']}",
            ),
            check=False,
        )
        self.assertNotEqual(missing.returncode, 0)

    def test_pending_task_needs_nothing_and_cli_emits_json(self) -> None:
        result = subprocess.run(
            (sys.executable, str(ISOLATION_SCRIPT), "recover", "--repo", str(self.repo)),
            encoding="utf-8", errors="replace", capture_output=True, check=True,
        )
        payload = json.loads(result.stdout)
        self.assertEqual(payload["verdict"], "ok")
        self.assertEqual(payload["tasks"][0]["verdict"], "none")

    def test_bundled_recover_clis_are_self_contained(self) -> None:
        environment = os.environ.copy()
        environment["PYTHONPATH"] = ""
        for script in BUNDLED_ISOLATION_SCRIPTS:
            with self.subTest(script=script):
                result = subprocess.run(
                    (
                        sys.executable,
                        str(script),
                        "recover",
                        "--repo",
                        str(self.repo),
                    ),
                    cwd=self.repo,
                    env=environment,
                    encoding="utf-8", errors="replace",
                    capture_output=True,
                    check=False,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                payload = json.loads(result.stdout)
                self.assertEqual(payload["tasks"][0]["verdict"], "none")


if os.name == "nt":

    def make_junction(target: Path, link: Path) -> None:
        import _winapi

        _winapi.CreateJunction(str(target), str(link))

    class JunctionSafeRemovalTests(unittest.TestCase):
        """NTFS junctions must never be traversed on isolate removal (#462)."""

        def test_unlink_link_like_removes_junctions_and_spares_targets(self) -> None:
            with tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                precious = root / "outside"
                precious.mkdir()
                (precious / "sdk.dll").write_bytes(b"\x00SDK")
                tree = root / "disposable"
                tree.mkdir()
                (tree / "regular.txt").write_text("x\n")
                make_junction(precious, tree / "build")

                isolation._unlink_link_like(tree)

                self.assertFalse((tree / "build").exists())
                self.assertTrue((tree / "regular.txt").exists())
                self.assertEqual((precious / "sdk.dll").read_bytes(), b"\x00SDK")
                self.assertEqual(list(precious.iterdir()), [precious / "sdk.dll"])

        def test_retire_unlinks_an_ntfs_junction_without_touching_its_target(self) -> None:
            with tempfile.TemporaryDirectory() as temporary:
                repo = Path(temporary) / "repo"
                repo.mkdir()
                IsolationTests().init_bound_repo(repo)
                (repo / ".gitignore").write_bytes(b"build/\n")
                git(repo, "add", ".gitignore")
                git(repo, "commit", "-q", "-m", "ignore build")
                base = git(repo, "rev-parse", "HEAD")
                precious = Path(temporary) / "outside"
                precious.mkdir()
                (precious / "sdk.dll").write_bytes(b"\x00SDK")
                created = isolation.isolate_verify(repo, base, "task-t001-verify")
                sidecar = Path(created["worktree"])
                make_junction(precious, sidecar / "build")

                # The defuse must be provable independent of the installed
                # git: when git removes the worktree, the junction is
                # already gone (newer Git for Windows is itself safe).
                run_git = isolation.run_git

                def guard(repo_arg, *arguments, **kwargs):
                    if arguments[:3] == ("worktree", "remove", str(sidecar)):
                        self.assertFalse(
                            (sidecar / "build").exists(),
                            "junction still present when git removed the worktree",
                        )
                    return run_git(repo_arg, *arguments, **kwargs)

                with mock.patch.object(isolation, "run_git", side_effect=guard):
                    result = isolation.retire(repo, sidecar, str(created["branch"]), True)

                self.assertEqual(result["reason"], "removed")
                self.assertFalse(sidecar.exists())
                self.assertEqual((precious / "sdk.dll").read_bytes(), b"\x00SDK")
                self.assertEqual(list(precious.iterdir()), [precious / "sdk.dll"])


class SidecarRootPinningTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = (Path(self.tmp.name) / "repo").resolve()
        self.repo.mkdir()
        git(self.repo, "init", "-b", "gsd-path/M001")
        git(self.repo, "config", "user.email", "t@example.test")
        git(self.repo, "config", "user.name", "T")
        (self.repo / "src").mkdir()
        (self.repo / "src/app.py").write_bytes("print('base')\n".encode("utf-8"))
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-q", "-m", "base")

    def tearDown(self) -> None:
        isolation._RECOVERY_MEMO.clear()
        self.tmp.cleanup()

    def test_repinning_after_release_recreates_the_receipt(self) -> None:
        # A read-only recovery run may memoize placement reads, but pinning
        # writes the placement receipt: after release, a later pin in the
        # same process must run for real and recreate it (#469).
        first = isolation.sidecar_root(self.repo, "task", "T001", pin=True)
        common = Path(git(self.repo, "rev-parse", "--git-common-dir"))
        if not common.is_absolute():
            common = self.repo / common
        receipts = common / "gsd-path" / "workspaces"
        self.assertTrue(any(receipts.glob("*.json")))
        isolation.worktree_paths.release_workspace(self.repo)
        self.assertFalse(any(receipts.glob("*.json")))

        # Simulate a recovery run having memoized the non-pinning lookup.
        isolation._RECOVERY_MEMO.clear()
        isolation._RECOVERY_MEMO[("head-sha", str(self.repo))] = git(
            self.repo, "rev-parse", "HEAD")
        try:
            self.assertEqual(
                isolation.sidecar_root(self.repo, "task", "T001"),
                first,
            )
            self.assertFalse(any(receipts.glob("*.json")))

            again = isolation.sidecar_root(self.repo, "task", "T001", pin=True)
            self.assertEqual(again, first)
            self.assertTrue(any(receipts.glob("*.json")))
        finally:
            isolation._RECOVERY_MEMO.pop(("head-sha", str(self.repo)), None)


class WorktreeProbeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        temporary = Path(self.tmp.name).resolve()
        self.repo = temporary / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-b", "gsd-path/M001")
        git(self.repo, "config", "user.email", "t@example.test")
        git(self.repo, "config", "user.name", "T")
        (self.repo / "app.py").write_bytes("print('base')\n".encode("utf-8"))
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-q", "-m", "base")
        self.head = git(self.repo, "rev-parse", "HEAD")
        # The managed root does not exist yet: the probe must not leave it behind.
        self.managed = temporary / "managed" / "projects"
        environment = mock.patch.dict(os.environ, {"GSD_PATH_WORKTREE_ROOT": str(self.managed)})
        environment.start()
        self.addCleanup(environment.stop)

    def refuse_worktree_registry(self) -> None:
        registry = self.repo / ".git" / "worktrees"
        registry.mkdir(exist_ok=True)
        registry.chmod(0o555)
        self.addCleanup(lambda: registry.is_dir() and registry.chmod(0o755))

    def assert_nothing_left(self) -> None:
        self.assertEqual(git(self.repo, "branch", "--list", "gsd-path-verify/*"), "")
        listing = git(self.repo, "worktree", "list", "--porcelain")
        self.assertEqual(listing.count("worktree "), 1, listing)
        self.assertFalse((self.repo / ".git" / "worktrees").is_dir()
                         and any((self.repo / ".git" / "worktrees").iterdir()))
        self.assertFalse(self.managed.parent.exists())
        self.assertFalse((self.repo / ".git" / "gsd-path" / "workspaces").exists())
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.head)
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")

    def test_probe_parent_changes_after_branch_reservation(self) -> None:
        folder = isolation.sidecar_root(self.repo, "verify", "example").parent
        original = isolation.run_git

        def change_parent(repo, *args, **kwargs):
            result = original(repo, *args, **kwargs)
            if args[0] == "update-ref" and isolation.NULL_SHA in args:
                folder.rmdir()
                folder.parent.rmdir()
                if replace:
                    folder.parent.mkdir()
                    folder.touch()
            return result

        for replace in (False, True):
            with self.subTest(replace=replace):
                folder.mkdir(parents=True, exist_ok=True)
                with mock.patch.object(isolation, "run_git", side_effect=change_parent):
                    result = isolation.probe_worktree(self.repo)
                if replace:
                    self.assertEqual(result["status"], "refused", result)
                    self.assertIn("cannot reserve worktree path", result["detail"])
                    self.assertTrue(folder.is_file())
                else:
                    self.assertEqual(result["status"], "ok", result)
                    self.assertFalse(folder.parent.exists())
                self.assertEqual(git(self.repo, "branch", "--list", "gsd-path-verify/*"), "")

    def test_probe_creates_and_removes_one_worktree(self) -> None:
        added = []
        run_git = isolation.run_git

        def spy(repo, *arguments):
            if arguments[:2] == ("worktree", "add"):
                added.append(arguments)
            return run_git(repo, *arguments)

        with mock.patch.object(isolation, "run_git", side_effect=spy):
            result = isolation.probe_worktree(self.repo)

        self.assertEqual(result["status"], "ok", result)
        self.assertTrue(result["branch"].startswith("gsd-path-verify/probe-"))
        self.assertTrue(Path(str(result["worktree"])).is_relative_to(self.managed))
        self.assertEqual(len(added), 1)
        self.assertIn("--no-checkout", added[0])
        self.assert_nothing_left()

    @posix_permissions_only
    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root ignores directory permissions")
    def test_refused_creation_explains_the_sandbox_and_cleans_up(self) -> None:
        self.refuse_worktree_registry()
        with mock.patch.object(isolation, "claude_code_version", return_value="2.1.325"):
            result = isolation.probe_worktree(self.repo)

        self.assertEqual(result["status"], "refused", result)
        self.assertEqual(result["stage"], "creation")
        self.assertIn("worktrees", str(result["detail"]))
        message = str(result["message"])
        self.assertIn("worktree creation was refused", message)
        self.assertIn("a sandbox that refuses writes under", message)
        self.assertIn("Claude Code sandbox from 2.1.325", message)
        self.assertIn("Installed Claude Code: 2.1.325.", message)
        self.assertIn("Workaround: pin Claude Code below 2.1.325", message)
        self.assertIn("turn off its auto-update", message)
        self.assertNotIn("outside the sandbox", message)
        self.assertEqual(result["leftovers"], [])
        (self.repo / ".git" / "worktrees").chmod(0o755)
        self.assert_nothing_left()

    @posix_permissions_only
    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root ignores directory permissions")
    def test_cli_exits_nonzero_with_the_message(self) -> None:
        self.refuse_worktree_registry()
        completed = subprocess.run(
            (sys.executable, str(ISOLATION_SCRIPT), "probe-worktree", "--repo", str(self.repo)),
            encoding="utf-8", errors="replace", capture_output=True, check=False,
            env={**os.environ, "PATH": os.defpath},
        )
        self.assertEqual(completed.returncode, 1, completed.stderr)
        self.assertEqual(json.loads(completed.stdout)["status"], "refused")
        self.assertIn("worktree creation was refused", completed.stderr)
        self.assertIn("Installed Claude Code: unknown", completed.stderr)
        (self.repo / ".git" / "worktrees").chmod(0o755)
        self.assert_nothing_left()

    def test_refused_removal_names_what_is_left(self) -> None:
        run_git = isolation.run_git

        def refuse_remove(repo, *args):
            if args[:2] == ("worktree", "remove"):
                return subprocess.CompletedProcess(args, 1, "", "Operation not permitted")
            return run_git(repo, *args)

        with mock.patch.object(isolation, "run_git", side_effect=refuse_remove):
            result = isolation.probe_worktree(self.repo)
        self.assertEqual(result["status"], "refused", result)
        self.assertEqual(result["stage"], "removal")
        self.assertIn("worktree removal was refused", str(result["message"]))
        self.assertEqual(len(result["leftovers"]), 1)
        # A worktree the host will not remove stays, and the probe names it instead of forcing it.
        branch = git(self.repo, "branch", "--list", "gsd-path-verify/*").lstrip("+* ")
        self.assertTrue(branch)
        self.assertIn(branch, result["leftovers"][0])
        self.assertIn(result["leftovers"][0], str(result["message"]))

    def test_claude_code_version_reads_the_cli_or_reports_none(self) -> None:
        with mock.patch.object(isolation.shutil, "which", return_value=None):
            self.assertIsNone(isolation.claude_code_version())
        completed = subprocess.CompletedProcess((), 0, stdout="2.1.325 (Claude Code)\n", stderr="")
        with mock.patch.object(isolation.shutil, "which", return_value="/bin/claude"), \
                mock.patch.object(isolation.subprocess, "run", return_value=completed):
            self.assertEqual(isolation.claude_code_version(), "2.1.325")
        with mock.patch.object(isolation.shutil, "which", return_value="/bin/claude"), \
                mock.patch.object(isolation.subprocess, "run", side_effect=subprocess.TimeoutExpired("claude", 10)):
            self.assertIsNone(isolation.claude_code_version())


if __name__ == "__main__":
    unittest.main()
