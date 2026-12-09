import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scripts import detect_project, integration, pipeline_git, pipeline_state
from tests import test_archive_milestone as archive_tests
from tests._platform import requires_symlink


ROOT = Path(__file__).resolve().parents[1]
PIPELINE_GIT = ROOT / "scripts" / "pipeline_git.py"
PIPELINE_STATE = ROOT / "scripts" / "pipeline_state.py"


def run_git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        encoding="utf-8", errors="replace",
    )


def ship_then_forge_deletes_branch(
    tmp: str, mode: str, default: str = "main"
) -> tuple[Path, Path, str, str]:
    """Ship M001 in `mode`, merge it on the default branch, and delete origin/gsd-path/M001."""
    origin = Path(tmp) / "origin.git"
    main = Path(tmp) / "repo"
    primary = Path(tmp) / "repo-gsd-path"
    run_git(Path(tmp), "init", "--bare", "-b", default, str(origin))
    run_git(Path(tmp), "init", "-b", default, str(main))
    run_git(main, "config", "user.name", "GSD Path Test")
    run_git(main, "config", "user.email", "test@example.com")
    (main / "product.txt").write_bytes("base\n".encode("utf-8"))
    run_git(main, "add", "product.txt")
    run_git(main, "commit", "-m", "base")
    run_git(main, "remote", "add", "origin", str(origin))
    run_git(main, "push", "-u", "origin", default)
    run_git(main, "worktree", "add", "-b", "gsd-path/M001", str(primary), default)
    project = primary / ".project"
    project.mkdir()
    (project / "STATE.md").write_bytes(
        ("---\n"
        "pipeline: gsd-path/v2\n"
        "project: demo\n"
        "milestone: first\n"
        "phase: shipped\n"
        "status: done\n"
        "branch: gsd-path/M001\n"
        "archive: .project/archive/001-first/\n"
        f"integration_default: {mode}\n"
        f"integration: {mode}\n"
        "integration_source: default\n"
        + ("" if default == "main" else f"default_branch: {default}\n")
        + "---\n\n# Project State\n\n## Log\n").encode("utf-8"),
    )
    run_git(primary, "add", ".project/STATE.md")
    run_git(primary, "commit", "-m", "ship: M001 — first")
    ship = run_git(primary, "rev-parse", "HEAD").stdout.strip()
    run_git(primary, "push", "origin", "gsd-path/M001")
    run_git(main, "merge", "--no-ff", "gsd-path/M001", "-m", "forge merge")
    landing = run_git(main, "rev-parse", "HEAD").stdout.strip()
    run_git(main, "push", "origin", default)
    run_git(main, "push", "origin", "--delete", "gsd-path/M001")
    return main, primary, ship, landing


def forge_merge(repo: Path, first: str, second: str, message: str, tree: str = "") -> str:
    """A two-parent merge written the way the forge writes it: no checkout, no index."""
    if not tree:
        tree = run_git(repo, "merge-tree", "--write-tree", first, second).stdout.splitlines()[0]
    return run_git(repo, "commit-tree", tree, "-p", first, "-p", second, "-m", message).stdout.strip()


def ship_then_update_branch_and_merge(
    tmp: str, *, hand_edited: bool = False
) -> tuple[Path, Path, str, str, str]:
    """Ship M001 in pull-request mode, press "Update branch", then merge the PR (#605).

    Returns (main, primary, ship, head, landing); origin/gsd-path/M001 is at
    head, the merge of main into the ship commit, and origin/main at landing.
    """
    main, primary, ship = ship_pull_request_milestone(tmp)
    (main / "upstream.txt").write_bytes(b"upstream\n")
    run_git(main, "add", "upstream.txt")
    run_git(main, "commit", "-m", "upstream")
    upstream = run_git(main, "rev-parse", "HEAD").stdout.strip()
    head = forge_merge(
        main, ship, upstream, "Merge branch 'main' into gsd-path/M001",
        tree=f"{ship}^{{tree}}" if hand_edited else "",
    )
    landing = forge_merge(
        main, upstream, head, "Merge pull request #7 from open-gsd/gsd-path/M001"
    )
    run_git(main, "merge", "--ff-only", landing)
    run_git(main, "push", "origin", "main")
    run_git(main, "push", "--force", "origin", f"{head}:refs/heads/gsd-path/M001")
    run_git(primary, "fetch", "origin")
    return main, primary, ship, head, landing


def ship_pull_request_milestone(tmp: str) -> tuple[Path, Path, str]:
    """Ship M001 in pull-request mode and publish the bound branch; nothing merged yet."""
    origin = Path(tmp) / "origin.git"
    main = Path(tmp) / "repo"
    primary = Path(tmp) / "repo-gsd-path"
    run_git(Path(tmp), "init", "--bare", "-b", "main", str(origin))
    run_git(Path(tmp), "init", "-b", "main", str(main))
    run_git(main, "config", "user.name", "GSD Path Test")
    run_git(main, "config", "user.email", "test@example.com")
    (main / "product.txt").write_bytes("base\n".encode("utf-8"))
    run_git(main, "add", "product.txt")
    run_git(main, "commit", "-m", "base")
    run_git(main, "remote", "add", "origin", str(origin))
    run_git(main, "push", "-u", "origin", "main")
    run_git(main, "worktree", "add", "-b", "gsd-path/M001", str(primary), "main")
    project = primary / ".project"
    project.mkdir()
    (project / "STATE.md").write_bytes(
        b"---\npipeline: gsd-path/v2\nproject: demo\nmilestone: first\nphase: shipped\n"
        b"status: done\nbranch: gsd-path/M001\narchive: .project/archive/001-first/\n"
        b"integration_default: pull-request\nintegration: pull-request\n"
        b"integration_source: default\n---\n\n# Project State\n\n## Log\n"
    )
    run_git(primary, "add", ".project/STATE.md")
    run_git(primary, "commit", "-m", "ship: M001 — first")
    ship = run_git(primary, "rev-parse", "HEAD").stdout.strip()
    run_git(primary, "push", "origin", "gsd-path/M001")
    return main, primary, ship


def bind_next_command(primary: Path, ship: str, landing: str, *extra: str) -> list[str]:
    return [
        sys.executable, str(PIPELINE_GIT), "bind-next", "--repo", str(primary),
        "--branch", "gsd-path/M002", "--previous-branch", "gsd-path/M001",
        "--ship", ship, "--remote-default", "origin/main",
        "--base", landing, "--landing", landing, *extra,
    ]


def publish_milestone_tag(main: Path, message: str, landing: str) -> None:
    run_git(main, "tag", "-a", "-m", message, "milestone/001-first", landing)
    run_git(main, "push", "origin", "milestone/001-first")


def bind_next_after_missing_previous(
    primary: Path, ship: str, landing: str, remote_default: str = "origin/main"
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            str(PIPELINE_GIT),
            "bind-next",
            "--repo",
            str(primary),
            "--branch",
            "gsd-path/M002",
            "--previous-branch",
            "gsd-path/M001",
            "--ship",
            ship,
            "--remote-default",
            remote_default,
            "--base",
            landing,
            "--landing",
            landing,
            "--allow-missing-previous",
        ],
        capture_output=True,
        encoding="utf-8", errors="replace",
    )


def make_remote_repo(tmp: str, default: str = "main") -> tuple[Path, Path, str]:
    origin = Path(tmp) / "origin.git"
    repo = Path(tmp) / "repo"
    run_git(Path(tmp), "init", "--bare", "-b", default, str(origin))
    run_git(Path(tmp), "init", "-b", default, str(repo))
    run_git(repo, "config", "user.name", "GSD Path Test")
    run_git(repo, "config", "user.email", "test@example.com")
    (repo / "product.txt").write_bytes("base\n".encode("utf-8"))
    run_git(repo, "add", "product.txt")
    run_git(repo, "commit", "-m", "base")
    run_git(repo, "remote", "add", "origin", str(origin))
    run_git(repo, "push", "-u", "origin", default)
    return origin, repo, run_git(repo, "rev-parse", "HEAD").stdout.strip()


