import contextlib
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Optional, Sequence, Tuple
from unittest import mock

from scripts import check_task_briefs
from tests._platform import requires_symlink


CONTRACT = "- `render(name: str) -> str` in `src/app.py` returns the greeting."

PLAN_WAVE = (
    "# Plan — {title}\n\n"
    "## Wave 1 — Deliver the module\n\n"
    "Goal: Deliver the module\n"
    "Review depth: full\n"
)

TASK_TEMPLATE = """---
id: {task_id}
title: Demo task {task_id}
wave: 1
deps: []
status: pending
agent: null
base: null
worktree: null
task_branch: null
files:
{files_block}
---

# {task_id} — demo

## Context

{context}

## Approach

{approach}

## Interface contract

{contract}

## Intent coverage

- None

## Acceptance criteria

1. The demo behavior holds.

## Verify

```bash
{verify}
```

## Log

- 2026-08-11 — created by planner
"""


def git(root: Path, *arguments: str) -> str:
    result = subprocess.run(
        ("git", "-C", str(root), *arguments),
        encoding="utf-8", errors="replace",
        capture_output=True,
        check=True,
    )
    return result.stdout.strip()


class TaskBriefTests(unittest.TestCase):
    def write(self, root: Path, relative: str, content: str) -> None:
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content.encode("utf-8"))

    def init_repo(self, root: Path) -> None:
        git(root, "init")
        git(root, "config", "user.email", "test@example.test")
        git(root, "config", "user.name", "Test")
        self.write(root, "src/app.py", "def render(name):\n    return name\n")
        self.write(root, "tests/test_app.py", "import unittest\n")
        self.write(root, "scripts/check.sh", "#!/bin/sh\nexit 0\n")

    def commit(self, root: Path) -> str:
        git(root, "add", ".")
        git(root, "commit", "-m", "layer base")
        return git(root, "rev-parse", "HEAD")

    def write_task(
        self,
        root: Path,
        task_id: str,
        *,
        files: Sequence[str] = ("src/app.py",),
        contract: str = CONTRACT,
        context: str = "The task extends `src/app.py` and adds `tests/test_new.py`.",
        approach: str = "- Keep `tests/test_app.py` green.",
        verify: str = "set -e\npython3 tests/test_app.py\nbash ./scripts/check.sh tests/test_app.py",
        slug: Optional[str] = None,
    ) -> None:
        files_block = "\n".join(f"  - {entry}" for entry in files)
        self.write(
            root,
            f".project/tasks/{task_id}-{slug or 'demo'}.md",
            TASK_TEMPLATE.format(
                task_id=task_id,
                files_block=files_block,
                context=context,
                approach=approach,
                contract=contract,
                verify=verify,
            ),
        )

    def write_happy_tasks(self, root: Path) -> None:
        self.write_task(root, "T001", files=("src/app.py", "tests/test_new.py"))
        self.write_task(
            root,
            "T002",
            files=("tests/test_app.py",),
            context="The task re-reads `src/app.py` for the review.",
        )

    def run_main(self, argv: Sequence[str]) -> Tuple[int, str, str]:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            exit_code = check_task_briefs.main(list(argv))
        return exit_code, stdout.getvalue(), stderr.getvalue()

    def lint(self, root: Path, base: str) -> Tuple[int, str, str]:
        return self.run_main(["--repo", str(root), "--base", base])

    def test_happy_path_passes_with_json_summary(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.init_repo(root)
            self.write_happy_tasks(root)
            base = self.commit(root)

            exit_code, stdout, _stderr = self.lint(root, base)

            self.assertEqual(exit_code, 0)
            summary = json.loads(stdout)
            self.assertEqual(summary["base"], base)
            self.assertEqual(summary["tasks"], 2)
            self.assertGreater(summary["checked"], 0)

    def test_many_tasks_batch_git_lookups_report_progress_and_time(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.init_repo(root)
            for number in range(1, 46):
                self.write_task(root, f"T{number:03d}",
                                context="The task extends `src/app.py`.")
            base = self.commit(root)

            calls: list[tuple[str, ...]] = []
            real_run_git = check_task_briefs._run_git

            def counting_run_git(repo, *arguments):
                calls.append(arguments)
                return real_run_git(repo, *arguments)

            with mock.patch.object(check_task_briefs, "_run_git", counting_run_git):
                exit_code, stdout, stderr = self.lint(root, base)

            self.assertEqual(exit_code, 0, stderr)
            # Path existence comes from one cached listing per base, never a
            # per-path cat-file: 45 tasks with shared prose and Verify paths
            # stay at a handful of git invocations.
            self.assertFalse([arguments for arguments in calls if "cat-file" in arguments])
            self.assertLessEqual(len(calls), 10, calls)
            summary = json.loads(stdout)
            self.assertEqual(summary["tasks"], 45)
            self.assertIsInstance(summary["elapsed_seconds"], float)
            self.assertIn("20/45 tasks", stderr)
            self.assertIn("40/45 tasks", stderr)

    def test_uncommitted_supplied_contracts_are_valid_prose_inputs(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.init_repo(root)
            base = self.commit(root)
            self.write(root, ".project/intent/INTENT.md", "# Approved intent\n")
            self.write(root, ".project/research/SYNTHESIS.md", "# Settled synthesis\n")
            self.write_task(
                root, "T001", contract="- None",
                context="Follow supplied `.project/intent/INTENT.md` and `.project/research/SYNTHESIS.md`.",
            )
            code, output, error = self.lint(root, base)
            self.assertEqual(code, 0, error)
            self.assertEqual(json.loads(output)["tasks"], 1)
            (root / ".project/intent/INTENT.md").unlink()
            code, _, error = self.lint(root, base)
            self.assertEqual(code, 1)
            self.assertIn("missing at the layer base: .project/intent/INTENT.md", error)

    def test_uncommitted_product_and_verify_inputs_still_require_the_base(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.init_repo(root)
            base = self.commit(root)
            self.write(root, "src/extra.py", "pass\n")
            self.write(root, ".project/intent/INTENT.md", "# Intent\n")
            self.write_task(root, "T001", contract="- None", context="Read `src/extra.py`.", verify="python3 .project/intent/INTENT.md")
            code, _, error = self.lint(root, base)
            self.assertEqual(code, 1)
            self.assertIn("Context names a path missing at the layer base: src/extra.py", error)
            self.assertIn("Verify names a path missing at the layer base: .project/intent/INTENT.md", error)

    def test_line_citation_checks_the_path_and_not_the_suffix(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.init_repo(root)
            base = self.commit(root)
            self.write_task(
                root, "T001", contract="- None",
                context="Read `src/app.py:12` and `src/app.py:10-20`.",
                approach="Keep `tests/test_app.py:3:1`.",
                verify="python3 src/app.py",
            )
            code, output, error = self.lint(root, base)
            self.assertEqual(code, 0, error)
            self.assertEqual(json.loads(output)["warnings"], [])
            self.write_task(
                root, "T001", contract="- None",
                context="Read `src/missing.py:40`.",
                approach="See `src/also-missing.py:10-12`.",
                verify="python3 src/gone.py:9",
            )
            code, _, error = self.lint(root, base)
            self.assertEqual(code, 1)
            self.assertIn("Context names a path missing at the layer base: src/missing.py", error)
            self.assertIn("Approach names a path missing at the layer base: src/also-missing.py", error)
            self.assertIn("Verify names a path missing at the layer base: src/gone.py", error)
            self.assertNotIn("src/missing.py:40", error)
            self.write_task(
                root, "T001", contract="- None",
                context="Read `src/missing.py:not-a-line`.",
                verify="python3 src/app.py",
            )
            code, _, error = self.lint(root, base)
            self.assertEqual(code, 0, error)

    def test_multiline_verify_warns_unless_it_stops_at_the_first_failure(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.init_repo(root)
            base = self.commit(root)
            self.write_task(
                root, "T001", contract="- None",
                context="Read `src/app.py`.",
                verify="python3 tests/test_app.py\ngrep ok tests/test_app.py",
            )
            code, output, error = self.lint(root, base)
            self.assertEqual(code, 0, error)
            warning = "T001: ## Verify runs more than one command and does not stop at the first failure"
            self.assertIn(warning, json.loads(output)["warnings"])
            self.assertIn(f"task brief warning: {warning}", error)
            for verify in (
                "set -e\npython3 tests/test_app.py\ngrep ok tests/test_app.py",
                "set -euo pipefail\npython3 tests/test_app.py\ngrep ok tests/test_app.py",
                "python3 tests/test_app.py &&\ngrep ok tests/test_app.py",
                "python3 tests/test_app.py",
            ):
                self.write_task(
                    root, "T001", contract="- None",
                    context="Read `src/app.py`.",
                    verify=verify,
                )
                code, output, error = self.lint(root, base)
                self.assertEqual(code, 0, error)
                self.assertEqual(json.loads(output)["warnings"], [], verify)

    def test_plan_approval_allows_dependency_produced_files(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.init_repo(root)
            base = self.commit(root)
            self.write_task(
                root, "T001", files=("src/produced.py",), contract="- None",
                context="Create the owned module.", verify="python3 src/produced.py",
            )
            self.write_task(
                root, "T002", files=("tests/test_app.py",), contract="- None",
                context="Read `src/produced.py`.",
            )
            with self.assertRaises(check_task_briefs.BriefError) as failure:
                check_task_briefs.validate_task_briefs(root, base)
            self.assertIn("src/produced.py", str(failure.exception))
            result = check_task_briefs.validate_task_briefs(
                root, base, dependency_files={"T002": {"src/produced.py"}},
            )
            self.assertEqual(result["tasks"], 2)

    def test_cli_project_dir_applies_plan_dependency_files(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.init_repo(root)
            self.write(root, "src/legacy.ts", "export {}\n")
            historical = self.commit(root)
            (root / "src/legacy.ts").unlink()
            head = self.commit(root)
            (root / ".project/plan").mkdir(parents=True)
            (root / ".project/plan/PLAN.md").write_text(PLAN_WAVE.format(title="first"), encoding="utf-8")
            t001 = TASK_TEMPLATE.format(
                task_id="T001",
                files_block="  - src/legacy.ts",
                context="Keep legacy.",
                approach="Keep.",
                contract="- None",
                verify="python3 src/legacy.ts",
            ).replace("status: pending", "status: done").replace("agent: null", "agent: coder").replace(
                "base: null", f"base: {historical}"
            )
            t002 = TASK_TEMPLATE.format(
                task_id="T002",
                files_block="  - src/other.py",
                context="Read `src/legacy.ts`.",
                approach="Use legacy.",
                contract="- None",
                verify="python3 src/other.py",
            ).replace("deps: []", "deps: [T001]")
            self.write(root, ".project/tasks/T001-legacy.md", t001)
            self.write(root, ".project/tasks/T002-other.md", t002)
            code, _, error = self.run_main(
                ["--repo", str(root), "--base", head, "--project-dir", ".project"]
            )
            self.assertEqual(code, 0, error)

    def test_cli_reports_only_the_pending_task_after_a_done_task_context_path_is_deleted(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.init_repo(root)
            self.write(root, "static/logo.svg", "<svg/>\n")
            historical = self.commit(root)
            (root / "static/logo.svg").unlink()
            head = self.commit(root)
            self.write(root, ".project/plan/PLAN.md", PLAN_WAVE.format(title="first"))
            self.write_task(root, "T001", contract="- None", context="Read `static/logo.svg`.")
            done = root / ".project/tasks/T001-demo.md"
            done.write_bytes(
                done.read_text(encoding="utf-8").replace("status: pending", "status: done")
                .replace("agent: null", "agent: coder").replace("base: null", f"base: {historical}")
                .encode("utf-8")
            )
            self.write_task(
                root, "T002", files=("tests/test_app.py",), contract="- None",
                context="Read `src/app.py`.",
            )
            code, _, error = self.lint(root, head)
            self.assertEqual(code, 0, error)
            self.write_task(
                root, "T002", files=("tests/test_app.py",), contract="- None",
                context="Read `static/logo.svg`.",
            )
            code, _, error = self.lint(root, head)
            self.assertEqual(code, 1)
            self.assertIn("T002: ## Context names a path missing at the layer base: static/logo.svg", error)
            self.assertNotIn("T001", error)

    def test_landed_briefs_use_recorded_historical_base(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.init_repo(root)
            self.write(root, "src/helper.ts", "export {}\n")
            historical = self.commit(root)
            (root / "src/helper.ts").unlink()
            head = self.commit(root)
            self.write_task(
                root, "T001", files=("src/owned.py",), contract="- None",
                context="Read `src/helper.ts`.", verify="python3 src/owned.py",
            )
            with self.assertRaises(check_task_briefs.BriefError) as failure:
                check_task_briefs.validate_task_briefs(root, head)
            self.assertIn("src/helper.ts", str(failure.exception))
            result = check_task_briefs.validate_task_briefs(
                root, head, landed_bases={"T001": historical},
            )
            self.assertEqual(result["tasks"], 1)

    def test_lookahead_prose_uses_its_own_uncommitted_contracts(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.init_repo(root)
            base = self.commit(root)
            self.write(root, ".project/next/intent/INTENT.md", "# Next intent\n")
            self.write_task(root, "T001", contract="- None", context="Read `.project/next/intent/INTENT.md`.")
            (root / ".project/tasks").rename(root / ".project/next/tasks")
            args = ["--repo", str(root), "--base", base, "--tasks-dir", ".project/next/tasks"]
            code, _, error = self.run_main(args)
            self.assertEqual(code, 0, error)
            self.write(root, ".project/intent/INTENT.md", "# Active intent\n")
            task = root / ".project/next/tasks/T001-demo.md"
            task.write_bytes(task.read_text(encoding="utf-8").replace(".project/next/intent", ".project/intent").encode("utf-8"))
            code, _, error = self.run_main(args)
            self.assertEqual(code, 1)
            self.assertIn("missing at the layer base: .project/intent/INTENT.md", error)

    def test_legacy_commit_frontmatter_field_fails(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.init_repo(root)
            self.write_happy_tasks(root)
            task_path = root / ".project/tasks/T001-demo.md"
            task_path.write_bytes(
                task_path.read_text(encoding="utf-8").replace(
                    "base: null\n", "base: null\ncommit: null\n", 1
                ).encode("utf-8"),
            )
            base = self.commit(root)

            exit_code, _stdout, stderr = self.lint(root, base)

            self.assertEqual(exit_code, 1)
            self.assertIn("T001: forbidden frontmatter field: commit", stderr)

    def test_declared_file_with_new_parent_directory_passes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.init_repo(root)
            self.write_happy_tasks(root)
            self.write_task(
                root, "T003", files=("newpkg/mod.py",), contract="- None",
                context="The task adds a module.",
            )
            base = self.commit(root)

            exit_code, _stdout, stderr = self.lint(root, base)

            self.assertEqual(exit_code, 0, stderr)
            self.assertFalse((root / "newpkg").exists())

    @requires_symlink
    def test_new_path_rejects_non_directory_ancestors(self) -> None:
        for kind in ("file", "symlink", "git"):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                self.init_repo(root)
                parent = root / "obstacle"
                if kind == "file":
                    parent.write_bytes("not a directory".encode("utf-8"))
                elif kind == "symlink":
                    parent.symlink_to("src", target_is_directory=True)
                base = self.commit(root)
                path = ".git/new/file.py" if kind == "git" else "obstacle/file.py"
                self.write_task(root, "T001", files=(path,), contract="- None",
                                context="Create the owned file.", verify="python3 " + path)
                result, _, error = self.lint(root, base)
                self.assertEqual(result, 1)
                self.assertIn(path, error)

    def test_landed_briefs_skip_reads_and_keep_coordinator_base(self) -> None:
        # A landed member task's base is a member commit: its `coordinator:`
        # read must not search the coordinator there, and a landed brief's
        # reads are history that later member changes cannot break (#471).
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.init_repo(root)
            self.write(root, "docs/x.md", "# x\n")
            member = root / "web"
            member.mkdir()
            git(member, "init", "-q", "-b", "main")
            git(member, "config", "user.email", "t@example.test")
            git(member, "config", "user.name", "T")
            (member / "a.yml").write_bytes(b"a: 1\n")
            git(member, "add", ".")
            git(member, "commit", "-q", "-m", "member base")
            member_commit = git(member, "rev-parse", "HEAD").strip()
            git(member, "rm", "-q", "a.yml")
            git(member, "commit", "-q", "-m", "drop a.yml")
            git(member, "update-ref", "refs/remotes/origin/main", "HEAD")
            self.write(root, ".project/MEMBERS.md",
                       "# Members\n\n## web\n"
                       f"Checkout: {member}\n"
                       "Remote: https://github.com/acme/web.git\n"
                       "Integration: default\n"
                       "Default branch: main\n")
            self.write(root, ".gitignore", "web/\n")
            self.write_task(root, "T001", files=("src/app.py",), contract="- None",
                            context="Read `docs/x.md`.", verify="python3 src/app.py")
            self.write_task(root, "T002", files=("src/owned.py",), contract="- None",
                            context="Read `a.yml`.", verify="python3 src/owned.py")
            for task_id, extra in (("T001", "repo: web\nreads:\n  - coordinator: docs/x.md"),
                                   ("T002", "reads:\n  - web: a.yml")):
                task = root / f".project/tasks/{task_id}-demo.md"
                task.write_bytes(task.read_text(encoding="utf-8").replace(
                    "\n---\n", f"\n{extra}\n---\n", 1).encode("utf-8"))
            head = self.commit(root)
            with self.assertRaises(check_task_briefs.BriefError) as failure:
                check_task_briefs.validate_task_briefs(root, head)
            self.assertIn("reads entry web: a.yml is missing at repository web", str(failure.exception))
            result = check_task_briefs.validate_task_briefs(
                root, head, landed_bases={"T001": member_commit, "T002": head},
            )
            self.assertEqual(result["tasks"], 2)

    def test_reads_field_covers_cross_repository_tokens(self) -> None:
        # A coordinator task declares a member path as a read: the token in
        # its prose is covered, the entry must exist at the member's base,
        # and files: cannot smuggle a repository-qualified entry (#471).
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.init_repo(root)
            member = Path(directory) / "web"
            member.mkdir()
            git(member, "init", "-q", "-b", "main")
            git(member, "config", "user.email", "t@example.test")
            git(member, "config", "user.name", "T")
            (member / ".github").mkdir()
            (member / ".github" / "workflows").mkdir()
            (member / ".github" / "workflows" / "windows-build.yml").write_bytes(
                b"name: build\n")
            git(member, "add", ".")
            git(member, "commit", "-q", "-m", "member base")
            git(member, "update-ref", "refs/remotes/origin/main", "HEAD")
            (root / ".project").mkdir(exist_ok=True)
            (root / ".project" / "MEMBERS.md").write_bytes(
                ("# Members\n\n## web\n"
                 f"Checkout: {member}\n"
                 "Remote: https://github.com/acme/web.git\n"
                 "Integration: default\n"
                 "Default branch: main\n").encode("utf-8"))
            self.write_task(root, "T001",
                            files=("src/app.py",), contract="- None",
                            context="The workflow lives in `.github/workflows/windows-build.yml`.",
                            verify="python3 tests/test_app.py")
            task = root / ".project/tasks/T001-demo.md"
            task.write_bytes(task.read_text(encoding="utf-8").replace(
                "files:\n  - src/app.py",
                "files:\n  - src/app.py\nreads:\n  - web: .github/workflows/windows-build.yml",
            ).encode("utf-8"))
            base = self.commit(root)

            # Without the read, the cross-repo token is flagged.
            task.write_bytes(task.read_text(encoding="utf-8").replace(
                "reads:\n  - web: .github/workflows/windows-build.yml", ""
            ).encode("utf-8"))
            exit_code, _stdout, stderr = self.run_main(["--repo", str(root), "--base", base])
            self.assertEqual(exit_code, 1, stderr)
            self.assertIn("missing at the layer base: .github/workflows/windows-build.yml", stderr)

            # With the read, it passes; a missing member path names repo and base.
            task.write_bytes(task.read_text(encoding="utf-8").replace(
                "files:\n  - src/app.py",
                "files:\n  - src/app.py\nreads:\n  - web: .github/workflows/windows-build.yml"
            ).encode("utf-8"))
            exit_code, _stdout, stderr = self.run_main(["--repo", str(root), "--base", base])
            self.assertEqual(exit_code, 0, stderr)
            task.write_bytes(task.read_text(encoding="utf-8").replace(
                "- web: .github/workflows/windows-build.yml",
                "- web: .github/workflows/absent.yml").encode("utf-8"))
            exit_code, _stdout, stderr = self.run_main(["--repo", str(root), "--base", base])
            self.assertEqual(exit_code, 1, stderr)
            self.assertIn("reads entry web: .github/workflows/absent.yml is missing at repository web", stderr)

            # A repository-qualified files entry is refused.
            task.write_bytes(task.read_text(encoding="utf-8").replace(
                "reads:\n  - web: .github/workflows/absent.yml", "").replace(
                "files:\n  - src/app.py",
                "files:\n  - src/app.py\n  - web: .github/workflows/windows-build.yml"
            ).encode("utf-8"))
            exit_code, _stdout, stderr = self.run_main(["--repo", str(root), "--base", base])
            self.assertEqual(exit_code, 1, stderr)
            self.assertIn("files entries are repository-local", stderr)


    def test_gitlink_paths_follow_their_commit_presence(self) -> None:
        # A submodule gitlink counts as a file exactly while its commit object
        # exists in this repository — the previous cat-file semantics. A declared
        # path under the gitlink is a non-directory ancestor only in that case,
        # and prose naming an absent gitlink never reads as a path at all.
        for present in (False, True):
            with self.subTest(present=present), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                self.init_repo(root)
                base = self.commit(root)
                if present:
                    sha = git(root, "commit-tree", git(root, "rev-parse", "HEAD^{tree}"),
                              "-m", "gitlink target")
                else:
                    sha = "0123456789" * 4
                git(root, "update-index", "--add", "--cacheinfo", f"160000,{sha},vendor/lib")
                # Commit the staged gitlink directly: `git add .` would drop an
                # index entry whose path has no working-tree counterpart.
                git(root, "commit", "-m", "gitlink base")
                base = git(root, "rev-parse", "HEAD")
                self.write_task(root, "T001", files=("src/app.py",), contract="- None",
                                context="The vendor lives at `vendor/lib`.",
                                verify="python3 tests/test_app.py")
                result, _, error = self.lint(root, base)
                self.assertEqual(result, 0, error)  # prose: present names it, absent is no path
                self.write_task(root, "T001", files=("vendor/lib/payload.py",), contract="- None",
                                context="Create the owned file.",
                                verify="python3 vendor/lib/payload.py")
                result, _, error = self.lint(root, base)
                if present:
                    self.assertEqual(result, 1)
                    self.assertIn("non-directory ancestor", error)
                else:
                    self.assertEqual(result, 0, error)

    def test_prose_naming_an_absent_gitlink_is_missing_at_base(self) -> None:
        # Old `cat-file -e <base>:<path>` failed for a gitlink whose commit is
        # absent, so prose naming it is a hallucinated path; present passes.
        for present in (False, True):
            with self.subTest(present=present), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                self.init_repo(root)
                self.commit(root)
                if present:
                    sha = git(root, "commit-tree", git(root, "rev-parse", "HEAD^{tree}"),
                              "-m", "gitlink target")
                else:
                    sha = "0123456789" * 4
                git(root, "update-index", "--add", "--cacheinfo", f"160000,{sha},vendor/lib.py")
                git(root, "commit", "-m", "gitlink base")
                base = git(root, "rev-parse", "HEAD")
                self.write_task(root, "T001", files=("src/app.py",), contract="- None",
                                context="The vendor lives at `vendor/lib.py`.",
                                verify="python3 tests/test_app.py")
                result, _, error = self.lint(root, base)
                if present:
                    self.assertEqual(result, 0, error)
                else:
                    self.assertEqual(result, 1)
                    self.assertIn("missing at the layer base: vendor/lib.py", error)

    def test_hallucinated_prose_path_in_context_fails(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.init_repo(root)
            self.write_happy_tasks(root)
            self.write_task(
                root, "T003", contract="- None",
                context="The task rewires `src/missing.py` entirely.",
            )
            base = self.commit(root)

            exit_code, _stdout, stderr = self.lint(root, base)

            self.assertEqual(exit_code, 1)
            self.assertIn("T003", stderr)
            self.assertIn("src/missing.py", stderr)

    def test_grep_pattern_without_extension_is_not_a_verify_path(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.init_repo(root)
            self.write(root, "README.md", "# Version policy\n")
            self.write_happy_tasks(root)
            self.write_task(
                root, "T003", contract="- None",
                context="The task checks the README.",
                verify="grep -q 'app/version-policy' README.md",
            )
            base = self.commit(root)

            exit_code, _stdout, stderr = self.lint(root, base)

            self.assertEqual(exit_code, 0, stderr)

    def test_backticked_route_segment_without_extension_is_not_a_path(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.init_repo(root)
            self.write_happy_tasks(root)
            self.write_task(
                root, "T003", contract="- None",
                context="The handler lives under `api/v1` for routing.",
            )
            base = self.commit(root)

            exit_code, _stdout, stderr = self.lint(root, base)

            self.assertEqual(exit_code, 0, stderr)

    def test_uncommitted_review_artifact_in_context_is_allowed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.init_repo(root)
            base = self.commit(root)
            self.write(
                root,
                ".project/review/wave-1.cycle1.md",
                "# Review — wave 1, cycle 1\n\nWave verdict: pass\n",
            )
            self.write_task(
                root, "T001", contract="- None",
                context="Address findings in `.project/review/wave-1.cycle1.md`.",
            )

            exit_code, _stdout, stderr = self.lint(root, base)

            self.assertEqual(exit_code, 0, stderr)

    def test_backticked_url_route_in_prose_is_not_a_path(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.init_repo(root)
            self.write_happy_tasks(root)
            self.write_task(
                root, "T003", contract="- None",
                context="The handler serves `/api/users` and `/api/users/{id}`.",
            )
            base = self.commit(root)

            exit_code, _stdout, stderr = self.lint(root, base)

            self.assertEqual(exit_code, 0, stderr)

    def test_consumer_can_share_distinct_contracts_with_two_providers(self) -> None:
        total = "- `total_amount(records) -> int`: return the integer sum."
        export = "- `write_csv(records, stream) -> None`: write CSV rows."
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.init_repo(root)
            base = self.commit(root)
            for task_id, file, contract in (
                ("T001", "total.py", total),
                ("T002", "export.py", export),
                ("T003", "reports.py", total + "\n\n" + export),
            ):
                self.write_task(
                    root, task_id, files=(file,), contract=contract,
                    context="Deliver the owned reporting capability.",
                    approach="Keep the exact shared shapes.",
                    verify="python3 " + file,
                )

            status, _output, error = self.lint(root, base)
            self.assertEqual(status, 0, error)

            consumer = root / ".project/tasks/T003-demo.md"
            consumer.write_bytes(consumer.read_text(encoding="utf-8").replace("write CSV rows", "write JSON rows").encode("utf-8"))
            status, _output, error = self.lint(root, base)
            self.assertEqual(status, 1)
            self.assertIn("T002: interface contract is not shared", error)
            self.assertIn("T003: interface contract is not shared", error)
            self.assertNotIn("T001:", error)

    def test_unshared_interface_contract_fails(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.init_repo(root)
            self.write_task(root, "T001", files=("src/app.py", "tests/test_new.py"))
            self.write_task(
                root, "T002", files=("tests/test_app.py",),
                context="The task re-reads `src/app.py` for the review.",
                contract="- `other() -> None` in `src/app.py` does something else.",
            )
            base = self.commit(root)

            exit_code, _stdout, stderr = self.lint(root, base)

            self.assertEqual(exit_code, 1)
            self.assertIn("interface contract is not shared", stderr)
            self.assertIn("T001", stderr)
            self.assertIn("T002", stderr)

    def test_verify_block_path_missing_fails(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.init_repo(root)
            self.write_happy_tasks(root)
            self.write_task(
                root, "T003", contract="- None",
                context="The task adds a check.",
                verify="python3 tests/test_missing.py",
            )
            base = self.commit(root)

            exit_code, _stdout, stderr = self.lint(root, base)

            self.assertEqual(exit_code, 1)
            self.assertIn("T003", stderr)
            self.assertIn("tests/test_missing.py", stderr)

    def test_absolute_files_entry_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.init_repo(root)
            self.write_happy_tasks(root)
            self.write_task(
                root, "T003", files=("/abs/x.py",), contract="- None",
                context="The task adds a file.",
            )
            base = self.commit(root)

            exit_code, _stdout, stderr = self.lint(root, base)

            self.assertEqual(exit_code, 1)
            self.assertIn("not repo-relative", stderr)

    def test_parent_traversal_files_entry_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.init_repo(root)
            self.write_happy_tasks(root)
            self.write_task(
                root, "T003", files=("../outside.py",), contract="- None",
                context="The task adds a file.",
            )
            base = self.commit(root)

            exit_code, _stdout, stderr = self.lint(root, base)

            self.assertEqual(exit_code, 1)
            self.assertIn("..", stderr)

    def test_project_files_entry_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.init_repo(root)
            self.write_happy_tasks(root)
            self.write_task(
                root, "T003", files=(".project/handoff/bundle.md",), contract="- None",
                context="The task adds a file.",
            )
            base = self.commit(root)

            exit_code, _stdout, stderr = self.lint(root, base)

            self.assertEqual(exit_code, 1)
            self.assertIn("must stay out of .project/: .project/handoff/bundle.md", stderr)

    def test_missing_section_fails(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.init_repo(root)
            self.write_happy_tasks(root)
            self.write_task(root, "T003", contract="- None",
                            context="The task adds a file.")
            task_path = root / ".project/tasks/T003-demo.md"
            task_path.write_bytes(
                task_path.read_text(encoding="utf-8").replace("## Log", "## Notes").encode("utf-8"),
            )
            base = self.commit(root)

            exit_code, _stdout, stderr = self.lint(root, base)

            self.assertEqual(exit_code, 1)
            self.assertIn("missing ## Log section", stderr)

    def test_missing_frontmatter_field_fails(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.init_repo(root)
            self.write_happy_tasks(root)
            self.write_task(root, "T003", contract="- None",
                            context="The task adds a file.")
            task_path = root / ".project/tasks/T003-demo.md"
            task_path.write_bytes(
                task_path.read_text(encoding="utf-8").replace(
                    "task_branch: null\n", ""
                ).encode("utf-8"),
            )
            base = self.commit(root)

            exit_code, _stdout, stderr = self.lint(root, base)

            self.assertEqual(exit_code, 1)
            self.assertIn("missing frontmatter field: task_branch", stderr)

    def test_duplicate_frontmatter_field_fails(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.init_repo(root)
            self.write_happy_tasks(root)
            task_path = root / ".project/tasks/T001-demo.md"
            task_path.write_bytes(
                task_path.read_text(encoding="utf-8").replace(
                    "status: pending\n", "status: pending\nstatus: done\n"
                ).encode("utf-8"),
            )
            base = self.commit(root)

            exit_code, _stdout, stderr = self.lint(root, base)

            self.assertEqual(exit_code, 1)
            self.assertIn("frontmatter repeats field: status", stderr)

    def test_malformed_frontmatter_line_fails(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.init_repo(root)
            self.write_happy_tasks(root)
            task_path = root / ".project/tasks/T001-demo.md"
            task_path.write_bytes(
                task_path.read_text(encoding="utf-8").replace(
                    "status: pending\n", "status pending\n"
                ).encode("utf-8"),
            )
            base = self.commit(root)

            exit_code, _stdout, stderr = self.lint(root, base)

            self.assertEqual(exit_code, 1)
            self.assertIn("malformed frontmatter line", stderr)

    def test_empty_tasks_dir_fails(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.init_repo(root)
            (root / ".project" / "tasks").mkdir(parents=True)
            base = self.commit(root)

            exit_code, _stdout, stderr = self.lint(root, base)

            self.assertEqual(exit_code, 1)
            self.assertIn("no task briefs found", stderr)

    def test_missing_tasks_dir_fails(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.init_repo(root)
            base = self.commit(root)

            exit_code, _stdout, stderr = self.lint(root, base)

            self.assertEqual(exit_code, 1)
            self.assertIn("tasks directory not found", stderr)

    def test_unindented_block_list_items_are_parsed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.init_repo(root)
            self.write_happy_tasks(root)
            task_path = root / ".project/tasks/T001-demo.md"
            task_path.write_bytes(
                task_path.read_text(encoding="utf-8").replace("\n  - ", "\n- ").encode("utf-8"),
            )
            base = self.commit(root)

            exit_code, stdout, stderr = self.lint(root, base)

            self.assertEqual(exit_code, 0, stderr)
            summary = json.loads(stdout)
            self.assertEqual(summary["tasks"], 2)

    def test_block_list_items_strip_quotes_like_inline_items(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.init_repo(root)
            self.write_happy_tasks(root)
            # Quoting must not disguise an unsafe path.
            self.write_task(
                root, "T003", files=('"../outside.py"',), contract="- None",
                context="The task adds a module.",
            )
            base = self.commit(root)

            exit_code, _stdout, stderr = self.lint(root, base)

            self.assertEqual(exit_code, 1)
            self.assertIn("must not contain", stderr)

    def test_frontmatter_preserves_hashes_inside_quoted_values(self) -> None:
        fields, error = check_task_briefs._frontmatter(
            "---\n"
            'title: "Fix #123" # comment\n'
            "worktree: 'worktrees/task#1'\n"
            "files:\n"
            "  - 'docs/plan #1.md' # comment\n"
            "---\n"
        )

        self.assertIsNone(error)
        self.assertIsNotNone(fields)
        self.assertEqual(fields["title"], "Fix #123")
        self.assertEqual(fields["worktree"], "worktrees/task#1")
        self.assertEqual(fields["files"], ["docs/plan #1.md"])

    def test_frontmatter_preserves_hash_in_quoted_inline_list(self) -> None:
        fields, error = check_task_briefs._frontmatter(
            "---\nfiles: ['docs/plan #1.md'] # planning note\n---\n"
        )

        self.assertIsNone(error)
        self.assertIsNotNone(fields)
        self.assertEqual(fields["files"], ["docs/plan #1.md"])

    def test_frontmatter_strips_comment_after_plain_apostrophe(self) -> None:
        fields, error = check_task_briefs._frontmatter(
            "---\ntitle: Don't regress # planning note\n---\n"
        )

        self.assertIsNone(error)
        self.assertIsNotNone(fields)
        self.assertEqual(fields["title"], "Don't regress")

    def test_unresolvable_base_fails(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.init_repo(root)
            self.write_happy_tasks(root)
            self.commit(root)

            exit_code, _stdout, stderr = self.lint(root, "0" * 40)

            self.assertEqual(exit_code, 1)
            self.assertIn("--base does not resolve", stderr)


if __name__ == "__main__":
    unittest.main()
