import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

from scripts import _common, bootstrap_repository, isolation
from tests._platform import requires_symlink


PROJECT_ROOT = Path(__file__).resolve().parents[1]
BOOTSTRAP_SCRIPT = PROJECT_ROOT / "scripts" / "bootstrap_repository.py"
STATE_TEMPLATE = PROJECT_ROOT / "skills" / "gsd-path" / "templates" / "state.md"


class BootstrapRepositoryTests(unittest.TestCase):
    def run_command(self, *args: str, cwd: Path, env=None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            args,
            cwd=cwd,
            env=env,
            encoding="utf-8", errors="replace",
            capture_output=True,
            check=False,
        )

    def git(self, repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
        return self.run_command("git", *args, cwd=repo)

    def write_fake_gh(self, root: Path) -> tuple[Path, Path]:
        binary = root / "bin"
        binary.mkdir()
        remotes = root / "remotes"
        remotes.mkdir()
        gh = binary / "gh"
        gh.write_bytes(
            textwrap.dedent(
                """\
                #!/usr/bin/env python3
                import os
                import subprocess
                import sys
                import tempfile
                from pathlib import Path

                root = Path(os.environ["FAKE_GH_ROOT"]).resolve()
                args = sys.argv[1:]

                if args[:2] == ["auth", "status"]:
                    raise SystemExit(0)

                if args[:2] == ["api", "--silent"]:
                    repository = args[2].removeprefix("repos/")
                    remote = root / f"{repository}.git"
                    if remote.is_dir():
                        raise SystemExit(0)
                    print("HTTP 404: Not Found", file=sys.stderr)
                    raise SystemExit(1)

                if args[:1] == ["api"] and args[-2:] == ["--jq", ".visibility"]:
                    repository = args[1].removeprefix("repos/")
                    remote = root / f"{repository}.git"
                    visibility = remote / "gsd-path-visibility"
                    if visibility.is_file():
                        print(visibility.read_bytes().decode("utf-8").strip())
                        raise SystemExit(0)
                    print("repository visibility unavailable", file=sys.stderr)
                    raise SystemExit(1)

                if args[:2] == ["repo", "create"]:
                    repository = args[2]
                    remote = root / f"{repository}.git"
                    remote.parent.mkdir(parents=True, exist_ok=True)
                    with tempfile.TemporaryDirectory() as temporary:
                        seed = Path(temporary)
                        default_branch = os.environ.get("FAKE_GH_DEFAULT_BRANCH", "main")
                        subprocess.run(["git", "init", "-q", "-b", default_branch], cwd=seed, check=True)
                        subprocess.run(["git", "config", "user.name", "Fixture"], cwd=seed, check=True)
                        subprocess.run(["git", "config", "user.email", "fixture@example.invalid"], cwd=seed, check=True)
                        (seed / "README.md").write_bytes(("# Demo\\n").encode("utf-8"))
                        subprocess.run(["git", "add", "README.md"], cwd=seed, check=True)
                        subprocess.run(["git", "commit", "-q", "-m", "Initial commit"], cwd=seed, check=True)
                        subprocess.run(["git", "clone", "-q", "--bare", str(seed), str(remote)], check=True)
                    visibility = next(
                        value.removeprefix("--")
                        for value in args[3:]
                        if value in {"--public", "--private", "--internal"}
                    )
                    (remote / "gsd-path-visibility").write_bytes((visibility + "\\n").encode("utf-8"))
                    raise SystemExit(0)

                if args[:2] == ["repo", "clone"]:
                    if os.environ.get("FAKE_GH_FAIL_CLONE") == "1":
                        print("injected clone failure", file=sys.stderr)
                        raise SystemExit(1)
                    repository, destination = args[2], args[3]
                    remote = root / f"{repository}.git"
                    raise SystemExit(subprocess.run(["git", "clone", "-q", str(remote), destination]).returncode)

                if args[:2] == ["repo", "view"]:
                    remote = Path(args[2]).resolve()
                    relative = remote.relative_to(root)
                    print(relative.as_posix().removesuffix(".git"))
                    raise SystemExit(0)

                print(f"unsupported fake gh command: {args}", file=sys.stderr)
                raise SystemExit(2)
                """
            ).encode("utf-8"),
        )
        gh.chmod(0o755)
        if os.name == "nt":
            # Windows lookup ignores the extensionless script; without a shim the
            # real gh.exe would run against the developer's GitHub account.
            (binary / "gh.cmd").write_bytes(f'@"{sys.executable}" "%~dp0gh" %*\r\n'.encode("utf-8"))
        found = shutil.which("gh", path=f"{binary}{os.pathsep}{os.environ.get('PATH', '')}")
        if found is None or Path(found).resolve().parent != binary.resolve():
            raise AssertionError(f"fake gh does not shadow the real gh: {found}")
        return binary, remotes

    def bootstrap_command(
        self,
        workspace: Path,
        checkout: Path,
        worktree: Path,
        repository_template: Path,
    ) -> tuple[str, ...]:
        return (
            sys.executable,
            str(BOOTSTRAP_SCRIPT),
            "create",
            "--workspace",
            str(workspace),
            "--owner",
            "acme",
            "--repo",
            "demo",
            "--visibility",
            "private",
            "--default-checkout",
            str(checkout),
            "--worktree",
            str(worktree),
            "--state-template",
            str(STATE_TEMPLATE),
            "--repository-template",
            str(repository_template),
        )

    def complete_bootstrap(self, root: Path, reuse_empty: bool = False, managed_primary: bool = False):
        workspace = root / "workspace"
        workspace.mkdir()
        binary, remotes = self.write_fake_gh(root)
        checkout = workspace / "demo"
        worktree = workspace / "demo-gsd-path"
        if managed_primary:
            worktree = root / "managed" / "demo" / "primary"
            worktree.parent.mkdir(parents=True)
        repository_template = root / "repository.md"
        repository_template.write_bytes(
            "Kind: <kind>\nRemote: <remote>\nVisibility: <visibility>\n"
            "Remote default: <remote-default>\n"
            "Remote default SHA: <remote-default-sha>\n"
            "Default checkout: <default-checkout>\nGSD Path branch: <branch>\n"
            "Primary worktree: <primary-worktree>\n".encode("utf-8")
        )
        environment = os.environ.copy()
        environment["PATH"] = f"{binary}{os.pathsep}{environment['PATH']}"
        environment["FAKE_GH_ROOT"] = str(remotes)
        command = self.bootstrap_command(
            workspace, checkout, worktree, repository_template
        )
        invocation = workspace
        if reuse_empty:
            worktree.mkdir()
            identity = worktree.stat().st_ino
            invocation = worktree
            command += ("--reuse-empty-worktree",)
            preview_command = tuple("preview" if arg == "create" else arg for arg in command)
            preview = self.run_command(*preview_command, cwd=invocation, env=environment)
            self.assertEqual(preview.returncode, 0, preview.stderr)
            self.assertEqual(json.loads(preview.stdout)["mode"], "create")
            self.assertEqual(list(worktree.iterdir()), [])
        created = self.run_command(*command, cwd=invocation, env=environment)
        if reuse_empty:
            self.assertEqual(worktree.stat().st_ino, identity)
        self.assertEqual(created.returncode, 0, created.stderr)
        self.assertEqual(
            self.git(worktree, "branch", "--show-current").stdout.strip(),
            "gsd-path/M001",
        )
        self.assertEqual(
            self.git(checkout, "branch", "--show-current").stdout.strip(),
            "main",
        )
        self.assertNotEqual(
            json.loads(created.stdout)["branch"],
            self.git(checkout, "branch", "--show-current").stdout.strip(),
        )
        return workspace, checkout, worktree, remotes, environment, command

    def test_create_with_explicit_managed_primary(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            workspace, checkout, worktree, _, _, _ = self.complete_bootstrap(root, managed_primary=True)
            self.assertFalse(worktree.is_relative_to(workspace))
            self.assertEqual(checkout.parent, workspace)
            binding = (worktree / ".project/REPOSITORY.md").read_text(encoding="utf-8")
            self.assertIn(f"Primary worktree: {worktree.resolve()}", binding)
            self.assertEqual(self.git(worktree, "rev-parse", "--git-common-dir").returncode, 0)

    def test_create_in_empty_invocation_folder_preserves_directory(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            _, _, worktree, _, environment, command = self.complete_bootstrap(
                Path(temporary), reuse_empty=True
            )
            self.assertTrue((worktree / ".project/STATE.md").is_file())
            repeated = self.run_command(*command, cwd=worktree, env=environment)
            self.assertEqual(repeated.returncode, 0, repeated.stderr)

    @requires_symlink
    def test_create_rejects_unjournaled_remote_and_path_collisions(self) -> None:
        cases = (
            ("remote", "GitHub repository already exists"),
            ("checkout", "default checkout path already exists"),
            ("worktree", "linked worktree path already exists"),
            ("nonempty", "linked worktree path already exists"),
            ("symlink", "linked worktree path already exists"),
        )
        for collision, expected in cases:
            with self.subTest(collision=collision), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                workspace = root / "workspace"
                workspace.mkdir()
                request = bootstrap_repository.BootstrapRequest(
                    workspace=str(workspace),
                    owner="acme",
                    repo="demo",
                    visibility="private",
                    default_checkout=str(workspace / "demo"),
                    worktree=str(workspace / "demo-gsd-path"),
                    branch="gsd-path/M001",
                    description=None,
                    reuse_empty_worktree=collision in {"nonempty", "symlink"},
                )
                if collision == "checkout":
                    request.checkout_path.mkdir()
                elif collision in {"worktree", "nonempty"}:
                    request.worktree_path.mkdir()
                    if collision == "nonempty":
                        (request.worktree_path / "keep.txt").write_bytes("keep".encode("utf-8"))
                elif collision == "symlink":
                    target = workspace / "empty"
                    target.mkdir()
                    request.worktree_path.symlink_to(target, target_is_directory=True)

                with mock.patch.object(
                    bootstrap_repository, "gh_authentication"
                ), mock.patch.object(
                    bootstrap_repository,
                    "remote_exists",
                    return_value=collision == "remote",
                ):
                    with self.assertRaisesRegex(
                        bootstrap_repository.BootstrapError, expected
                    ):
                        bootstrap_repository.create(
                            request,
                            root / "unused-state.md",
                            root / "unused-repository.md",
                        )

                self.assertFalse(request.journal_path.exists())
                if collision == "nonempty":
                    self.assertEqual((request.worktree_path / "keep.txt").read_text(encoding="utf-8"), "keep")
                if collision == "symlink":
                    self.assertTrue(request.worktree_path.is_symlink())

    def test_create_rejects_remote_default_other_than_main(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            workspace = root / "workspace"
            workspace.mkdir()
            binary, remotes = self.write_fake_gh(root)
            checkout = workspace / "demo"
            worktree = workspace / "demo-gsd-path"
            repository_template = root / "repository.md"
            repository_template.write_bytes(
                "Kind: <kind>\nRemote: <remote>\nVisibility: <visibility>\n"
                "Remote default: <remote-default>\n"
                "Remote default SHA: <remote-default-sha>\n"
                "Default checkout: <default-checkout>\nGSD Path branch: <branch>\n"
                "Primary worktree: <primary-worktree>\n".encode("utf-8")
            )
            environment = os.environ.copy()
            environment["PATH"] = f"{binary}{os.pathsep}{environment['PATH']}"
            environment["FAKE_GH_ROOT"] = str(remotes)
            environment["FAKE_GH_DEFAULT_BRANCH"] = "master"
            command = self.bootstrap_command(
                workspace, checkout, worktree, repository_template
            )

            result = self.run_command(*command, cwd=workspace, env=environment)

            self.assertNotEqual(result.returncode, 0)
            self.assertIn("remote default must be main", result.stderr)

    def advance_remote(self, root: Path, remote: Path) -> None:
        updater = root / "updater"
        cloned = self.run_command(
            "git", "clone", "-q", str(remote), str(updater), cwd=root
        )
        self.assertEqual(cloned.returncode, 0, cloned.stderr)
        self.git(updater, "config", "user.name", "Updater")
        self.git(updater, "config", "user.email", "updater@example.invalid")
        (updater / "README.md").write_bytes("# Updated\n".encode("utf-8"))
        self.git(updater, "add", "README.md")
        committed = self.git(updater, "commit", "-q", "-m", "Advance default")
        self.assertEqual(committed.returncode, 0, committed.stderr)
        pushed = self.git(updater, "push", "-q", "origin", "main")
        self.assertEqual(pushed.returncode, 0, pushed.stderr)

    def test_recovers_existing_remote_checkout_and_worktree_before_state(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            workspace = root / "workspace"
            workspace.mkdir()
            binary, remotes = self.write_fake_gh(root)
            checkout = workspace / "demo"
            worktree = workspace / "demo-gsd-path"
            repository_template = root / "repository.md"
            repository_template.write_bytes(
                """# Repository Binding

Kind: <kind>
Remote: <remote>
Visibility: <visibility>
Remote default: <remote-default>
Remote default SHA: <remote-default-sha>
Default checkout: <default-checkout>
GSD Path branch: <branch>
Primary worktree: <primary-worktree>
""".encode("utf-8"),
            )
            environment = os.environ.copy()
            environment["PATH"] = f"{binary}{os.pathsep}{environment['PATH']}"
            environment["FAKE_GH_ROOT"] = str(remotes)
            environment["FAKE_GH_FAIL_CLONE"] = "1"
            command = self.bootstrap_command(
                workspace, checkout, worktree, repository_template
            )

            interrupted = self.run_command(*command, cwd=workspace, env=environment)

            self.assertNotEqual(interrupted.returncode, 0)
            journals = list((workspace / ".gsd-path-transactions").glob("*.json"))
            self.assertEqual(len(journals), 1)
            remote = remotes / "acme" / "demo.git"
            self.assertTrue(remote.is_dir())

            preview_command = list(command)
            preview_command[2] = "preview"
            recovery_preview = self.run_command(
                *preview_command, cwd=workspace, env=environment
            )
            self.assertEqual(recovery_preview.returncode, 0, recovery_preview.stderr)
            preview = json.loads(recovery_preview.stdout)
            self.assertEqual(preview["mode"], "resume")
            self.assertEqual(
                preview["stages"],
                {
                    "remote": True,
                    "default_checkout": False,
                    "worktree": False,
                    "pipeline": False,
                },
            )

            clone = self.run_command(
                "git", "clone", "-q", str(remote), str(checkout), cwd=workspace
            )
            self.assertEqual(clone.returncode, 0, clone.stderr)
            base = self.git(checkout, "rev-parse", "refs/remotes/origin/main").stdout.strip()
            add_worktree = self.git(
                checkout,
                "worktree",
                "add",
                "-q",
                "-b",
                "gsd-path/M001",
                str(worktree),
                base,
            )
            self.assertEqual(add_worktree.returncode, 0, add_worktree.stderr)
            environment.pop("FAKE_GH_FAIL_CLONE")

            resumed = self.run_command(*command, cwd=workspace, env=environment)

            self.assertEqual(resumed.returncode, 0, resumed.stderr)
            result = json.loads(resumed.stdout)
            self.assertEqual(result["status"], "complete")
            self.assertEqual(result["branch"], "gsd-path/M001")
            state = (worktree / ".project" / "STATE.md").read_text(encoding="utf-8")
            binding = (worktree / ".project" / "REPOSITORY.md").read_text(encoding="utf-8")
            self.assertIn("branch: gsd-path/M001", state)
            self.assertIn(f"Default checkout: {checkout.resolve()}", binding)
            self.assertIn(f"Primary worktree: {worktree.resolve()}", binding)
            self.assertIn("Visibility: private", binding)
            self.assertFalse(journals[0].exists())
            self.assertEqual(self.git(checkout, "status", "--porcelain").stdout, "")
            self.assertEqual(
                self.git(worktree, "branch", "--show-current").stdout.strip(),
                "gsd-path/M001",
            )

            repeated = self.run_command(*command, cwd=workspace, env=environment)
            self.assertEqual(repeated.returncode, 0, repeated.stderr)

            public_command = list(command)
            public_command[public_command.index("private")] = "public"
            wrong_request = self.run_command(
                *public_command, cwd=workspace, env=environment
            )
            self.assertNotEqual(wrong_request.returncode, 0)
            self.assertIn("Visibility", wrong_request.stderr)

            visibility = remote / "gsd-path-visibility"
            visibility.write_bytes("public\n".encode("utf-8"))
            changed_remote = self.run_command(*command, cwd=workspace, env=environment)
            self.assertNotEqual(changed_remote.returncode, 0)
            self.assertIn("visibility", changed_remote.stderr.lower())
            visibility.write_bytes("private\n".encode("utf-8"))

            binding_path = worktree / ".project" / "REPOSITORY.md"
            binding_path.write_bytes(
                binding.replace(
                    f"Remote default SHA: {base}",
                    f"Remote default SHA: {'0' * 40}",
                ).encode("utf-8")
            )
            mismatched = self.run_command(*command, cwd=workspace, env=environment)
            self.assertNotEqual(mismatched.returncode, 0)
            self.assertIn("binding", mismatched.stderr)

    def test_pipeline_artifacts_publish_as_one_directory(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            worktree = root / "worktree"
            worktree.mkdir()
            request = bootstrap_repository.BootstrapRequest(
                workspace=str(root),
                owner="acme",
                repo="demo",
                visibility="private",
                default_checkout=str(root / "demo"),
                worktree=str(worktree),
                branch="gsd-path/demo",
                description=None,
            )
            repository_template = root / "repository.md"
            repository_template.write_bytes(
                "Kind: <kind>\nRemote: <remote>\nRemote default: <remote-default>\n"
                "Visibility: <visibility>\n"
                "Remote default SHA: <remote-default-sha>\n"
                "Default checkout: <default-checkout>\nGSD Path branch: <branch>\n"
                "Primary worktree: <primary-worktree>\n".encode("utf-8")
            )
            real_atomic_write = bootstrap_repository.atomic_write
            writes = 0

            def fail_second_write(path, content):
                nonlocal writes
                writes += 1
                if writes == 2:
                    raise OSError("injected publication failure")
                return real_atomic_write(path, content)

            with mock.patch.object(
                bootstrap_repository, "atomic_write", side_effect=fail_second_write
            ):
                with self.assertRaises(OSError):
                    bootstrap_repository.initialize_pipeline(
                        request,
                        "main",
                        "1" * 40,
                        STATE_TEMPLATE,
                        repository_template,
                    )

            self.assertFalse((worktree / ".project").exists())
            self.assertFalse((worktree / ".project.gsd-path-tmp").exists())

    def test_resume_rejects_a_checkout_behind_the_live_remote_default(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            workspace = root / "workspace"
            workspace.mkdir()
            binary, remotes = self.write_fake_gh(root)
            checkout = workspace / "demo"
            worktree = workspace / "demo-gsd-path"
            repository_template = root / "repository.md"
            repository_template.write_bytes(
                "Kind: <kind>\nRemote: <remote>\nVisibility: <visibility>\n"
                "Remote default: <remote-default>\n"
                "Remote default SHA: <remote-default-sha>\n"
                "Default checkout: <default-checkout>\nGSD Path branch: <branch>\n"
                "Primary worktree: <primary-worktree>\n".encode("utf-8")
            )
            environment = os.environ.copy()
            environment["PATH"] = f"{binary}{os.pathsep}{environment['PATH']}"
            environment["FAKE_GH_ROOT"] = str(remotes)
            environment["FAKE_GH_FAIL_CLONE"] = "1"
            command = self.bootstrap_command(
                workspace, checkout, worktree, repository_template
            )
            interrupted = self.run_command(*command, cwd=workspace, env=environment)
            self.assertNotEqual(interrupted.returncode, 0)
            remote = remotes / "acme" / "demo.git"
            clone = self.run_command(
                "git", "clone", "-q", str(remote), str(checkout), cwd=workspace
            )
            self.assertEqual(clone.returncode, 0, clone.stderr)
            base = self.git(checkout, "rev-parse", "HEAD").stdout.strip()
            worktree_result = self.git(
                checkout,
                "worktree",
                "add",
                "-q",
                "-b",
                "gsd-path/M001",
                str(worktree),
                base,
            )
            self.assertEqual(worktree_result.returncode, 0, worktree_result.stderr)
            with tempfile.TemporaryDirectory() as updater_directory:
                updater = Path(updater_directory)
                update_clone = self.run_command(
                    "git", "clone", "-q", str(remote), str(updater), cwd=root
                )
                self.assertEqual(update_clone.returncode, 0, update_clone.stderr)
                self.git(updater, "config", "user.name", "Updater")
                self.git(updater, "config", "user.email", "updater@example.invalid")
                (updater / "README.md").write_bytes("# Updated\n".encode("utf-8"))
                self.git(updater, "add", "README.md")
                commit = self.git(updater, "commit", "-q", "-m", "Advance default")
                self.assertEqual(commit.returncode, 0, commit.stderr)
                push = self.git(updater, "push", "-q", "origin", "main")
                self.assertEqual(push.returncode, 0, push.stderr)
            environment.pop("FAKE_GH_FAIL_CLONE")

            resumed = self.run_command(*command, cwd=workspace, env=environment)

            self.assertNotEqual(resumed.returncode, 0)
            self.assertIn("remote-default SHA", resumed.stderr)

    def test_completed_preview_does_not_fetch_an_advanced_remote(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            workspace, checkout, _, remotes, environment, command = (
                self.complete_bootstrap(root)
            )
            self.advance_remote(root, remotes / "acme" / "demo.git")
            refs_before = self.git(checkout, "show-ref").stdout
            preview_command = list(command)
            preview_command[2] = "preview"

            preview = self.run_command(
                *preview_command, cwd=workspace, env=environment
            )

            self.assertEqual(preview.returncode, 0, preview.stderr)
            self.assertEqual(json.loads(preview.stdout)["mode"], "complete")
            self.assertEqual(self.git(checkout, "show-ref").stdout, refs_before)

    def test_completed_create_keeps_the_creation_time_binding(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            workspace, checkout, worktree, remotes, environment, command = (
                self.complete_bootstrap(root)
            )
            base = self.git(checkout, "rev-parse", "HEAD").stdout.strip()
            self.advance_remote(root, remotes / "acme" / "demo.git")

            repeated = self.run_command(*command, cwd=workspace, env=environment)

            self.assertEqual(repeated.returncode, 0, repeated.stderr)
            result = json.loads(repeated.stdout)
            self.assertEqual(result["remote_default_sha"], base)
            self.assertEqual(
                self.git(worktree, "rev-parse", "HEAD").stdout.strip(), base
            )

    def test_completed_preview_accepts_only_descendant_checkout_tips(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            workspace, checkout, _, remotes, environment, command = (
                self.complete_bootstrap(root)
            )
            self.advance_remote(root, remotes / "acme" / "demo.git")
            pulled = self.git(checkout, "pull", "--ff-only", "origin", "main")
            self.assertEqual(pulled.returncode, 0, pulled.stderr)
            preview_command = list(command)
            preview_command[2] = "preview"

            preview = self.run_command(
                *preview_command, cwd=workspace, env=environment
            )

            self.assertEqual(preview.returncode, 0, preview.stderr)
            self.assertEqual(json.loads(preview.stdout)["mode"], "complete")

            self.git(checkout, "config", "user.name", "Rewriter")
            self.git(checkout, "config", "user.email", "rewriter@example.invalid")
            tree = self.git(checkout, "rev-parse", "HEAD^{tree}").stdout.strip()
            unrelated = self.git(checkout, "commit-tree", tree, "-m", "Unrelated")
            self.assertEqual(unrelated.returncode, 0, unrelated.stderr)
            reset = self.git(checkout, "reset", "--hard", unrelated.stdout.strip())
            self.assertEqual(reset.returncode, 0, reset.stderr)

            rejected = self.run_command(
                *preview_command, cwd=workspace, env=environment
            )

            self.assertNotEqual(rejected.returncode, 0)
            self.assertIn("creation SHA", rejected.stderr)

    def test_completed_preview_accepts_only_descendants_of_the_creation_sha(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            workspace, _, worktree, _, environment, command = (
                self.complete_bootstrap(root)
            )
            self.git(worktree, "config", "user.name", "Builder")
            self.git(worktree, "config", "user.email", "builder@example.invalid")
            (worktree / "PROJECT.md").write_bytes("# Project\n".encode("utf-8"))
            self.git(worktree, "add", "PROJECT.md")
            committed = self.git(worktree, "commit", "-q", "-m", "Build project")
            self.assertEqual(committed.returncode, 0, committed.stderr)
            preview_command = list(command)
            preview_command[2] = "preview"

            preview = self.run_command(
                *preview_command, cwd=workspace, env=environment
            )

            self.assertEqual(preview.returncode, 0, preview.stderr)
            self.assertEqual(json.loads(preview.stdout)["mode"], "complete")

            tree = self.git(worktree, "rev-parse", "HEAD^{tree}").stdout.strip()
            unrelated = self.git(worktree, "commit-tree", tree, "-m", "Unrelated")
            self.assertEqual(unrelated.returncode, 0, unrelated.stderr)
            reset = self.git(worktree, "reset", "--hard", unrelated.stdout.strip())
            self.assertEqual(reset.returncode, 0, reset.stderr)

            rejected = self.run_command(
                *preview_command, cwd=workspace, env=environment
            )

            self.assertNotEqual(rejected.returncode, 0)
            self.assertIn("creation SHA", rejected.stderr)

    @requires_symlink
    def test_create_rejects_symlinked_transaction_directory(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            workspace = root / "workspace"
            workspace.mkdir()
            outside = root / "outside"
            outside.mkdir()
            (workspace / ".gsd-path-transactions").symlink_to(
                outside, target_is_directory=True
            )
            binary, remotes = self.write_fake_gh(root)
            repository_template = root / "repository.md"
            repository_template.write_bytes(
                "Kind: <kind>\nRemote: <remote>\nVisibility: <visibility>\n"
                "Remote default: <remote-default>\n"
                "Remote default SHA: <remote-default-sha>\n"
                "Default checkout: <default-checkout>\nGSD Path branch: <branch>\n"
                "Primary worktree: <primary-worktree>\n".encode("utf-8")
            )
            environment = os.environ.copy()
            environment["PATH"] = f"{binary}{os.pathsep}{environment['PATH']}"
            environment["FAKE_GH_ROOT"] = str(remotes)
            environment["FAKE_GH_FAIL_CLONE"] = "1"
            command = self.bootstrap_command(
                workspace,
                workspace / "demo",
                workspace / "demo-gsd-path",
                repository_template,
            )

            result = self.run_command(*command, cwd=workspace, env=environment)

            self.assertNotEqual(result.returncode, 0)
            self.assertIn("transaction directory", result.stderr)
            self.assertEqual(list(outside.iterdir()), [])


class BootstrapPreflightTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        binary, self.remotes = BootstrapRepositoryTests().write_fake_gh(root)
        environment = mock.patch.dict(os.environ, {
            "PATH": f"{binary}{os.pathsep}{os.environ['PATH']}", "FAKE_GH_ROOT": str(self.remotes),
        })
        environment.start()
        self.addCleanup(environment.stop)
        self.workspace, self.managed = root / "workspace", root / "managed"
        self.workspace.mkdir()
        self.managed.mkdir()
        self.request = bootstrap_repository.BootstrapRequest(
            str(self.workspace), "acme", "demo", "private", str(self.workspace / "demo"),
            str(self.managed / "primary"), "gsd-path/M001", None)
        self.commands = []
        self.refuse = None
        run = _common._run_exact

        def record(arguments, **kwargs):
            args = tuple(arguments)
            self.commands.append(args)
            if self.refuse == "persistent" and "worktree" in args and "remove" in args:
                return subprocess.CompletedProcess(args, 1, "", "fatal: cannot unlink .git: Permission denied")
            if self.refuse in ("remove", "leave") and "worktree" in args and "remove" in args:
                failure, self.refuse = self.refuse, None
                if failure == "leave":
                    return subprocess.CompletedProcess(args, 0, "", "")
                return subprocess.CompletedProcess(args, 1, "", "fatal: .git/worktrees: Permission denied")
            if "worktree" in args and "add" in args and self.refuse in ("all", "real"):
                if self.refuse == "all" or "--no-checkout" not in args:
                    return subprocess.CompletedProcess(args, 1, "", "fatal: .git/worktrees: Permission denied")
            return run(arguments, **kwargs)

        for patch in (mock.patch.object(_common, "_run_exact", side_effect=record),
                      mock.patch.object(isolation, "claude_code_version", return_value="2.1.325")):
            patch.start()
            self.addCleanup(patch.stop)

    def create(self):
        return bootstrap_repository.create(self.request, STATE_TEMPLATE, STATE_TEMPLATE.with_name("repository.md"))

    def test_first_refusal_precedes_journal_and_remote(self):
        self.refuse = "all"
        with self.assertRaises(bootstrap_repository.BootstrapError) as error:
            self.create()
        self.assertFalse(any(args[1:3] == ("repo", "create") for args in self.commands))
        self.assertEqual(list(self.remotes.iterdir()), [])
        self.assertEqual(list(self.workspace.iterdir()), [])
        self.assertEqual(list(self.managed.iterdir()), [])
        self.assertIn("worktree creation was refused", str(error.exception))
        self.assertIn("pin Claude Code below 2.1.325", str(error.exception))
        self.refuse = None
        self.assertEqual(self.create()["status"], "complete")

    def test_persistent_removal_refusal_names_surviving_probes(self):
        self.refuse = "persistent"
        for resume in (False, True):
            with self.subTest(resume=resume):
                if resume:
                    bootstrap_repository.write_journal(self.request)
                    bootstrap_repository.create_remote(self.request)
                    bootstrap_repository.clone_or_verify_checkout(self.request)
                self.commands.clear()
                with mock.patch.object(shutil, "rmtree", side_effect=PermissionError("cleanup denied")):
                    with self.assertRaises(bootstrap_repository.BootstrapError) as error:
                        self.create()
                add, = [args for args in self.commands if "worktree" in args and "add" in args]
                checkout, destination = Path(add[2]), Path(add[-2])
                pointer = (destination / ".git").read_text(encoding="utf-8").strip()
                registration = Path(pointer.removeprefix("gitdir: "))
                self.assertTrue(registration.is_dir())
                records = bootstrap_repository.git_output(checkout, "worktree", "list", "--porcelain")
                self.assertIn(destination, [Path(line.removeprefix("worktree ")) for line in records.splitlines()
                                            if line.startswith("worktree ")])
                detail, _, leftovers = str(error.exception).partition("Left in place: ")
                self.assertIn("worktree removal was refused: remove probe failed: fatal: cannot unlink .git", detail)
                self.assertIn(f"folder {destination}", leftovers)
                self.assertIn(f"Git registration {registration} for {destination}", leftovers)
                if not resume:
                    self.assertIn(f"scratch checkout {checkout}", leftovers)
                    self.assertFalse(self.request.journal_path.exists())
                    self.assertEqual(list(self.remotes.iterdir()), [])

    def test_resume_probes_real_checkout_and_keeps_journal(self):
        request = self.request
        bootstrap_repository.write_journal(request)
        bootstrap_repository.create_remote(request)
        bootstrap_repository.clone_or_verify_checkout(request)
        journal = request.journal_path.read_bytes()

        def snapshot():
            return [bootstrap_repository.git_output(request.checkout_path, *args) for args in
                    (("for-each-ref",), ("worktree", "list", "--porcelain"), ("status", "--porcelain"))]

        before = snapshot()
        self.refuse = "all"
        with self.assertRaisesRegex(bootstrap_repository.BootstrapError, "worktree creation was refused"):
            self.create()
        add, = [args for args in self.commands if "worktree" in args and "add" in args]
        self.assertIn(request.default_checkout, add)
        self.assertIn("--no-checkout", add)
        self.assertEqual(request.journal_path.read_bytes(), journal)
        self.assertEqual(snapshot(), before)
        self.assertEqual(list(self.managed.iterdir()), [])
        for failure in ("remove", "leave"):
            self.refuse = failure
            with self.assertRaisesRegex(bootstrap_repository.BootstrapError, "worktree removal was refused"):
                self.create()
            self.assertEqual(snapshot(), before)
            self.assertEqual(list(self.managed.iterdir()), [])
        self.commands.clear()
        self.refuse = "real"
        with self.assertRaisesRegex(bootstrap_repository.BootstrapError, "approved terminal"):
            self.create()
        remove = next(i for i, args in enumerate(self.commands) if "worktree" in args and "remove" in args)
        self.assertLessEqual(sum(Path(args[0]).stem == "git" for args in self.commands[:remove + 1]), 4)
        self.assertEqual(snapshot(), before)
        self.assertEqual(request.journal_path.read_bytes(), journal)

    def test_first_probe_uses_four_git_calls_and_cleans_up(self):
        remove_tree = shutil.rmtree

        def remove_with_readonly_object(path, **kwargs):
            objects = Path(path) / ".git" / "objects"
            if objects.is_dir():
                target = Path(path) / "readonly"
                target.touch(mode=0o400)
                retry = kwargs.get("onexc") or kwargs.get("onerror")
                if not retry:
                    raise PermissionError("read-only Git object")
                retry(os.unlink, target, PermissionError("read-only Git object"))
            remove_tree(path, **kwargs)

        with mock.patch.object(shutil, "rmtree", side_effect=remove_with_readonly_object):
            self.assertEqual(self.create()["status"], "complete")
        create = next(i for i, args in enumerate(self.commands) if args[1:3] == ("repo", "create"))
        probe = [args for args in self.commands[:create] if Path(args[0]).stem == "git"]
        self.assertEqual(len(probe), 4, probe)
        add, remove = probe[-2:]
        self.assertIn("--detach", add)
        self.assertIn("--no-checkout", add)
        self.assertIn("remove", remove)
        destination = Path(remove[-1])
        self.assertIn(str(destination), add)
        self.assertEqual(destination.parent, self.managed)
        self.assertEqual(Path(add[2]).parent, self.workspace)
        self.assertEqual(list(self.workspace.iterdir()), [self.request.checkout_path])
        self.assertEqual(list(self.managed.iterdir()), [self.request.worktree_path])
        self.commands.clear()
        self.assertEqual(self.create()["status"], "complete")
        self.assertFalse(any("worktree" in args and "add" in args for args in self.commands))


if __name__ == "__main__":
    unittest.main()