def make_integrated_milestone(tmp: str) -> tuple[Path, Path, str, str]:
    origin, repo, base = make_remote_repo(tmp)
    run_git(repo, "switch", "-c", "gsd-path/M001", base)
    project = repo / ".project"
    project.mkdir()
    (project / "STATE.md").write_bytes(
        "---\n"
        "pipeline: gsd-path/v2\n"
        "project: demo\n"
        "milestone: first\n"
        "phase: shipped\n"
        "status: done\n"
        "branch: gsd-path/M001\n"
        "archive: .project/archive/001-first/\n"
        "---\n\n"
        "# Project State\n\n"
        "## Log\n".encode("utf-8"),
    )
    (repo / "milestone.txt").write_bytes("shipped\n".encode("utf-8"))
    run_git(repo, "add", ".project/STATE.md", "milestone.txt")
    run_git(repo, "commit", "-m", "ship: M001 — first")
    ship = run_git(repo, "rev-parse", "HEAD").stdout.strip()
    run_git(repo, "push", "origin", "gsd-path/M001")
    run_git(repo, "switch", "main")
    run_git(
        repo,
        "merge",
        "--no-ff",
        "gsd-path/M001",
        "-m",
        "integrate: M001 — merge gsd-path/M001 into main",
    )
    integrate = run_git(repo, "rev-parse", "HEAD").stdout.strip()
    run_git(repo, "push", "origin", "main")
    run_git(repo, "switch", "gsd-path/M001")
    return origin, repo, ship, integrate


class PipelineGitTests(unittest.TestCase):
    def test_retire_maintenance_requires_redundant_history_and_no_user_data(self):
        with tempfile.TemporaryDirectory() as tmp:
            origin, repo, head = make_remote_repo(tmp)
            checkout = Path(tmp) / "maintenance"
            run_git(Path(tmp), "clone", "-q", str(origin), str(checkout))
            state = {"milestone": "first", "default_branch": "main"}
            with (mock.patch.object(pipeline_git, "_validated_shipped_state", return_value=state),
                  mock.patch.object(integration, "validate_integrated", return_value={"base": head})):
                (checkout / "unknown.txt").write_text("keep")
                with self.assertRaisesRegex(pipeline_git.PipelineGitError, "local changes"):
                    pipeline_git.retire_maintenance_checkout(repo, checkout, head)
                (checkout / "unknown.txt").unlink()
                (checkout / ".git/info/exclude").write_text(".env\n")
                (checkout / ".env").write_text("private")
                with self.assertRaisesRegex(pipeline_git.PipelineGitError, "ignored data"):
                    pipeline_git.retire_maintenance_checkout(repo, checkout, head)
                (checkout / ".env").unlink()
                unique = run_git(repo, "commit-tree", f"{head}^{{tree}}", "-p", head, "-m", "unique").stdout.strip()
                run_git(checkout, "fetch", "-q", str(repo), unique + ":refs/heads/unique")
                with self.assertRaisesRegex(pipeline_git.PipelineGitError, "history not retained"):
                    pipeline_git.retire_maintenance_checkout(repo, checkout, head)
                run_git(repo, "update-ref", "refs/gsd-path/maintenance/saved", unique)
                preview = pipeline_git.retire_maintenance_checkout(repo, checkout, head)
                self.assertEqual(preview["status"], "preview")
                self.assertTrue(checkout.is_dir())
                self.assertEqual(pipeline_git.retire_maintenance_checkout(repo, checkout, head, apply=True)["status"], "complete")
                self.assertFalse(checkout.exists())
                self.assertEqual(run_git(repo, "rev-parse", "HEAD").stdout.strip(), head)

    def test_initialize_bind_and_transition_without_a_commit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, repo, base = make_remote_repo(tmp)
            initialized = detect_project.initialize(repo, ROOT / "skills/gsd-path/templates/state.md")
            self.assertTrue(initialized["wrote_state"])
            path = repo / ".project/STATE.md"
            original = path.read_bytes()
            command = [sys.executable, str(PIPELINE_GIT), "bind-initial", "--repo", str(repo),
                       "--branch", "gsd-path/M001", "--remote-default", "origin/main", "--base", base]
            result = subprocess.run(command, capture_output=True, encoding="utf-8", errors="replace")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(run_git(repo, "rev-parse", "HEAD").stdout.strip(), base)
            # Recover the interruption after switch, before STATE.branch is persisted.
            resumed = subprocess.run(command, capture_output=True, encoding="utf-8", errors="replace")
            self.assertEqual(resumed.returncode, 0, resumed.stderr)
            self.assertEqual(json.loads(resumed.stdout)["status"], "already-bound")
            state = pipeline_state.validate_state(repo)["state"]
            result = pipeline_state.transition_state(repo,
                {key: state[key] for key in ("phase", "status", "branch", "archive")},
                {"branch": "gsd-path/M001"}, "router bound initial milestone")
            self.assertEqual(result["state"]["branch"], "gsd-path/M001")

    @requires_symlink
    def test_initial_state_exception_rejects_other_dirt_and_invalid_state(self) -> None:
        for change in ("product", "extra", "ignored-extra", "staged", "invalid", "noninitial",
                       "symlink", "hardlink", "directory-link"):
            if change == "extra" and os.name == "nt":
                continue  # Windows file names cannot contain a newline.
            with self.subTest(change=change), tempfile.TemporaryDirectory() as tmp:
                _, repo, base = make_remote_repo(tmp)
                detect_project.initialize(repo, ROOT / "skills/gsd-path/templates/state.md")
                path = repo / ".project/STATE.md"
                if change == "product":
                    (repo / "product.txt").write_bytes("dirty".encode("utf-8"))
                elif change == "extra":
                    (repo / ".project/another\nfile").write_bytes("extra".encode("utf-8"))
                elif change == "ignored-extra":
                    (repo / ".git/info/exclude").write_bytes(".project/ignored\n".encode("utf-8"))
                    (repo / ".project/ignored").write_bytes("extra".encode("utf-8"))
                elif change == "staged":
                    run_git(repo, "add", ".project/STATE.md")
                elif change == "invalid":
                    path.write_bytes("not owned state".encode("utf-8"))
                elif change == "noninitial":
                    path.write_bytes(path.read_text(encoding="utf-8").replace("status: active", "status: done").encode("utf-8"))
                elif change == "directory-link":
                    target = Path(tmp) / "project-copy"
                    path.parent.rename(target)
                    path.parent.symlink_to(target, target_is_directory=True)
                else:
                    target = Path(tmp) / "state-copy"
                    path.rename(target)
                    if change == "symlink":
                        path.symlink_to(target)
                    else:
                        os.link(target, path)
                with self.assertRaises(pipeline_git.PipelineGitError):
                    pipeline_git.bind_initial_milestone_branch(repo, "gsd-path/M001", "origin/main", base)
                self.assertEqual(run_git(repo, "branch", "--show-current").stdout.strip(), "main")

    def test_binding_reports_state_replacement_during_switch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, repo, base = make_remote_repo(tmp)
            detect_project.initialize(repo, ROOT / "skills/gsd-path/templates/state.md")
            path = repo / ".project/STATE.md"
            original = pipeline_git._run_git

            def replace_state(repo, *args, **kwargs):
                result = original(repo, *args, **kwargs)
                if args[0] == "switch":
                    path.rename(Path(tmp) / "original-state")
                    path.write_bytes((Path(tmp) / "original-state").read_bytes())
                return result

            with mock.patch.object(pipeline_git, "_run_git", side_effect=replace_state):
                with self.assertRaisesRegex(pipeline_git.PipelineGitError, "changed during"):
                    pipeline_git.bind_initial_milestone_branch(repo, "gsd-path/M001", "origin/main", base)
            self.assertEqual(run_git(repo, "branch", "--show-current").stdout.strip(), "gsd-path/M001")

    def test_bound_branch_name_uses_m00n(self) -> None:
        self.assertEqual(pipeline_git.bound_branch_name(1), "gsd-path/M001")
        self.assertEqual(pipeline_git.bound_branch_name(12), "gsd-path/M012")
        self.assertTrue(pipeline_git.is_bound_branch("gsd-path/M001"))
        self.assertFalse(pipeline_git.is_bound_branch("gsd-path/M000"))
        self.assertFalse(pipeline_git.is_bound_branch("gsd-path/demo"))
        self.assertFalse(pipeline_git.is_bound_branch("main"))
        for token in ("M000", "gsd-path/M000", "000-demo"):
            with self.subTest(token=token), self.assertRaisesRegex(
                pipeline_git.PipelineGitError,
                ">= 1",
            ):
                pipeline_git.milestone_number(token)

    def test_ship_and_integrate_subjects(self) -> None:
        self.assertEqual(
            pipeline_git.ship_subject("001-phase-0-1"),
            "ship: M001 — phase-0-1",
        )
        self.assertEqual(
            pipeline_git.integrate_subject("001-phase-0-1", "main"),
            "integrate: M001 — merge gsd-path/M001 into main",
        )
        self.assertTrue(
            pipeline_git.is_ship_subject("ship: M001 — phase-0-1", "001-phase-0-1")
        )
        self.assertTrue(
            pipeline_git.is_ship_subject("ship: 001-phase-0-1", "001-phase-0-1")
        )
        self.assertTrue(
            pipeline_git.is_integrate_subject(
                "integrate: 001-phase-0-1", "001-phase-0-1", "main"
            )
        )
        self.assertFalse(
            pipeline_git.is_integrate_subject(
                "integrate: M001 — merge gsd-path/M001 into main",
                "001-phase-0-1",
                "master",
            )
        )

    def test_integrate_subject_takes_each_name_that_state_can_record(self) -> None:
        # A bare name can start with `origin/`; its remote ref is `origin/origin/trunk`.
        self.assertEqual(
            pipeline_git.integrate_subject("001-phase-0-1", "origin/trunk"),
            "integrate: M001 — merge gsd-path/M001 into origin/trunk",
        )
        for name in ("", "gsd-path/M002", "we#ird"):
            with self.subTest(name=name), self.assertRaisesRegex(
                pipeline_git.PipelineGitError, "default branch is invalid"
            ):
                pipeline_git.integrate_subject("001-phase-0-1", name)

    def test_task_commit_message(self) -> None:
        self.assertEqual(
            pipeline_git.task_commit_subject("T009", " Verify snapshot "),
            "T009: Verify snapshot",
        )
        body = pipeline_git.task_commit_body(
            ".project/tasks/T009.md",
            [".project/tasks/T009.md", "app/cron.ts"],
            base="a" * 40,
        )
        self.assertEqual(
            body,
            "Task: .project/tasks/T009.md\n"
            "Base: " + "a" * 40 + "\n"
            "Files:\n"
            "- .project/tasks/T009.md\n"
            "- app/cron.ts\n",
        )

    def test_bind_initial_uses_exact_remote_default_and_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, repo, base = make_remote_repo(tmp)
            command = [
                sys.executable,
                str(PIPELINE_GIT),
                "bind-initial",
                "--repo",
                str(repo),
                "--branch",
                "gsd-path/M001",
                "--remote-default",
                "origin/main",
                "--base",
                base,
            ]

            result = subprocess.run(command, capture_output=True, encoding="utf-8", errors="replace")

            self.assertEqual(result.returncode, 0, result.stderr)
            payload = json.loads(result.stdout)
            self.assertEqual(payload["schema"], "gsd-path/bind-initial/v1")
            self.assertEqual(payload["status"], "bound")
            self.assertEqual(
                run_git(repo, "branch", "--show-current").stdout.strip(),
                "gsd-path/M001",
            )
            self.assertEqual(run_git(repo, "rev-parse", "HEAD").stdout.strip(), base)

            retry = subprocess.run(command, capture_output=True, encoding="utf-8", errors="replace")
            self.assertEqual(retry.returncode, 0, retry.stderr)
            self.assertEqual(json.loads(retry.stdout)["status"], "already-bound")

    def bind_initial(self, repo: Path, remote_default: str, base: str):
        return subprocess.run(
            [sys.executable, str(PIPELINE_GIT), "bind-initial", "--repo", str(repo),
             "--branch", "gsd-path/M001", "--remote-default", remote_default, "--base", base],
            capture_output=True, encoding="utf-8", errors="replace",
        )

    def test_bind_initial_binds_at_the_default_branch_state_records(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, repo, base = make_remote_repo(tmp, "master")
            run_git(repo, "remote", "set-head", "origin", "master")
            detect_project.initialize(repo, ROOT / "skills/gsd-path/templates/state.md")
            self.assertEqual(pipeline_state.load_state(repo)[0].default_branch, "master")

            wrong = self.bind_initial(repo, "origin/main", base)
            self.assertEqual(wrong.returncode, 1)
            self.assertIn("remote default must be origin/master, got origin/main", wrong.stderr)
            self.assertEqual(run_git(repo, "branch", "--show-current").stdout.strip(), "master")

            result = self.bind_initial(repo, "origin/master", base)

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout)["status"], "bound")
            self.assertEqual(
                run_git(repo, "branch", "--show-current").stdout.strip(), "gsd-path/M001"
            )
            self.assertEqual(run_git(repo, "rev-parse", "HEAD").stdout.strip(), base)

    def test_bind_initial_binds_at_a_default_branch_named_like_a_remote_ref(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, repo, base = make_remote_repo(tmp, "origin/trunk")
            run_git(repo, "remote", "set-head", "origin", "origin/trunk")
            detect_project.initialize(repo, ROOT / "skills/gsd-path/templates/state.md")
            self.assertEqual(pipeline_state.load_state(repo)[0].default_branch, "origin/trunk")

            result = self.bind_initial(repo, "origin/origin/trunk", base)

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(
                run_git(repo, "branch", "--show-current").stdout.strip(), "gsd-path/M001"
            )
            self.assertEqual(run_git(repo, "rev-parse", "HEAD").stdout.strip(), base)

    def test_bind_initial_treats_state_without_default_branch_as_main(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, repo, base = make_remote_repo(tmp)
            run_git(repo, "push", "origin", "main:master")
            run_git(repo, "fetch", "origin")
            detect_project.initialize(repo, ROOT / "skills/gsd-path/templates/state.md")
            path = repo / ".project/STATE.md"
            legacy = "".join(
                line for line in path.read_text(encoding="utf-8").splitlines(keepends=True)
                if not line.startswith("default_branch:")
            )
            path.write_bytes(legacy.encode("utf-8"))
            self.assertNotIn("default_branch", legacy)

            wrong = self.bind_initial(repo, "origin/master", base)
            self.assertEqual(wrong.returncode, 1)
            self.assertIn("remote default must be origin/main, got origin/master", wrong.stderr)

            result = self.bind_initial(repo, "origin/main", base)
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_bind_next_binds_from_the_default_branch_state_records(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            main, primary, ship, landing = ship_then_forge_deletes_branch(
                tmp, "external-landing", "master"
            )
            publish_milestone_tag(
                main,
                integration.external_landing_tag_message("001-first", ship, landing),
                landing,
            )
            run_git(primary, "fetch", "origin")

            wrong = bind_next_after_missing_previous(primary, ship, landing, "origin/main")
            self.assertEqual(wrong.returncode, 1)
            self.assertIn("remote default must be origin/master, got origin/main", wrong.stderr)

            result = bind_next_after_missing_previous(primary, ship, landing, "origin/master")

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout)["status"], "bound")
            self.assertEqual(
                run_git(primary, "branch", "--show-current").stdout.strip(), "gsd-path/M002"
            )
            self.assertEqual(run_git(primary, "rev-parse", "HEAD").stdout.strip(), landing)
            # The bind-next journal names origin/master; status must accept it.
            status = subprocess.run(
                [sys.executable, str(PIPELINE_GIT.with_name("pipeline_state.py")),
                 "status", "--repo", str(primary)],
                capture_output=True, encoding="utf-8", errors="replace",
            )
            self.assertEqual(status.returncode, 0, status.stderr)

    def test_bind_initial_rejects_dirty_or_stale_worktree(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, repo, base = make_remote_repo(tmp)
            with self.assertRaisesRegex(
                pipeline_git.PipelineGitError,
                "full commit SHA",
            ):
                pipeline_git.bind_initial_milestone_branch(
                    repo,
                    "gsd-path/M001",
                    "origin/main",
                    base[:12],
                )
            (repo / "untracked.txt").write_bytes("dirty\n".encode("utf-8"))
            with self.assertRaisesRegex(
                pipeline_git.PipelineGitError,
                "not clean",
            ):
                pipeline_git.bind_initial_milestone_branch(
                    repo,
                    "gsd-path/M001",
                    "origin/main",
                    base,
                )
            (repo / "untracked.txt").unlink()
            (repo / "second.txt").write_bytes("ahead\n".encode("utf-8"))
            run_git(repo, "add", "second.txt")
            run_git(repo, "commit", "-m", "ahead")
            with self.assertRaisesRegex(
                pipeline_git.PipelineGitError,
                "not at origin/main",
            ):
                pipeline_git.bind_initial_milestone_branch(
                    repo,
                    "gsd-path/M001",
                    "origin/main",
                    base,
                )

    def test_bind_initial_rejects_branch_owned_by_another_worktree(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, repo, base = make_remote_repo(tmp)
            other = Path(tmp) / "other"
            run_git(
                repo,
                "worktree",
                "add",
                "-b",
                "gsd-path/M001",
                str(other),
                base,
            )

            with self.assertRaisesRegex(
                pipeline_git.PipelineGitError,
                "another worktree",
            ):
                pipeline_git.bind_initial_milestone_branch(
                    repo,
                    "gsd-path/M001",
                    "origin/main",
                    base,
                )

    def test_bind_initial_rejects_stale_fetched_default(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            origin, repo, base = make_remote_repo(tmp)
            other = Path(tmp) / "other-clone"
            run_git(Path(tmp), "clone", str(origin), str(other))
            run_git(other, "config", "user.name", "GSD Path Test")
            run_git(other, "config", "user.email", "test@example.com")
            (other / "remote.txt").write_bytes("new remote head\n".encode("utf-8"))
            run_git(other, "add", "remote.txt")
            run_git(other, "commit", "-m", "advance remote")
            run_git(other, "push", "origin", "main")

            with self.assertRaisesRegex(
                pipeline_git.PipelineGitError,
                "stale relative to origin",
            ):
                pipeline_git.bind_initial_milestone_branch(
                    repo,
                    "gsd-path/M001",
                    "origin/main",
                    base,
                )

    def test_bind_initial_rejects_remote_branch_collision(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, repo, base = make_remote_repo(tmp)
            run_git(repo, "branch", "gsd-path/M001", base)
            run_git(repo, "push", "origin", "gsd-path/M001")

            with self.assertRaisesRegex(
                pipeline_git.PipelineGitError,
                "on origin",
            ):
                pipeline_git.bind_initial_milestone_branch(
                    repo,
                    "gsd-path/M001",
                    "origin/main",
                    base,
                )

    def test_retire_previous_branch_leases_remote_before_local_delete(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, repo, ship = make_remote_repo(tmp)
            run_git(repo, "branch", "gsd-path/M001", ship)
            run_git(repo, "push", "origin", "gsd-path/M001")
            run_git(repo, "switch", "-c", "gsd-path/M002", ship)
            calls: list[tuple[str, ...]] = []
            original = pipeline_git._run_git

            def recording_run_git(
                target: Path,
                *arguments: str,
                check: bool = True,
            ) -> subprocess.CompletedProcess[str]:
                calls.append(arguments)
                return original(target, *arguments, check=check)

            with mock.patch.object(pipeline_git, "_run_git", side_effect=recording_run_git):
                pipeline_git.retire_previous_branch(
                    repo,
                    "gsd-path/M001",
                    ship,
                )

            remote_delete = next(
                index
                for index, arguments in enumerate(calls)
                if arguments[:2] == ("push", f"--force-with-lease=refs/heads/gsd-path/M001:{ship}")
            )
            local_delete = next(
                index
                for index, arguments in enumerate(calls)
                if arguments[:2] == ("branch", "-d")
            )
            self.assertLess(remote_delete, local_delete)

    def test_bind_next_rejects_unjournaled_target_branch_adoption(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, repo, ship, integrate = make_integrated_milestone(tmp)
            run_git(repo, "switch", "-c", "gsd-path/M002", integrate)

            with self.assertRaisesRegex(
                pipeline_git.PipelineGitError,
                "no matching bind-next journal",
            ):
                pipeline_git.bind_next_milestone_branch(
                    repo,
                    "gsd-path/M002",
                    "gsd-path/M001",
                    ship,
                    "origin/main",
                    integrate,
                    integrate,
                )

    def test_bind_next_resumes_after_switch_from_matching_journal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, repo, ship, integrate = make_integrated_milestone(tmp)
            with mock.patch.object(
                pipeline_git,
                "retire_previous_branch",
                side_effect=pipeline_git.PipelineGitError("simulated interruption"),
            ):
                with self.assertRaisesRegex(
                    pipeline_git.PipelineGitError,
                    "simulated interruption",
                ):
                    pipeline_git.bind_next_milestone_branch(
                        repo,
                        "gsd-path/M002",
                        "gsd-path/M001",
                        ship,
                        "origin/main",
                        integrate,
                        integrate,
                    )

            self.assertEqual(
                run_git(repo, "branch", "--show-current").stdout.strip(),
                "gsd-path/M002",
            )
            journal = pipeline_git.bind_next_journal_path(repo, "gsd-path/M002")
            self.assertEqual(
                json.loads(journal.read_text(encoding="utf-8"))["stage"],
                "switched",
            )

            result = pipeline_git.bind_next_milestone_branch(
                repo,
                "gsd-path/M002",
                "gsd-path/M001",
                ship,
                "origin/main",
                integrate,
                integrate,
            )

            self.assertEqual(result["status"], "already-bound")
            self.assertEqual(
                json.loads(journal.read_text(encoding="utf-8"))["stage"],
                "retired",
            )

    def test_retired_bind_next_journal_is_ignored_by_cli_status_and_route_when_stale(self) -> None:
        fixture = archive_tests.ArchiveMilestoneTests()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "primary"
            repo.mkdir()
            remote = root / "origin.git"
            fixture.make_publishable_bound_repo(repo, remote)
            archive, ship = fixture.ship_bound(repo)
            pushed = fixture.git(repo, "push", "-q", "origin", "gsd-path/M001")
            self.assertEqual(pushed.returncode, 0, pushed.stderr)
            integrate = fixture.integrate_bound(repo, archive, ship)
            published_main = fixture.git(
                repo, "push", "-q", "origin", f"{integrate}:refs/heads/main"
            )
            self.assertEqual(published_main.returncode, 0, published_main.stderr)
            published_tag = fixture.git(
                repo, "push", "-q", "origin", f"milestone/{archive}"
            )
            self.assertEqual(published_tag.returncode, 0, published_tag.stderr)

            bound = pipeline_git.bind_next_milestone_branch(
                repo,
                "gsd-path/M002",
                "gsd-path/M001",
                ship,
                "origin/main",
                integrate,
                integrate,
            )
            self.assertEqual(bound["status"], "bound")
            self.assertEqual(
                json.loads(
                    pipeline_git.bind_next_journal_path(repo, "gsd-path/M002").read_text(
                        encoding="utf-8"
                    )
                )["stage"],
                "retired",
            )
            retry_route = pipeline_state.route_state(repo)
            self.assertEqual(retry_route["route"]["action"], "resume-next-handoff")
            self.assertEqual(retry_route["route"]["branch"], "gsd-path/M002")

            run_git(repo, "branch", "-f", "main", integrate)
            run_git(repo, "switch", "main")

            def invoke(command: str) -> dict[str, object]:
                result = subprocess.run(
                    [sys.executable, "-B", str(PIPELINE_STATE), command, "--repo", str(repo)],
                    capture_output=True,
                    encoding="utf-8",
                    errors="replace",
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                return json.loads(result.stdout)

            for target_exists in (True, False):
                with self.subTest(target_exists=target_exists):
                    if not target_exists:
                        run_git(repo, "branch", "-D", "gsd-path/M002")

                    routed = invoke("route")
                    status = invoke("status")

                    self.assertEqual(routed["route"]["action"], "block")
                    self.assertIn("current branch main != STATE.branch gsd-path/M001", routed["route"]["reason"])
                    self.assertEqual(status["completion"]["status"], "verified")
                    self.assertEqual(status["state"]["phase"], "shipped")
                    self.assertEqual(status["state"]["status"], "done")
                    self.assertIsNone(status["journals"]["bind_next"])

    def test_bind_next_migrates_legacy_journal_with_tag_landing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, repo, ship, landing = make_integrated_milestone(tmp)
            tag_name = "milestone/001-first"
            run_git(
                repo,
                "tag",
                "-a",
                "-m",
                "milestone 001-first",
                tag_name,
                landing,
            )
            run_git(repo, "push", "origin", tag_name)
            tag_object = run_git(
                repo,
                "rev-parse",
                f"refs/tags/{tag_name}",
            ).stdout.strip()
            run_git(
                repo,
                "update-ref",
                f"refs/remotes/origin/tags/{tag_name}",
                tag_object,
            )
            journal_path = pipeline_git.bind_next_journal_path(repo, "gsd-path/M002")
            pipeline_git._write_bind_next_journal(
                journal_path,
                {
                    "schema": pipeline_git.LEGACY_BIND_NEXT_JOURNAL_SCHEMA,
                    "repo": str(repo.resolve()),
                    "branch": "gsd-path/M002",
                    "previous_branch": "gsd-path/M001",
                    "ship": ship,
                    "remote_default": "origin/main",
                    "base": landing,
                    "stage": "prepared",
                },
            )

            recovery = pipeline_state.route_state(repo)["route"]
            self.assertEqual(recovery["action"], "resume-next-handoff")
            self.assertEqual(recovery["landing"], landing)
            result = pipeline_git.bind_next_milestone_branch(
                repo,
                "gsd-path/M002",
                "gsd-path/M001",
                ship,
                "origin/main",
                landing,
                landing,
            )

            self.assertEqual(result["landing"], landing)
            migrated = json.loads(journal_path.read_text(encoding="utf-8"))
            self.assertEqual(migrated["schema"], pipeline_git.BIND_NEXT_JOURNAL_SCHEMA)
            self.assertEqual(migrated["landing"], landing)

    def test_bind_next_persists_ownership_before_switch_and_resumes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, repo, ship, integrate = make_integrated_milestone(tmp)
            run_git(repo, "switch", "main")
            (repo / "later.txt").write_bytes("later\n".encode("utf-8"))
            run_git(repo, "add", "later.txt")
            run_git(repo, "commit", "-m", "later main change")
            base = run_git(repo, "rev-parse", "HEAD").stdout.strip()
            run_git(repo, "push", "origin", "main")
            run_git(repo, "switch", "gsd-path/M001")
            original = pipeline_git._run_git

            def interrupt_switch(
                target: Path,
                *arguments: str,
                check: bool = True,
            ) -> subprocess.CompletedProcess[str]:
                if arguments[:3] == ("switch", "--no-track", "-c"):
                    raise pipeline_git.PipelineGitError("simulated switch interruption")
                return original(target, *arguments, check=check)

            with mock.patch.object(
                pipeline_git,
                "_run_git",
                side_effect=interrupt_switch,
            ):
                with self.assertRaisesRegex(
                    pipeline_git.PipelineGitError,
                    "simulated switch interruption",
                ):
                    pipeline_git.bind_next_milestone_branch(
                        repo,
                        "gsd-path/M002",
                        "gsd-path/M001",
                        ship,
                        "origin/main",
                        base,
                        integrate,
                    )

            journal_path = pipeline_git.bind_next_journal_path(
                repo,
                "gsd-path/M002",
            )
            journal = json.loads(journal_path.read_text(encoding="utf-8"))
            self.assertEqual(journal["stage"], "prepared")
            self.assertEqual(journal["base"], base)
            self.assertEqual(journal["landing"], integrate)
            self.assertEqual(
                run_git(repo, "branch", "--show-current").stdout.strip(),
                "gsd-path/M001",
            )

            recovery = pipeline_state.route_state(repo)["route"]
            self.assertEqual(recovery["action"], "resume-next-handoff")
            self.assertEqual(recovery["previous_branch"], "gsd-path/M001")
            self.assertEqual(recovery["base"], base)
            self.assertEqual(recovery["landing"], integrate)

            result = pipeline_git.bind_next_milestone_branch(
                repo,
                str(recovery["branch"]),
                str(recovery["previous_branch"]),
                str(recovery["ship"]),
                str(recovery["remote_default"]),
                str(recovery["base"]),
                str(recovery["landing"]),
            )

            self.assertEqual(result["status"], "bound")
            self.assertEqual(result["base"], base)
            self.assertEqual(result["landing"], integrate)
            self.assertEqual(
                json.loads(journal_path.read_text(encoding="utf-8"))["stage"],
                "retired",
            )

    def test_bind_next_requires_pull_request_tag_after_branch_auto_delete(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            origin = Path(tmp) / "origin.git"
            default_checkout = Path(tmp) / "repo"
            primary = Path(tmp) / "repo-gsd-path"
            run_git(Path(tmp), "init", "--bare", "-b", "main", str(origin))
            run_git(Path(tmp), "init", "-b", "main", str(default_checkout))
            run_git(default_checkout, "config", "user.name", "GSD Path Test")
            run_git(default_checkout, "config", "user.email", "test@example.com")
            (default_checkout / "product.txt").write_bytes("base\n".encode("utf-8"))
            run_git(default_checkout, "add", "product.txt")
            run_git(default_checkout, "commit", "-m", "base")
            run_git(default_checkout, "remote", "add", "origin", str(origin))
            run_git(default_checkout, "push", "-u", "origin", "main")
            run_git(
                default_checkout,
                "worktree",
                "add",
                "-b",
                "gsd-path/M001",
                str(primary),
                "main",
            )

            project = primary / ".project"
            project.mkdir()
            (project / "STATE.md").write_bytes(
                "---\n"
                "pipeline: gsd-path/v2\n"
                "project: demo\n"
                "milestone: first\n"
                "phase: shipped\n"
                "status: done\n"
                "branch: gsd-path/M001\n"
                "archive: .project/archive/001-first/\n"
                "integration_default: pull-request\n"
                "integration: pull-request\n"
                "integration_source: default\n"
                "---\n\n# Project State\n\n## Log\n".encode("utf-8"),
            )
            run_git(primary, "add", ".project/STATE.md")
            run_git(
                primary,
                "commit",
                "-m",
                "ship: M001 — first",
                "-m",
                "Archive: .project/archive/001-first/\nReviewed-HEAD: base",
            )
            m001_ship = run_git(primary, "rev-parse", "HEAD").stdout.strip()
            run_git(primary, "push", "origin", "gsd-path/M001")

            run_git(
                default_checkout,
                "merge",
                "--no-ff",
                "gsd-path/M001",
                "-m",
                "integrate: M001 — merge gsd-path/M001 into main",
                "-m",
                f"Ship: {m001_ship}\nDefault: main\nBranch: gsd-path/M001",
            )
            integrated_main = run_git(
                default_checkout,
                "rev-parse",
                "HEAD",
            ).stdout.strip()
            run_git(default_checkout, "push", "origin", "main")
            run_git(default_checkout, "push", "origin", "--delete", "gsd-path/M001")

            bind_next = [
                sys.executable,
                str(PIPELINE_GIT),
                "bind-next",
                "--repo",
                str(primary),
                "--branch",
                "gsd-path/M002",
                "--previous-branch",
                "gsd-path/M001",
                "--ship",
                m001_ship,
                "--remote-default",
                "origin/main",
                "--base",
                integrated_main,
                "--landing",
                integrated_main,
                "--allow-missing-previous",
            ]
            nested = primary / "nested"
            nested.mkdir()
            with self.assertRaisesRegex(
                pipeline_git.PipelineGitError,
                "worktree root",
            ):
                pipeline_git.bind_next_milestone_branch(
                    nested,
                    "gsd-path/M002",
                    "gsd-path/M001",
                    m001_ship,
                    "origin/main",
                    integrated_main,
                    integrated_main,
                    allow_remote_absent=True,
                )
            nested.rmdir()

            rejected = subprocess.run(
                bind_next,
                capture_output=True,
                encoding="utf-8", errors="replace",
            )
            self.assertEqual(rejected.returncode, 1)
            self.assertIn("pull-request integration proof", rejected.stderr)

            tag_message = (
                "milestone 001-first\n\n"
                "Mode: pull-request\n"
                "Pull-Request: https://github.com/open-gsd/demo/pull/7\n"
                f"Ship: {m001_ship}\n"
                f"Landing: {integrated_main}"
            )
            run_git(
                default_checkout,
                "tag",
                "-a",
                "-m",
                tag_message,
                "milestone/001-first",
                integrated_main,
            )
            run_git(default_checkout, "push", "origin", "milestone/001-first")

            result = subprocess.run(
                bind_next,
                capture_output=True,
                encoding="utf-8", errors="replace",
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout)["status"], "bound")
            self.assertEqual(
                run_git(primary, "branch", "--show-current").stdout.strip(),
                "gsd-path/M002",
            )
            self.assertEqual(
                run_git(primary, "rev-parse", "HEAD").stdout.strip(),
                integrated_main,
            )
            retired_local = subprocess.run(
                ["git", "-C", str(primary), "show-ref", "--verify", "--quiet",
                 "refs/heads/gsd-path/M001"],
                capture_output=True,
                encoding="utf-8", errors="replace",
            )
            self.assertEqual(retired_local.returncode, 1, "gsd-path/M001 not retired")
            self.assertEqual(
                run_git(default_checkout, "branch", "--show-current").stdout.strip(),
                "main",
            )
            self.assertEqual(
                run_git(default_checkout, "rev-parse", "HEAD").stdout.strip(),
                integrated_main,
            )

            retry = subprocess.run(bind_next, capture_output=True, encoding="utf-8", errors="replace")
            self.assertEqual(retry.returncode, 0, retry.stderr)
            self.assertEqual(json.loads(retry.stdout)["status"], "already-bound")

            run_git(origin, "update-ref", "refs/heads/main", m001_ship)
            stale_retry = subprocess.run(bind_next, capture_output=True, encoding="utf-8", errors="replace")
            self.assertEqual(stale_retry.returncode, 1)
            self.assertIn("stale relative to origin", stale_retry.stderr)
            run_git(origin, "update-ref", "refs/heads/main", integrated_main)

            run_git(primary, "push", "origin", "gsd-path/M002")
            run_git(
                primary,
                "update-ref",
                "-d",
                "refs/remotes/origin/gsd-path/M002",
            )
            collision_retry = subprocess.run(bind_next, capture_output=True, encoding="utf-8", errors="replace")
            self.assertEqual(collision_retry.returncode, 1)
            self.assertIn("refs/heads/gsd-path/M002 on origin", collision_retry.stderr)
            run_git(primary, "push", "origin", "--delete", "gsd-path/M002")

            (primary / "untracked.txt").write_bytes("dirty\n".encode("utf-8"))
            dirty_retry = subprocess.run(bind_next, capture_output=True, encoding="utf-8", errors="replace")
            self.assertEqual(dirty_retry.returncode, 1)
            self.assertIn("primary worktree is not clean", dirty_retry.stderr)

    def test_bind_next_accepts_tagged_rebase_merge_landing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            origin = Path(tmp) / "origin.git"
            default_checkout = Path(tmp) / "repo"
            primary = Path(tmp) / "repo-gsd-path"
            run_git(Path(tmp), "init", "--bare", "-b", "main", str(origin))
            run_git(Path(tmp), "init", "-b", "main", str(default_checkout))
            run_git(default_checkout, "config", "user.name", "GSD Path Test")
            run_git(default_checkout, "config", "user.email", "test@example.com")
            (default_checkout / "product.txt").write_bytes(b"base\n")
            run_git(default_checkout, "add", "product.txt")
            run_git(default_checkout, "commit", "-m", "base")
            run_git(default_checkout, "remote", "add", "origin", str(origin))
            run_git(default_checkout, "push", "-u", "origin", "main")
            run_git(default_checkout, "worktree", "add", "-b", "gsd-path/M001", str(primary), "main")
            project = primary / ".project"
            project.mkdir()
            (project / "STATE.md").write_bytes(
                b"---\npipeline: gsd-path/v2\nproject: demo\nmilestone: first\nphase: shipped\n"
                b"status: done\nbranch: gsd-path/M001\narchive: .project/archive/001-first/\n"
                b"integration_default: pull-request\nintegration: pull-request\n"
                b"integration_source: default\n---\n\n# Project State\n\n## Log\n"
            )
            run_git(primary, "add", ".project/STATE.md")
            run_git(primary, "commit", "-m", "ship: M001 — first",
                    "-m", "Archive: .project/archive/001-first/\nReviewed-HEAD: base")
            m001_ship = run_git(primary, "rev-parse", "HEAD").stdout.strip()
            run_git(primary, "push", "origin", "gsd-path/M001")

            # A forge rebase merge: main moved, then the ship commit is replayed onto it.
            (default_checkout / "upstream.txt").write_bytes(b"upstream\n")
            run_git(default_checkout, "add", "upstream.txt")
            run_git(default_checkout, "commit", "-m", "upstream")
            run_git(default_checkout, "cherry-pick", m001_ship)
            landing = run_git(default_checkout, "rev-parse", "HEAD").stdout.strip()
            run_git(default_checkout, "push", "origin", "main")

            bind_next = [
                sys.executable, str(PIPELINE_GIT), "bind-next", "--repo", str(primary),
                "--branch", "gsd-path/M002", "--previous-branch", "gsd-path/M001",
                "--ship", m001_ship, "--remote-default", "origin/main",
                "--base", landing, "--landing", landing,
            ]
            run_git(primary, "fetch", "origin")
            untagged = subprocess.run(bind_next, capture_output=True, encoding="utf-8", errors="replace")
            self.assertEqual(untagged.returncode, 1)
            self.assertIn("pull-request integration proof", untagged.stderr)

            run_git(
                default_checkout, "tag", "-a", "milestone/001-first", landing, "-m",
                "milestone 001-first\n\nMode: pull-request\n"
                "Pull-Request: https://github.com/open-gsd/demo/pull/7\n"
                f"Ship: {m001_ship}\nLanding: {landing}",
            )
            run_git(default_checkout, "push", "origin", "milestone/001-first")
            run_git(primary, "fetch", "origin", "--tags")

            result = subprocess.run(bind_next, capture_output=True, encoding="utf-8", errors="replace")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout)["landing"], landing)
            self.assertEqual(run_git(primary, "branch", "--show-current").stdout.strip(), "gsd-path/M002")
            for repo in (primary, origin):
                retired = subprocess.run(
                    ["git", "-C", str(repo), "show-ref", "--verify", "--quiet", "refs/heads/gsd-path/M001"],
                    capture_output=True,
                )
                self.assertEqual(retired.returncode, 1, f"gsd-path/M001 not retired in {repo}")
            # The router re-reads the retired journal and must accept the rebase landing too.
            routed = pipeline_state.route_state(primary)
            self.assertEqual(routed["route"]["action"], "resume-next-handoff", routed)

    def test_rebase_landing_tree_must_match_when_main_did_not_move(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            run_git(repo, "init", "-b", "main")
            run_git(repo, "config", "user.name", "GSD Path Test")
            run_git(repo, "config", "user.email", "test@example.com")
            (repo / "f.txt").write_bytes(b"base\n")
            run_git(repo, "add", "f.txt")
            run_git(repo, "commit", "-m", "base")

            def commit_on_base(branch: str, text: bytes) -> str:
                run_git(repo, "switch", "-q", "-c", branch, "main")
                (repo / "f.txt").write_bytes(text)
                run_git(repo, "commit", "-q", "-am", branch)
                return run_git(repo, "rev-parse", "HEAD").stdout.strip()

            ship = commit_on_base("ship", b"base\na = 1\n")
            replay = commit_on_base("replay", b"base\na = 1\n")
            spaced = commit_on_base("spaced", b"base\na =  1\n")
            self.assertIsNone(pipeline_git._common.rebase_landing_problem(repo, ship, replay))
            self.assertEqual(
                pipeline_git._common.rebase_landing_problem(repo, ship, spaced),
                "rebased tree differs from the ship tree",
            )

    def test_updated_head_accepts_only_mechanical_default_branch_merges(self) -> None:
        # Issue #605: GitHub "Update branch" merges the default branch into
        # the PR head; nothing else may ride in on that head.
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            run_git(repo, "init", "-b", "main")
            run_git(repo, "config", "user.name", "GSD Path Test")
            run_git(repo, "config", "user.email", "test@example.com")
            (repo / "f.txt").write_bytes(b"base\n")
            run_git(repo, "add", "f.txt")
            run_git(repo, "commit", "-m", "base")

            def commit(parent: str, name: str) -> str:
                run_git(repo, "switch", "-q", "--detach", parent)
                (repo / f"{name}.txt").write_bytes(f"{name}\n".encode("utf-8"))
                run_git(repo, "add", f"{name}.txt")
                run_git(repo, "commit", "-q", "-m", name)
                return run_git(repo, "rev-parse", "HEAD").stdout.strip()

            ship = commit("main", "ship")
            upstream = commit("main", "upstream")
            later = commit(upstream, "later")
            side = commit("main", "side")
            update = forge_merge(repo, ship, upstream, "update")
            twice = forge_merge(repo, update, later, "update again")
            problem = pipeline_git._common.updated_head_problem
            self.assertIsNone(problem(repo, ship, ship, later))
            self.assertIsNone(problem(repo, ship, update, upstream))
            self.assertIsNone(problem(repo, ship, twice, later))
            refused = {
                "merge is not yet on the default branch": problem(repo, ship, twice, upstream),
                "reversed parents": problem(repo, ship, forge_merge(repo, upstream, ship, "x"), later),
                "extra commit": problem(repo, ship, forge_merge(repo, commit(ship, "extra"), upstream, "x"), later),
                "side branch": problem(repo, ship, forge_merge(repo, ship, side, "x"), later),
                "hand-edited": problem(
                    repo, ship, forge_merge(repo, ship, upstream, "x", tree=f"{ship}^{{tree}}"), later
                ),
                "not after ship": problem(repo, ship, upstream, later),
                "commit after the update": problem(repo, ship, commit(update, "after"), upstream),
                "octopus update": problem(
                    repo,
                    ship,
                    run_git(
                        repo, "commit-tree",
                        run_git(repo, "merge-tree", "--write-tree", ship, later).stdout.splitlines()[0],
                        "-p", ship, "-p", upstream, "-p", later, "-m", "octopus",
                    ).stdout.strip(),
                    later,
                ),
            }
            # A conflicting update whose resolution kept one side: merge-tree
            # exits 1, which is refused like any tree it cannot reproduce.
            run_git(repo, "switch", "-q", "--detach", "main")
            (repo / "f.txt").write_bytes(b"ship side\n")
            run_git(repo, "commit", "-q", "-am", "ship side")
            ship_side = run_git(repo, "rev-parse", "HEAD").stdout.strip()
            run_git(repo, "switch", "-q", "--detach", "main")
            (repo / "f.txt").write_bytes(b"main side\n")
            run_git(repo, "commit", "-q", "-am", "main side")
            main_side = run_git(repo, "rev-parse", "HEAD").stdout.strip()
            conflicted = subprocess.run(
                ["git", "-C", str(repo), "merge-tree", "--write-tree", ship_side, main_side],
                capture_output=True,
            )
            self.assertEqual(conflicted.returncode, 1)
            resolved = forge_merge(repo, ship_side, main_side, "x", tree=f"{ship_side}^{{tree}}")
            refused["conflicting merge"] = problem(repo, ship_side, resolved, main_side)
            for name, found in refused.items():
                with self.subTest(name):
                    self.assertIsInstance(found, str)

    def test_bind_next_accepts_updated_branch_landing_after_branch_auto_delete(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            main, primary, ship, head, landing = ship_then_update_branch_and_merge(tmp)
            run_git(main, "push", "origin", "--delete", "gsd-path/M001")
            publish_milestone_tag(
                main,
                integration.pull_request_tag_message(
                    "001-first", "https://github.com/open-gsd/demo/pull/7", ship, landing
                ),
                landing,
            )

            result = bind_next_after_missing_previous(primary, ship, landing)

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout)["landing"], landing)
            self.assertEqual(
                run_git(primary, "branch", "--show-current").stdout.strip(), "gsd-path/M002"
            )

    def test_bind_next_retires_bound_branch_left_at_the_updated_head(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            main, primary, ship, head, landing = ship_then_update_branch_and_merge(tmp)
            origin = Path(tmp) / "origin.git"
            publish_milestone_tag(
                main,
                integration.pull_request_tag_message(
                    "001-first", "https://github.com/open-gsd/demo/pull/7", ship, landing
                ),
                landing,
            )

            result = subprocess.run(
                bind_next_command(primary, ship, landing),
                capture_output=True, encoding="utf-8", errors="replace",
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(
                run_git(primary, "branch", "--show-current").stdout.strip(), "gsd-path/M002"
            )
            for repo in (primary, origin):
                retired = subprocess.run(
                    ["git", "-C", str(repo), "show-ref", "--verify", "--quiet",
                     "refs/heads/gsd-path/M001"],
                    capture_output=True,
                )
                self.assertEqual(retired.returncode, 1, f"gsd-path/M001 not retired in {repo}")

    def test_bind_next_refuses_a_hand_edited_update_merge(self) -> None:
        for deleted, expected in (
            (True, "pull-request integration proof has invalid merge topology"),
            (False, None),
        ):
            with self.subTest(deleted=deleted), tempfile.TemporaryDirectory() as tmp:
                main, primary, ship, head, landing = ship_then_update_branch_and_merge(
                    tmp, hand_edited=True
                )
                if deleted:
                    run_git(main, "push", "origin", "--delete", "gsd-path/M001")
                publish_milestone_tag(
                    main,
                    integration.pull_request_tag_message(
                        "001-first", "https://github.com/open-gsd/demo/pull/7", ship, landing
                    ),
                    landing,
                )
                extra = ("--allow-missing-previous",) if deleted else ()

                result = subprocess.run(
                    bind_next_command(primary, ship, landing, *extra),
                    capture_output=True, encoding="utf-8", errors="replace",
                )

                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn(
                    expected or f"origin/gsd-path/M001 moved after ship: {head} != {ship}",
                    result.stderr,
                )
                self.assertEqual(
                    run_git(primary, "branch", "--show-current").stdout.strip(), "gsd-path/M001"
                )

    def test_bind_next_rejects_direct_state_with_forged_pr_tag(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            origin = Path(tmp) / "origin.git"
            main = Path(tmp) / "repo"
            primary = Path(tmp) / "repo-gsd-path"
            run_git(Path(tmp), "init", "--bare", "-b", "main", str(origin))
            run_git(Path(tmp), "init", "-b", "main", str(main))
            run_git(main, "config", "user.name", "GSD Path Test")
            run_git(main, "config", "user.email", "test@example.com")
            (main / "product.txt").write_bytes("base\n".encode("utf-8"))
            run_git(main, "add", "product.txt")
            run_git(main, "commit", "-m", "base")
            run_git(main, "remote", "add", "origin", str(origin))
            run_git(main, "push", "-u", "origin", "main")
            run_git(
                main,
                "worktree",
                "add",
                "-b",
                "gsd-path/M001",
                str(primary),
                "main",
            )
            project = primary / ".project"
            project.mkdir()
            (project / "STATE.md").write_bytes(
                "---\n"
                "pipeline: gsd-path/v2\n"
                "project: demo\n"
                "milestone: first\n"
                "phase: shipped\n"
                "status: done\n"
                "branch: gsd-path/M001\n"
                "archive: .project/archive/001-first/\n"
                "integration_default: direct\n"
                "integration: direct\n"
                "integration_source: default\n"
                "---\n\n# Project State\n\n## Log\n".encode("utf-8"),
            )
            run_git(primary, "add", ".project/STATE.md")
            run_git(primary, "commit", "-m", "ship: M001 — first")
            ship = run_git(primary, "rev-parse", "HEAD").stdout.strip()
            run_git(primary, "push", "origin", "gsd-path/M001")
            run_git(main, "merge", "--no-ff", "gsd-path/M001", "-m", "direct merge")
            landing = run_git(main, "rev-parse", "HEAD").stdout.strip()
            run_git(main, "push", "origin", "main")
            run_git(main, "push", "origin", "--delete", "gsd-path/M001")
            tag_message = (
                "milestone 001-first\n\n"
                "Mode: pull-request\n"
                "Pull-Request: https://github.com/open-gsd/demo/pull/7\n"
                f"Ship: {ship}\n"
                f"Landing: {landing}"
            )
            run_git(
                main,
                "tag",
                "-a",
                "-m",
                tag_message,
                "milestone/001-first",
                landing,
            )
            run_git(main, "push", "origin", "milestone/001-first")

            result = subprocess.run(
                [
                    sys.executable,
                    str(PIPELINE_GIT),
                    "bind-next",
                    "--repo",
                    str(primary),
                    "--branch",
                    "gsd-path/M002",
                    "--previous-branch",
                    "gsd-path/M001",
                    "--ship",
                    ship,
                    "--remote-default",
                    "origin/main",
                    "--base",
                    landing,
                    "--landing",
                    landing,
                    "--allow-missing-previous",
                ],
                capture_output=True,
                encoding="utf-8", errors="replace",
            )

            self.assertEqual(result.returncode, 1)
            self.assertIn("shipped integration mode is not pull-request", result.stderr)

    def test_bind_next_accepts_external_landing_tag_after_forge_deletes_branch(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            main, primary, ship, landing = ship_then_forge_deletes_branch(
                tmp, "external-landing"
            )

            untagged = bind_next_after_missing_previous(primary, ship, landing)
            self.assertEqual(untagged.returncode, 1)
            self.assertIn(
                "external-landing integration proof is incomplete", untagged.stderr
            )

            publish_milestone_tag(
                main,
                integration.external_landing_tag_message("001-first", ship, landing),
                landing,
            )
            result = bind_next_after_missing_previous(primary, ship, landing)

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout)["status"], "bound")
            self.assertEqual(
                run_git(primary, "branch", "--show-current").stdout.strip(),
                "gsd-path/M002",
            )
            self.assertEqual(
                run_git(primary, "rev-parse", "HEAD").stdout.strip(), landing
            )
            retired_local = subprocess.run(
                ["git", "-C", str(primary), "show-ref", "--verify", "--quiet",
                 "refs/heads/gsd-path/M001"],
                capture_output=True,
                encoding="utf-8", errors="replace",
            )
            self.assertEqual(retired_local.returncode, 1, "gsd-path/M001 not retired")

    def test_bind_next_rejects_milestone_tag_that_does_not_prove_state_mode(
        self,
    ) -> None:
        other_sha = "0" * 40
        cases = {
            "tag names another ship": (
                "external-landing",
                lambda ship, landing: integration.external_landing_tag_message(
                    "001-first", other_sha, landing
                ),
                "external-landing integration proof does not match shipped state",
            ),
            "tag names another mode": (
                "external-landing",
                lambda ship, landing: integration.external_landing_tag_message(
                    "001-first", ship, landing
                ).replace("Mode: external-landing", "Mode: pull-request"),
                "external-landing integration proof does not match shipped state",
            ),
            "external-landing tag under pull-request state": (
                "pull-request",
                lambda ship, landing: integration.external_landing_tag_message(
                    "001-first", ship, landing
                ),
                "pull-request integration proof is incomplete",
            ),
        }
        for name, (mode, tag_message, expected) in cases.items():
            with self.subTest(name), tempfile.TemporaryDirectory() as tmp:
                main, primary, ship, landing = ship_then_forge_deletes_branch(tmp, mode)
                publish_milestone_tag(main, tag_message(ship, landing), landing)

                result = bind_next_after_missing_previous(primary, ship, landing)

                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn(expected, result.stderr)
                self.assertEqual(
                    run_git(primary, "branch", "--show-current").stdout.strip(),
                    "gsd-path/M001",
                )

    def test_bind_next_retires_previous_branch_on_origin(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            origin = Path(tmp) / "origin.git"
            default_checkout = Path(tmp) / "repo"
            primary = Path(tmp) / "repo-gsd-path"
            run_git(Path(tmp), "init", "--bare", "-b", "main", str(origin))
            run_git(Path(tmp), "init", "-b", "main", str(default_checkout))
            run_git(default_checkout, "config", "user.name", "GSD Path Test")
            run_git(default_checkout, "config", "user.email", "test@example.com")
            (default_checkout / "product.txt").write_bytes("base\n".encode("utf-8"))
            run_git(default_checkout, "add", "product.txt")
            run_git(default_checkout, "commit", "-m", "base")
            run_git(
                default_checkout,
                "worktree",
                "add",
                "-b",
                "gsd-path/M001",
                str(primary),
                "main",
            )

            project = primary / ".project"
            project.mkdir()
            (project / "STATE.md").write_bytes("status: shipped\n".encode("utf-8"))
            run_git(primary, "add", ".project/STATE.md")
            run_git(
                primary,
                "commit",
                "-m",
                "ship: M001 — first",
                "-m",
                "Archive: .project/archive/001-first/\nReviewed-HEAD: base",
            )
            m001_ship = run_git(primary, "rev-parse", "HEAD").stdout.strip()

            run_git(
                default_checkout,
                "merge",
                "--no-ff",
                "gsd-path/M001",
                "-m",
                "integrate: M001 — merge gsd-path/M001 into main",
                "-m",
                f"Ship: {m001_ship}\nDefault: main\nBranch: gsd-path/M001",
            )
            integrated_main = run_git(
                default_checkout,
                "rev-parse",
                "HEAD",
            ).stdout.strip()
            run_git(default_checkout, "remote", "add", "origin", str(origin))
            run_git(default_checkout, "push", "origin", "main")
            run_git(primary, "push", "origin", "gsd-path/M001")

            bind_next = [
                sys.executable,
                str(PIPELINE_GIT),
                "bind-next",
                "--repo",
                str(primary),
                "--branch",
                "gsd-path/M002",
                "--previous-branch",
                "gsd-path/M001",
                "--ship",
                m001_ship,
                "--remote-default",
                "origin/main",
                "--base",
                integrated_main,
                "--landing",
                integrated_main,
            ]
            run_git(
                origin,
                "update-ref",
                "refs/heads/gsd-path/M001",
                integrated_main,
            )
            moved = subprocess.run(bind_next, capture_output=True, encoding="utf-8", errors="replace")
            self.assertEqual(moved.returncode, 1)
            self.assertIn("origin/gsd-path/M001 moved after ship", moved.stderr)
            self.assertEqual(
                run_git(primary, "branch", "--show-current").stdout.strip(),
                "gsd-path/M001",
            )
            run_git(
                origin,
                "update-ref",
                "refs/heads/gsd-path/M001",
                m001_ship,
            )
            result = subprocess.run(bind_next, capture_output=True, encoding="utf-8", errors="replace")

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(
                run_git(primary, "branch", "--show-current").stdout.strip(),
                "gsd-path/M002",
            )
            for ref in (
                f"refs/heads/gsd-path/M001",
                f"refs/remotes/origin/gsd-path/M001",
            ):
                gone = subprocess.run(
                    ["git", "-C", str(primary), "show-ref", "--verify", "--quiet", ref],
                    capture_output=True,
                    encoding="utf-8", errors="replace",
                )
                self.assertEqual(gone.returncode, 1, f"{ref} not retired")
            remote_gone = subprocess.run(
                ["git", "-C", str(origin), "show-ref", "--verify", "--quiet",
                 "refs/heads/gsd-path/M001"],
                capture_output=True,
                encoding="utf-8", errors="replace",
            )
            self.assertEqual(remote_gone.returncode, 1, "origin branch not retired")
            self.assertEqual(
                run_git(origin, "rev-parse", "refs/heads/main").stdout.strip(),
                integrated_main,
            )

            retry = subprocess.run(bind_next, capture_output=True, encoding="utf-8", errors="replace")
            self.assertEqual(retry.returncode, 0, retry.stderr)

    def test_branch_worktrees_parses_legacy_porcelain(self) -> None:
        output = (
            "worktree /tmp/main\n"
            "branch refs/heads/main\n"
            "HEAD abc\n"
            "\n"
            "worktree /tmp/task\n"
            "branch refs/heads/gsd-path-task/T001\n"
        )
        worktrees = pipeline_git.branch_worktrees_from_porcelain(output, nul_separated=False)
        self.assertEqual(set(worktrees), {"main", "gsd-path-task/T001"})


if __name__ == "__main__":
    unittest.main()
