import argparse
import importlib
import hashlib
import io
import itertools
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from contextlib import ExitStack, contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Iterator
from unittest import mock

from scripts import _common, dispatch_driver, pipeline_state, runtime_store, state_checkpoint

# Git for Windows bash, never the System32 WSL launcher CreateProcess finds first.
BASH = _common.find_bash()
from tests import test_handoffs
from tests.test_pipeline_state import run_git

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = PROJECT_ROOT / "scripts/dispatch_driver.py"
ROLE_BRIEF = PROJECT_ROOT / "skills/gsd-path-build/references/coder.md"
TASK_TEMPLATE = PROJECT_ROOT / "skills/gsd-path-build/templates/task.md"

# A stand-in coder: reads the brief on stdin, edits the task's declared file
# in the named worktree, appends to the Log, and prints the terminal RESULT line.
FAKE_CODER = textwrap.dedent(
    """
    import os, re, sys, time
    from pathlib import Path
    brief = sys.stdin.buffer.read().decode("utf-8")  # hosts read the brief as UTF-8
    worktree = Path(re.search(r"^Work only in this worktree root: (.+)$", brief, re.M).group(1))
    task_path = Path(re.search(r"^Task file: (.+)$", brief, re.M).group(1))
    task_id = re.search(r"task (T\\d+)\\.", brief).group(1)
    text = task_path.read_bytes().decode("utf-8")
    declared = re.search(r"^files:\\n  - (.+)$", text, re.M).group(1)
    mode = os.environ.get("FAKE_MODE", "ready")
    if mode == "slow":
        time.sleep(3)
    if mode in ("question", "questionjson") and "Orchestrator answer:" not in text:
        task_path.write_bytes((text + "- 2026-09-07 — NEEDS-ORCHESTRATOR: which greeting? — readings: hi, hello\\n").encode("utf-8"))
        if mode == "questionjson":
            import json
            print(json.dumps({"result": f"RESULT: {task_id} blocked", "usage": {"output_tokens": 3}}))
        else:
            print(f"RESULT: {task_id} blocked")
        sys.exit(0)
    if mode == "question2" and "which file?" not in text:
        task_path.write_bytes((text + "- 2026-09-07 — NEEDS-ORCHESTRATOR: which file? — readings: a, b\\n").encode("utf-8"))
        print(f"RESULT: {task_id} blocked")
        sys.exit(0)
    if mode == "questioncrash":
        task_path.write_bytes((text + "- 2026-09-07 — NEEDS-ORCHESTRATOR: which file? — readings: a, b\\n").encode("utf-8"))
        sys.exit(2)
    if mode in ("blocked", "blockeddirty"):
        if mode == "blockeddirty":
            unexpected = Path(os.environ["FAKE_VERIFY_DIR"]) / "unexpected.txt"
            unexpected.write_bytes(b"preserve this Verify output\\n")
        print(f"RESULT: {task_id} blocked")
        sys.exit(0)
    if mode == "selfsupersede":  # a coder that tries to retire the earlier Verify without the plan gate
        text = text.replace("files:\\n", "supersedes: [T001]\\nfiles:\\n", 1)
        mode = "badverify"
    target = worktree / declared
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(("raise SystemExit(1)\\n" if mode == "badverify" else "print('hello')\\n").encode("utf-8"))
    task_path.write_bytes((text + f"- 2026-09-07 — implemented {declared}; Verify pass\\n").encode("utf-8"))
    if mode == "claudejson":
        import json
        print(json.dumps({"result": f"RESULT: {task_id} ready", "usage": {"output_tokens": 3}}))
    elif mode != "silent":
        print(f"RESULT: {task_id} ready")
    """
)

# A stand-in reviewer: reads the brief, stages a wave review naming only the wave's tasks.
FAKE_REVIEWER = textwrap.dedent(
    """
    import os, re, sys
    from pathlib import Path
    brief = sys.stdin.buffer.read().decode("utf-8")  # hosts read the brief as UTF-8
    staged = Path(re.search(r"^Write exactly this output file: (.+)$", brief, re.M).group(1))
    name = re.search(r"logical task name (\\S+)\\.", brief).group(1)
    wave, cycle = re.search(r"wave (\\d+), cycle (\\d+)", brief).groups()
    lens = re.search(r"; lens: (\\w+)\\.", brief)
    tasks = re.findall(r"^- (T\\d+): ", brief, re.M)
    verdict = os.environ.get("FAKE_REVIEW", "pass")
    criteria = {"T001": ("The demo command prints hello.", "SC1"),
                "T002": ("The demo test suite is green.", "SC2")}
    lines = [f"# Review — wave {wave}, cycle {cycle}", "", f"Wave verdict: {verdict}", f"Cycle: {cycle}",
             "Depth: " + ("deep" if lens else "full")]
    if lens:
        lines.append(f"Lens: {lens.group(1)}")
    lines.append(f"Tasks reviewed: {len(tasks)}")
    for task in tasks:
        criterion, _ = criteria[task]
        failed = verdict == "blocked" and task == tasks[0]
        lines += ["", f"## {task} — Demo task {task}: " + ("fail" if failed else "pass"), ""]
        lines.append(f"- ❌ {criterion} — found: wrong output, src/app.py:1\\n  fix: print hello"
                     if failed else f"- ✅ {criterion} — recorded Verify pass")
    lines += ["", "## Intent coverage", ""]
    for task in tasks:
        criterion, sc = criteria[task]
        failed = verdict == "blocked" and task == tasks[0]
        lines += [f"### {sc} — {criterion}: " + ("fail" if failed else "pass"),
                  ("- ❌ " if failed else "- ✅ ") + criterion + (" — found: wrong output, src/app.py:1\\n  fix: print hello" if failed else " — recorded Verify")]
    staged.parent.mkdir(parents=True, exist_ok=True)
    staged.write_bytes(("\\n".join(lines) + "\\n").encode("utf-8"))
    print(f"RESULT: {name} {verdict}")
    """
)

# A stand-in skeptic: restates the briefed observations and records one verdict for all of them.
FAKE_SKEPTIC = textwrap.dedent(
    """
    import os, re, sys
    from pathlib import Path
    brief = sys.stdin.buffer.read().decode("utf-8")  # hosts read the brief as UTF-8
    staged = Path(re.search(r"^Write exactly this output file: (.+)$", brief, re.M).group(1))
    locator = re.search(r"^Criterion locator: (\\S+)$", brief, re.M).group(1)
    observations = re.findall(r"^- \\[(\\w+)\\] (.+)$", brief, re.M)
    verdict = os.environ.get("FAKE_SKEPTIC", "stands")
    lines = [f"- Criterion locator: {locator}", "", "## Observations", ""]
    for n, (lens, text) in enumerate(observations, 1):
        lines += [f"### Observation {n} — {lens}", "", text, ""]
    lines += ["## Observation verdicts", ""]
    for n in range(1, len(observations) + 1):
        lines += [f"### Observation {n}: {verdict}", "", "checked", ""]
    lines += ["## Verdict", "", verdict, "", "## Evidence", "", "Re-ran Verify in the sidecar.", ""]
    staged.parent.mkdir(parents=True, exist_ok=True)
    staged.write_bytes(("\\n".join(lines)).encode("utf-8"))
    print(f"Verdict: {verdict}")
    """
)

# A stand-in panelist: writes a wave-panel file with no findings.
FAKE_PANELIST = textwrap.dedent(
    """
    import re, sys
    from pathlib import Path
    brief = sys.stdin.buffer.read().decode("utf-8")  # hosts read the brief as UTF-8
    staged = Path(re.search(r"^Write exactly this output file: (.+)$", brief, re.M).group(1))
    family = re.search(r"Family: (\\w+)\\.", brief).group(1)
    model = re.search(r"Model: (\\S+)\\.", brief).group(1)
    depth = re.search(r"Depth for this brief: (\\w+)\\.", brief).group(1)
    wave, cycle = re.search(r"wave (\\d+), cycle (\\d+)", brief).groups()
    staged.parent.mkdir(parents=True, exist_ok=True)
    staged.write_bytes((f"# Panel — wave {wave}, cycle {cycle}\\n\\n- Family: {family}\\n- Model: {model}\\n"
                        f"- Depth: {depth}\\n\\n## Findings\\n\\n- none\\n\\n## Summary\\n\\nNo findings.\\n").encode("utf-8"))
    print("0 findings")
    """
)


def tree_state(*trees: Path) -> list:
    """Everything that a verify must not change: refs, worktrees, ledgers, live files and live indexes."""
    states = []
    for tree in trees:
        index, common = (Path(run_git(tree, "rev-parse", "--path-format=absolute", *flag).stdout.strip())
                         for flag in (("--git-path", "index"), ("--git-common-dir",)))
        files = [*(path for path in (common / "gsd-path").rglob("*") if path.is_file()),
                 *(path for path in tree.rglob("*")
                   if path.is_file() and ".git" not in path.relative_to(tree).parts)]
        states.append((run_git(tree, "for-each-ref").stdout, run_git(tree, "worktree", "list", "--porcelain").stdout,
                       index.read_bytes(), {str(path): path.read_bytes() for path in files}))
    return states


class DispatchDriverCase(unittest.TestCase):
    """The setup and helpers of the driver tests. CI runs one process per class: keep each class short."""

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "repo"
        self.root.mkdir()

    def head(self, root: Path) -> str:
        return run_git(root, "rev-parse", "HEAD").stdout.strip()

    @contextmanager
    def holding_wrappers(self) -> Iterator[None]:
        """Keep the wrappers an in-process driver call starts, and wait for them on exit.

        spawn() drops its Popen handle because the wrapper is meant to outlive the
        driver command. In the test process that handle is collected while the
        wrapper still runs (ResourceWarning: subprocess N is still running), and
        the wrapper may still be writing receipts under the temporary directory.
        """
        started = []
        popen = subprocess.Popen

        def start(*args, **kwargs):
            started.append(popen(*args, **kwargs))
            return started[-1]

        try:
            with mock.patch.object(dispatch_driver.subprocess, "Popen", side_effect=start):
                yield
        finally:
            for process in started:
                process.wait(timeout=60)

    def fixture(self, root: Path, deps_t002: str = "[]", wave_t002: int = 1,
                state: tuple = ("build", "active"), files_t002: str = "tests/test_app.py",
                verify_t001: str = "", verify_t002: str = "") -> str:
        run_git(root, "init", "-b", "gsd-path/M001")
        # Finish automatic housekeeping before TemporaryDirectory removes Git objects.
        run_git(root, "config", "gc.autoDetach", "false")
        run_git(root, "config", "user.name", "Test")
        run_git(root, "config", "user.email", "test@example.test")
        handoffs = test_handoffs.HandoffValidationTests()
        handoffs.write_plan_handoff(root)
        if verify_t001:
            handoffs.write_coverage_task(root, "T001", "- SC1", acceptance="1. The demo command prints hello.",
                                         verify=verify_t001)
        handoffs.write_coverage_task(root, "T002", "- SC2", acceptance="1. The demo test suite is green.",
                                     deps=deps_t002, wave=wave_t002, files=files_t002, verify=verify_t002)
        if wave_t002 != 1:
            plan = root / ".project/plan/PLAN.md"
            text = plan.read_text(encoding="utf-8").replace(
                "| T002 | Demo task T002 | — | tests/test_app.py |\n", "")
            text = text.replace(
                "\n## Intent coverage",
                f"\n## Wave {wave_t002} — demo tests\n\nGoal: Prove the demo tests.\n"
                "Review depth: full\n\n| Task | Title | Deps | Files |\n|------|-------|------|-------|\n"
                f"| T002 | Demo task T002 | — | {files_t002} |\n\n## Intent coverage", 1)
            plan.write_bytes(text.encode("utf-8"))
        handoffs.write_state(root, *state)
        (root / "fake_coder.py").write_bytes(FAKE_CODER.encode("utf-8"))
        (root / "fake_reviewer.py").write_bytes(FAKE_REVIEWER.encode("utf-8"))
        (root / "fake_panelist.py").write_bytes(FAKE_PANELIST.encode("utf-8"))
        (root / "fake_skeptic.py").write_bytes(FAKE_SKEPTIC.encode("utf-8"))
        run_git(root, "add", ".")
        run_git(root, "commit", "-m", "fixture")
        return self.head(root)

    def driver(self, root: Path, *args: str, mode: str = "ready", **fake: str) -> dict:
        env = dict(os.environ, FAKE_MODE=mode, **fake)
        completed = subprocess.run(
            [sys.executable, "-B", str(SCRIPT), *args, "--repo", str(root)],
            capture_output=True, encoding="utf-8", errors="replace", env=env,
        )
        self.assertTrue(completed.stdout.strip(), completed.stderr)
        return json.loads(completed.stdout)

    def round(self, root: Path, *extra: str, mode: str = "ready", wave: int = 1,
              default_resources: bool = False, **fake: str) -> dict:
        resources = ([] if default_resources else
                     ["--role-brief", str(ROLE_BRIEF), "--task-template", str(TASK_TEMPLATE)])
        return self.driver(
            root, "round", "--wave", str(wave), "--child-command", f"{sys.executable} {root / 'fake_coder.py'}",
            *resources, *extra,
            mode=mode, **fake,
        )

    def review(self, root: Path, *extra: str, verdict: str = "pass", wave: int = 1, cycle: int = 1,
               default_resources: bool = False) -> dict:
        env = dict(os.environ, FAKE_REVIEW=verdict)
        resources = ([] if default_resources else
                     ["--role-brief", str(PROJECT_ROOT / "skills/gsd-path-build/references/reviewer.md"),
                      "--template", str(PROJECT_ROOT / "skills/gsd-path-build/templates/wave-review.md")])
        completed = subprocess.run(
            [sys.executable, "-B", str(SCRIPT), "review", "--wave", str(wave), "--cycle", str(cycle),
             "--child-command", f"{sys.executable} {root / 'fake_reviewer.py'}",
             *resources, *extra, "--repo", str(root)], capture_output=True, encoding="utf-8", errors="replace", env=env)
        self.assertTrue(completed.stdout.strip(), completed.stderr)
        return json.loads(completed.stdout)

    def panel(self, root: Path, *extra: str, advertised: str = "gpt-6-astra,claude-opus",
              default_resources: bool = False) -> dict:
        resources = ([] if default_resources else
                     ["--role-brief", str(PROJECT_ROOT / "skills/gsd-path-build/references/reviewer.md"),
                      "--template", str(PROJECT_ROOT / "skills/gsd-path-build/templates/wave-panel.md")])
        completed = subprocess.run(
            [sys.executable, "-B", str(SCRIPT), "panel", "--wave", "1", "--cycle", "1",
             "--child-command", f"{sys.executable} {root / 'fake_panelist.py'} {{model}}",
             "--advertised", advertised, "--parent-slug", "claude-opus",
             *resources, *extra, "--repo", str(root)], capture_output=True, encoding="utf-8", errors="replace")
        self.assertTrue(completed.stdout.strip(), completed.stderr)
        return json.loads(completed.stdout)

    def skeptics(self, root: Path, *extra: str, verdict: str = "stands",
                 default_resources: bool = False) -> dict:
        resources = ([] if default_resources else
                     ["--role-brief", str(PROJECT_ROOT / "skills/gsd-path-build/references/reviewer.md"),
                      "--template", str(PROJECT_ROOT / "skills/gsd-path-build/templates/skeptic.md")])
        return self.driver(
            root, "skeptics", "--wave", "1", "--cycle", "1",
            "--child-command", f"{sys.executable} {root / 'fake_skeptic.py'}",
            *resources, *extra, FAKE_SKEPTIC=verdict)

    def set_deep_review_with_skeptics(self, root: Path) -> None:
        plan = root / ".project/plan/PLAN.md"
        text = plan.read_text(encoding="utf-8").replace("Review depth: full", "Review depth: deep", 1)
        plan.write_bytes(text.replace("- review_panel: off", "- review_panel: off\n- finding_skeptics: on", 1).encode("utf-8"))
        run_git(root, "commit", "-qam", "plan: deep review with skeptics")

    def set_panel(self, root: Path, value: str) -> None:
        plan = root / ".project/plan/PLAN.md"
        plan.write_bytes(plan.read_text(encoding="utf-8").replace("- review_panel: off", f"- review_panel: {value}", 1).encode("utf-8"))
        run_git(root, "commit", "-qam", f"plan: review panel {value}")

    def subjects(self, root: Path) -> list:
        return run_git(root, "log", "--format=%s").stdout.strip().splitlines()

    def branches(self, root: Path) -> list:
        return run_git(root, "for-each-ref", "--format=%(refname:short)", "refs/heads/").stdout.split()

    def bare_round(self, wave: int) -> dispatch_driver.Round:
        current = dispatch_driver.Round.__new__(dispatch_driver.Round)
        current.primary = self.root
        current.options = argparse.Namespace(
            project_dir=".project",
            wave=wave,
            capacity=None,
            max_attempts=3,
            child_command="fixture",
        )
        current.project_dir = ".project"
        current.root = self.root
        current.proven = {}
        current.budgeted = False
        current.receipt = {
            "status": None,
            "wave": wave,
            "landed": [],
            "dispatched": [],
            "in_flight": [],
            "questions": [],
            "blocked": [],
            "steps": [],
        }
        return current

    def hand_dispatch_serial(self, root: Path, source: str) -> str:
        """prepare-task and activate-task T001 by hand, then write its product file and Log line."""
        head = self.head(root)
        subprocess.run([sys.executable, "-B", str(PROJECT_ROOT / "scripts/workflow_run.py"),
                        "prepare-task", "--repo", str(root), "--expected-head", head,
                        "--task-id", "T001", "--round-size", "1"], check=True, capture_output=True)
        subprocess.run([sys.executable, "-B", str(PROJECT_ROOT / "scripts/isolation.py"),
                        "activate-task", "--repo", str(root), "--base", head, "--task-id", "T001",
                        "--agent", "build_t001", "--task-file", ".project/tasks/T001-demo.md"],
                       check=True, capture_output=True)
        (root / "src").mkdir(exist_ok=True)
        (root / "src/app.py").write_bytes(source.encode("utf-8"))
        task = root / ".project/tasks/T001-demo.md"
        task.write_bytes((task.read_text(encoding="utf-8")
                          + "- 2026-10-10 — implemented src/app.py; Verify pass\n").encode("utf-8"))
        return head

    def hand_dispatch_parallel(self, root: Path, verify: str = "") -> Path:
        """prepare-task and activate-task T001 by hand in a parallel isolate, then write its product file."""
        head = self.fixture(root, verify_t001=verify)
        prepared = subprocess.run(
            [sys.executable, "-B", str(PROJECT_ROOT / "scripts/workflow_run.py"), "prepare-task",
             "--repo", str(root), "--expected-head", head, "--task-id", "T001", "--round-size", "2"],
            check=True, capture_output=True, encoding="utf-8", errors="replace")
        isolate = json.loads(prepared.stdout)["steps"][0]["result"]
        worktree = Path(isolate["worktree"])
        subprocess.run([sys.executable, "-B", str(PROJECT_ROOT / "scripts/isolation.py"),
                        "activate-task", "--repo", str(worktree), "--base", head, "--task-id", "T001",
                        "--agent", "build_t001", "--task-file", ".project/tasks/T001-demo.md",
                        "--task-branch", isolate["task_branch"]], check=True, capture_output=True)
        (worktree / "src").mkdir()
        (worktree / "src/app.py").write_bytes("print('hello')\n".encode("utf-8"))
        return worktree

    def isolation_cli(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-B", str(PROJECT_ROOT / "scripts/isolation.py"), *args],
            capture_output=True, encoding="utf-8", errors="replace")

    def service(self) -> Path:
        """A stand-in for something outside the product that the Verify needs."""
        return self.root.parent / "service-ready"

    def fail_parallel_finish(self, root: Path) -> Path:
        """Dispatch T001 in a parallel isolate, then fail its finish on a missing outside service."""
        worktree = self.hand_dispatch_parallel(
            root, f"set -e\ntest -f '{self.service().as_posix()}'\npython3 src/app.py")
        failed = self.driver(root, "finish", "--task-id", "T001")
        self.assertEqual(failed["status"], "blocked", failed)
        self.assertEqual(failed["reason"], "Verify failed in the isolate")
        self.assertEqual(run_git(root, "for-each-ref", "refs/gsd-path/task-authorizations/T001").stdout, "")
        record = self.attempt(root)
        self.assertEqual(record["agent"], "build_t001")
        self.assertEqual(record["outcome"], "blocked")
        return worktree

    def attempt(self, root: Path) -> dict:
        return json.loads((dispatch_driver.records_root(root) / "T001/attempt-1/state.json")
                          .read_text(encoding="utf-8"))

    def reauthorize(self, root: Path, *extra: str, reason: str = "The service was down.") -> subprocess.CompletedProcess:
        return self.isolation_cli("activate-task", "--repo", str(root), "--task-id", "T001",
                                  "--reauthorize", "--reason", reason, *extra)

    def deactivate(self, worktree: Path) -> None:
        done = self.isolation_cli("deactivate-task", "--repo", str(worktree), "--task-id", "T001",
                                  "--task-branch", "gsd-path-task/T001")
        self.assertEqual(done.returncode, 0, done.stderr)


class DispatchDriverRoundTests(DispatchDriverCase):
    def test_default_resource_uses_packaged_bundle_and_installed_skill_resources(self) -> None:
        names = (
            "references/coder.md",
            "references/reviewer.md",
            "templates/task.md",
            "templates/wave-review.md",
            "templates/wave-panel.md",
            "templates/skeptic.md",
        )
        for name in names:
            self.assertEqual(dispatch_driver.default_resource(name),
                             (PROJECT_ROOT / "skills/gsd-path" / name).resolve())

        installed_driver = PROJECT_ROOT / "skills/gsd-path-build/scripts/dispatch_driver.py"
        with mock.patch.object(dispatch_driver, "__file__", str(installed_driver)):
            for name in names:
                self.assertEqual(dispatch_driver.default_resource(name),
                                 (installed_driver.parent.parent / name).resolve())

        package = self.root / "package"
        package_driver = package / "scripts/dispatch_driver.py"
        package_driver.parent.mkdir(parents=True)
        package_driver.touch()
        canonical = package / "skills/gsd-path"
        coder = canonical / "references/coder.md"
        coder.parent.mkdir(parents=True)
        coder.touch()
        with mock.patch.object(dispatch_driver, "__file__", str(package_driver)):
            self.assertEqual(dispatch_driver.default_resource("references/coder.md"), coder.resolve())
            self.assertIsNone(dispatch_driver.default_resource("references/reviewer.md"))

    def test_require_files_preserves_explicit_override_and_rejects_missing_path(self) -> None:
        custom = self.root / "custom.md"
        custom.write_text("custom resource\n", encoding="utf-8")
        parser = argparse.ArgumentParser()
        arguments = argparse.Namespace(role_brief=custom)
        dispatch_driver.require_files(parser, arguments, "role_brief")
        self.assertEqual(arguments.role_brief, custom.resolve())

        missing = self.root / "missing.md"
        arguments = argparse.Namespace(role_brief=missing)
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            dispatch_driver.require_files(parser, arguments, "role_brief")

    def test_dispatch_blocks_requested_original_wave_while_repair_is_pending(self) -> None:
        current = self.bare_round(2)
        ready = {
            "current_wave": 4,
            "repair_for_wave": 1,
            "ready": [],
        }
        with ExitStack() as patches:
            patches.enter_context(
                mock.patch.object(dispatch_driver.build_state, "ready", return_value=ready)
            )
            patches.enter_context(mock.patch.object(current, "in_flight_states", return_value=[]))
            checkpoint = patches.enter_context(
                mock.patch.object(current, "checkpoint_bookkeeping")
            )
            with self.assertRaises(dispatch_driver.DriverStop) as raised:
                current.dispatch_ready()

        self.assertIn("waiting on blocked wave 1", str(raised.exception))
        checkpoint.assert_not_called()

    def test_dispatch_accepts_and_launches_selected_repair_wave(self) -> None:
        current = self.bare_round(4)
        ready = {
            "current_wave": 4,
            "repair_for_wave": 1,
            "ready": [{
                "id": "T003",
                "title": "Repair finding",
                "wave": 4,
                "status": "pending",
                "deps": ["T001"],
                "files": ["src/t003.py"],
                "task_file": ".project/tasks/T003-fix.md",
                "verify_heavy": False,
            }],
        }

        def run_step(action, *args):
            if action == "prepare-task":
                return [{"result": {
                    "worktree": str(self.root / "repair-worktree"),
                    "task_branch": "gsd-path-task/T003",
                    "mode": "parallel",
                }}]
            return []

        with ExitStack() as patches:
            patches.enter_context(
                mock.patch.object(dispatch_driver.build_state, "ready", return_value=ready)
            )
            patches.enter_context(mock.patch.object(current, "in_flight_states", return_value=[]))
            patches.enter_context(mock.patch.object(current, "checkpoint_bookkeeping"))
            patches.enter_context(mock.patch.object(current, "admit"))
            patches.enter_context(mock.patch.object(dispatch_driver, "attempts_used", return_value=0))
            patches.enter_context(mock.patch.object(dispatch_driver, "retain_selection", return_value={}))
            patches.enter_context(
                mock.patch.object(dispatch_driver, "selected_command", return_value=({}, {"model": "fixture"}))
            )
            patches.enter_context(
                mock.patch.object(dispatch_driver.isolation, "current_sha", return_value="a" * 40)
            )
            patches.enter_context(mock.patch.object(current, "runner", side_effect=run_step))
            patches.enter_context(mock.patch.object(dispatch_driver.isolation, "activate_task"))
            launch = patches.enter_context(mock.patch.object(current, "launch"))
            current.dispatch_ready()

        self.assertEqual(launch.call_args.args[0]["task_id"], "T003")
        self.assertEqual(launch.call_args.args[0]["wave"], 4)

    def test_completed_repair_round_stops_cleanly_while_original_wave_waits(self) -> None:
        current = self.bare_round(4)
        ready = {
            "current_wave": 1,
            "blocked_review": {"wave": 1, "cycle": 1, "waiting_waves": [2]},
            "ready": [],
        }
        with ExitStack() as patches:
            patches.enter_context(
                mock.patch.object(dispatch_driver.build_state, "ready", return_value=ready)
            )
            patches.enter_context(mock.patch.object(current, "in_flight_states", return_value=[]))
            checkpoint = patches.enter_context(
                mock.patch.object(current, "checkpoint_bookkeeping")
            )
            result = current.dispatch_ready()

        self.assertTrue(result)
        checkpoint.assert_called_once()

    def test_repair_wave_numbered_last_runs_before_the_pending_wave(self) -> None:
        root = self.root
        self.fixture(root, wave_t002=2)

        def ready() -> dict:
            return dispatch_driver.build_state.ready(str(root))

        def blocked_reason(wave: int) -> str:
            receipt = self.round(root, "--wait", "60", wave=wave)
            self.assertEqual(receipt["status"], "blocked", receipt)
            self.assertEqual(receipt["dispatched"], [])
            return receipt["blocked"][0]["reason"]

        self.assertEqual(self.round(root, "--wait", "60")["status"], "done")
        self.assertEqual(ready()["unreviewed_waves"], [1])
        self.assertEqual(self.review(root, "--wait", "60", verdict="blocked")["status"], "blocked")
        created = self.driver(root, "fix-tasks", "--wave", "1", "--cycle", "1")
        self.assertEqual(created["status"], "created", created)
        self.assertEqual(created["plan_wave"], 3)  # after pending wave 2

        payload = ready()
        self.assertNotIn("unreviewed_waves", payload)
        self.assertEqual(payload["current_wave"], 3)
        self.assertEqual(payload["repair_for_wave"], 1)
        self.assertEqual([item["id"] for item in payload["ready"]], ["T003"])
        self.assertEqual(blocked_reason(2),
                         "wave 2 is waiting on blocked wave 1; dispatch repair wave 3 first")

        repair = self.round(root, "--wait", "60", wave=3)
        self.assertEqual([item["task"] for item in repair["landed"]], ["T003"], repair)
        payload = ready()
        self.assertEqual(payload["ready"], [])
        self.assertEqual(payload["blocked_review"], {"wave": 1, "cycle": 1, "waiting_waves": [2]})
        self.assertEqual(blocked_reason(2), "wave 2 has unfinished tasks but wave 1 review cycle 1 "
                                            "is blocked; it must pass before dispatch")

        self.assertEqual(self.review(root, "--wait", "60", cycle=2)["status"], "pass")
        self.assertEqual([item["id"] for item in ready()["ready"]], ["T002"])
        product = self.round(root, "--wait", "60", wave=2)
        self.assertEqual([item["task"] for item in product["landed"]], ["T002"], product)

    def test_mutating_commands_refuse_a_held_repository_lock(self) -> None:
        root = self.root
        head = self.fixture(root)
        with dispatch_driver.acquire_lock(root):
            receipts = [self.round(root),
                        self.driver(root, "finish", "--task-id", "T001"),
                        self.driver(root, "answer", "--task-id", "T001", "--answer", "hello")]
            for receipt in receipts:
                self.assertEqual(receipt["status"], "blocked", receipt)
                self.assertEqual(receipt["reason"],
                                 "another dispatch_driver invocation holds the lock")
            self.assertEqual(self.driver(root, "status")["dispatches"], [])
            self.assertEqual(self.head(root), head)
            self.assertEqual(run_git(root, "status", "--porcelain").stdout, "")
        receipt = self.round(root, "--wait", "60")
        self.assertEqual(receipt["status"], "done", receipt)

    def test_parallel_round_lands_both_tasks_and_retires_isolates(self) -> None:
        root = self.root
        self.fixture(root)
        receipt = self.round(root, "--wait", "60")
        self.assertEqual(receipt["status"], "done", receipt)
        self.assertEqual(sorted(item["task"] for item in receipt["landed"]), ["T001", "T002"])
        self.assertTrue(all(item["mode"] == "parallel" for item in receipt["landed"]))
        subjects = self.subjects(root)
        self.assertIn("T001: Demo task T001", subjects)
        self.assertIn("T002: Demo task T002", subjects)
        self.assertEqual(subjects[0], "build: record dispatch bookkeeping")
        self.assertEqual(self.branches(root), ["gsd-path/M001"])
        self.assertEqual(run_git(root, "status", "--porcelain").stdout, "")
        # Only a landing whose parent is the recorded base proves the verified tree.
        ledger = (root / ".project/build/verify-ledger.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(ledger), 1)
        self.assertEqual([item["ledger"] for item in receipt["landed"]], [True, False])
        # A parallel Verify runs in a reproduced sidecar of the isolate, like
        # the serial one: cwd names the sidecar, worktree the task checkout.
        for item in receipt["landed"]:
            self.assertNotEqual(item["verify"]["cwd"], item["verify"]["worktree"])
            self.assertTrue(item["verify"]["location"].startswith("sidecar gsd-path-verify/task-"))
            self.assertRegex(item["verify"]["base"], r"^[0-9a-f]{40}$")
        for task in ("T001", "T002"):
            text = (root / f".project/tasks/{task}-demo.md").read_text(encoding="utf-8")
            self.assertIn("status: done", text)
            self.assertIn("orchestrator Verify (sidecar gsd-path-verify/task-", text)
        dispatches = self.driver(root, "status")["dispatches"]
        self.assertEqual([d["outcome"] for d in dispatches], ["landed", "landed"])

    def test_serial_rounds_reproduce_in_the_sidecar_and_unlock_dependents(self) -> None:
        root = self.root
        self.fixture(root, deps_t002="[T001]")
        receipt = self.round(root, "--wait", "60")
        self.assertEqual(receipt["status"], "done", receipt)
        self.assertEqual([item["task"] for item in receipt["landed"]], ["T001", "T002"])
        self.assertTrue(all(item["mode"] == "serial" for item in receipt["landed"]))
        self.assertEqual(self.branches(root), ["gsd-path/M001"])
        text = (root / ".project/tasks/T001-demo.md").read_text(encoding="utf-8")
        self.assertIn("orchestrator Verify (sidecar gsd-path-verify/task-t001-verify): pass", text)
        self.assertEqual(run_git(root, "status", "--porcelain").stdout, "")

    def test_question_blocks_until_answered_then_redispatches_the_same_isolate(self) -> None:
        root = self.root
        head = self.fixture(root, deps_t002="[T001]")
        receipt = self.round(root, "--wait", "60", mode="question")
        self.assertEqual(receipt["status"], "question", receipt)
        self.assertIn("which greeting?", receipt["questions"][0]["question"])
        self.assertEqual(self.head(root), head)
        again = self.round(root, mode="question")
        self.assertEqual(again["status"], "question", again)
        self.assertEqual(self.head(root), head)
        self.assertIn("no open question", json.dumps(
            self.driver(root, "answer", "--task-id", "T002", "--answer", "hello")))
        refused = self.driver(root, "finish", "--task-id", "T001")
        self.assertEqual(refused["status"], "blocked")
        self.assertIn("record is question", refused["reason"])
        answered = self.driver(root, "answer", "--task-id", "T001", "--answer", "hello — INTENT SC1")
        self.assertEqual(answered["status"], "answered")
        receipt = self.round(root, "--wait", "60")
        self.assertEqual(receipt["status"], "done", receipt)
        self.assertEqual([item["task"] for item in receipt["landed"]], ["T001", "T002"])
        text = (root / ".project/tasks/T001-demo.md").read_text(encoding="utf-8")
        self.assertIn("NEEDS-ORCHESTRATOR: which greeting?", text)
        self.assertIn("Orchestrator answer: hello — INTENT SC1", text)
        self.assertIn("status: done", text)
        dispatches = self.driver(root, "status")["dispatches"]
        self.assertEqual(dispatches[0]["attempt"], 2)

    def test_interrupted_redispatch_preserves_the_answer_for_retry(self) -> None:
        root = self.root
        head = self.fixture(root, deps_t002="[T001]")
        self.assertEqual(self.round(root, "--wait", "60", mode="question")["status"], "question")
        self.driver(root, "answer", "--task-id", "T001", "--answer", "hello")
        current = dispatch_driver.Round(root, argparse.Namespace(project_dir=".project", wave=1, wait=None))
        with mock.patch.object(dispatch_driver, "spawn", side_effect=dispatch_driver.DriverStop("interrupted")):
            receipt = current.run()
        self.assertEqual(receipt["status"], "blocked", receipt)
        state = self.driver(root, "status")["dispatches"][0]
        self.assertEqual(state["outcome"], "question")
        self.assertTrue(state["answered"])
        self.assertEqual(self.head(root), head)
        receipt = self.round(root, "--wait", "60")
        self.assertEqual(receipt["status"], "done", receipt)
        self.assertEqual([item["task"] for item in receipt["landed"]], ["T001", "T002"])

    def test_orphaned_active_task_blocks_bookkeeping_and_completion(self) -> None:
        root = self.root
        head = self.fixture(root, deps_t002="[T001]")
        task = root / ".project/tasks/T001-demo.md"
        self.assertEqual(self.round(root, "--wait", "60", mode="question")["status"], "question")
        record = root / ".git/gsd-path/dispatch/gsd-path-M001/T001/attempt-1/state.json"
        state = json.loads(record.read_text(encoding="utf-8"))
        state["outcome"] = "redispatched"
        record.write_bytes(json.dumps(state).encode("utf-8"))
        before = task.read_bytes()
        receipt = self.round(root)
        self.assertEqual(receipt["status"], "blocked", receipt)
        self.assertEqual(receipt["blocked"][0]["tasks"], ["T001"])
        self.assertEqual(self.head(root), head)
        self.assertEqual(task.read_bytes(), before)

    def test_child_exit_receipt_preserves_parent_state_and_is_loaded_by_status(self) -> None:
        root = self.root
        self.fixture(root)
        attempt = root / ".git/gsd-path/dispatch/gsd-path-M001/T001/attempt-1"
        attempt.mkdir(parents=True)
        record = attempt / "state.json"
        state = {"task_id": "T001", "worktree": str(root), "pid": 123,
                 "command": [sys.executable, "-c", "raise SystemExit(7)"]}
        record.write_bytes(json.dumps(state).encode("utf-8"))
        before = record.read_bytes()
        (attempt / "brief.md").write_bytes("brief".encode("utf-8"))
        subprocess.run([sys.executable, "-B", str(SCRIPT), "_child", "--state", str(record)],
                       check=True, capture_output=True)
        self.assertEqual(record.read_bytes(), before)
        completion = json.loads((attempt / "exit.json").read_text(encoding="utf-8"))
        self.assertEqual(completion["exit_code"], 7)
        self.assertFalse(completion["timed_out"])
        self.assertTrue(completion["finished_at"])
        loaded = self.driver(root, "status")["dispatches"][0]
        self.assertEqual(loaded["pid"], 123)
        self.assertEqual(loaded["exit_code"], 7)
        self.assertEqual(loaded["finished_at"], completion["finished_at"])

    def test_failed_verify_lands_nothing_and_reports_the_output(self) -> None:
        root = self.root
        head = self.fixture(root, deps_t002="[T001]")
        receipt = self.round(root, "--wait", "60", mode="badverify")
        self.assertEqual(receipt["status"], "blocked", receipt)
        self.assertIn("Verify failed", receipt["blocked"][0]["reason"])
        self.assertEqual(receipt["blocked"][0]["execution"]["exit_code"], 1)
        self.assertEqual(self.head(root), head)
        self.assertNotIn("gsd-path-verify/task-t001-verify", self.branches(root))
        text = (root / ".project/tasks/T001-demo.md").read_text(encoding="utf-8")
        self.assertIn("orchestrator Verify (sidecar gsd-path-verify/task-t001-verify): fail", text)
        again = self.round(root, mode="badverify")
        self.assertEqual(again["status"], "blocked", again)
        self.assertTrue(again["blocked"][0]["reported"])
        self.assertEqual(self.head(root), head)

    def test_child_without_result_line_is_blocked_not_landed(self) -> None:
        root = self.root
        head = self.fixture(root, deps_t002="[T001]")
        receipt = self.round(root, "--wait", "60", mode="silent")
        self.assertEqual(receipt["status"], "blocked", receipt)
        self.assertIn("no RESULT line", receipt["blocked"][0]["reason"])
        self.assertEqual(self.head(root), head)

    def test_blocked_serial_task_checkpoint_and_retry_retires_verify_sidecar(self) -> None:
        root = self.root
        self.fixture(root, wave_t002=2)
        receipt = self.round(root, "--wait", "60", mode="blocked")
        self.assertEqual(receipt["status"], "blocked", receipt)
        self.assertEqual(receipt["blocked"][0]["reason"], "child returned blocked")
        self.assertIn("RESULT: T001 blocked", receipt["blocked"][0]["stdout_tail"])

        task_path = root / ".project/tasks/T001-demo.md"
        task_text = task_path.read_text(encoding="utf-8")
        fields, error = dispatch_driver.isolation.task_frontmatter(task_text)
        self.assertIsNone(error)
        self.assertEqual(fields["status"], "blocked")
        base = fields["base"]
        verify_path = dispatch_driver.isolation.sidecar_root(
            root.resolve(), "verify", "task-t001-verify"
        )
        self.assertFalse(verify_path.exists())
        self.assertNotIn("gsd-path-verify/task-t001-verify", self.branches(root))

        with task_path.open("a", encoding="utf-8") as log:
            log.write("- orchestrator recorded the blocked attempt\n")
        run_git(root, "add", ".project/tasks/T001-demo.md")
        run_git(root, "commit", "-q", "-m", "build: record blocked task")
        recovered = dispatch_driver.isolation.recover(root, Path(".project/tasks"))["tasks"][0]
        self.assertEqual(recovered["verdict"], "reconcile", recovered)
        self.assertEqual(recovered["base"], base)

        blocked_round = self.round(root, "--wait", "60", mode="ready")
        self.assertEqual(blocked_round["status"], "blocked", blocked_round)
        self.assertNotIn("serial task advanced past its base", blocked_round["blocked"][0]["reason"])

        task_text = task_path.read_text(encoding="utf-8")
        for key, value in (("status", "pending"), ("agent", "null"),
                           ("base", "null"), ("worktree", "null"), ("task_branch", "null")):
            task_text = re.sub(rf"(?m)^{key}: .*?$", f"{key}: {value}", task_text, count=1)
        task_path.write_bytes(task_text.encode("utf-8"))
        run_git(root, "add", ".project/tasks/T001-demo.md")
        run_git(root, "commit", "-q", "-m", "build: reset blocked task for retry")

        retry = self.round(root, "--wait", "60", mode="ready")
        self.assertEqual(retry["status"], "done", retry)
        self.assertEqual([item["task"] for item in retry["landed"]], ["T001"])
        self.assertFalse(verify_path.exists())

    def test_blocked_serial_cleanup_replays_after_interruption(self) -> None:
        root = self.root
        self.fixture(root, wave_t002=2)
        verify_path = dispatch_driver.isolation.sidecar_root(
            root.resolve(), "verify", "task-t001-verify"
        )
        arguments = [
            "round", "--wave", "1", "--wait", "60", "--child-command",
            f"{sys.executable} {root / 'fake_coder.py'}", "--role-brief", str(ROLE_BRIEF),
            "--task-template", str(TASK_TEMPLATE), "--repo", str(root),
        ]
        output = io.StringIO()
        with mock.patch.object(
            dispatch_driver.isolation,
            "retire_unused_verify",
            side_effect=KeyboardInterrupt,
        ), mock.patch.dict(os.environ, {"FAKE_MODE": "blocked"}), self.holding_wrappers(), \
                redirect_stdout(output), self.assertRaises(KeyboardInterrupt):
            dispatch_driver.main(arguments)

        task_path = root / ".project/tasks/T001-demo.md"
        fields, error = dispatch_driver.isolation.task_frontmatter(
            task_path.read_text(encoding="utf-8")
        )
        self.assertIsNone(error)
        self.assertEqual(fields["status"], "blocked")
        self.assertTrue(verify_path.is_dir())

        replay = self.round(root, "--wait", "60", mode="blocked")

        self.assertEqual(replay["status"], "blocked", replay)
        self.assertIn("RESULT: T001 blocked", replay["blocked"][0]["stdout_tail"])
        self.assertFalse(verify_path.exists())

    def test_blocked_serial_cleanup_preserves_dirty_sidecar_and_repeats_reason(self) -> None:
        root = self.root
        self.fixture(root, wave_t002=2)
        verify_path = dispatch_driver.isolation.sidecar_root(
            root.resolve(), "verify", "task-t001-verify"
        )
        first = self.round(
            root, "--wait", "60", mode="blockeddirty", FAKE_VERIFY_DIR=str(verify_path)
        )
        self.assertEqual(first["status"], "blocked", first)
        self.assertIn(str(verify_path), first["blocked"][0]["reason"])
        self.assertTrue((verify_path / "unexpected.txt").is_file())

        replay = self.round(root, "--wait", "60", mode="ready")

        self.assertEqual(replay["status"], "blocked", replay)
        self.assertTrue(replay["blocked"][0]["reported"])
        self.assertIn(str(verify_path), replay["blocked"][0]["reason"])
        self.assertTrue((verify_path / "unexpected.txt").is_file())

    def test_in_progress_serial_task_with_bookkeeping_advance_is_actionable(self) -> None:
        root = self.root
        self.fixture(root, wave_t002=2)
        question = self.round(root, "--wait", "60", mode="question")
        self.assertEqual(question["status"], "question", question)
        task_path = root / ".project/tasks/T001-demo.md"
        with task_path.open("a", encoding="utf-8") as log:
            log.write("- orchestrator bookkeeping\n")
        run_git(root, "add", ".project/tasks/T001-demo.md")
        run_git(root, "commit", "-q", "-m", "build: record task bookkeeping")

        receipt = self.round(root, "--wait", "60", mode="ready")

        self.assertEqual(receipt["status"], "blocked", receipt)
        self.assertIn("reconcile the attempt and any retained Verify sidecar", receipt["blocked"][0]["reason"])
        diagnostic_command = re.search(
            r"inventory it with `([^`]+)`", receipt["blocked"][0]["reason"]
        )
        self.assertIsNotNone(diagnostic_command, receipt["blocked"][0]["reason"])
        self.assertEqual(
            shlex.split(diagnostic_command.group(1)),
            [
                sys.executable,
                "-B",
                str((PROJECT_ROOT / "scripts/pipeline_diagnose.py").resolve()),
                "diagnose",
                "--repo",
                str(root.resolve()),
            ],
        )
        self.assertEqual(receipt["dispatched"], [])
        self.assertEqual(receipt["landed"], [])
        self.assertTrue(dispatch_driver.isolation.sidecar_root(
            root.resolve(), "verify", "task-t001-verify"
        ).is_dir())
        self.assertIn("status: in-progress", task_path.read_text(encoding="utf-8"))

    def test_later_wave_blocks_while_an_earlier_wave_is_unfinished(self) -> None:
        root = self.root
        head = self.fixture(root, wave_t002=2)
        note = root / ".project/review-note.md"
        note.write_bytes("Pending bookkeeping\n".encode("utf-8"))
        receipt = self.round(root, wave=2)
        self.assertEqual(receipt["status"], "blocked", receipt)
        self.assertEqual(receipt["blocked"][0]["reason"],
                         "wave 1 is still unfinished; run round --wave 1 first")
        self.assertEqual(receipt["landed"], [])
        self.assertEqual(receipt["dispatched"], [])
        self.assertEqual(self.head(root), head)
        self.assertEqual(run_git(root, "status", "--porcelain").stdout,
                         "?? .project/review-note.md\n")

    def test_round_stops_at_the_wave_boundary(self) -> None:
        root = self.root
        self.fixture(root, wave_t002=2)
        receipt = self.round(root, "--wait", "60")
        self.assertEqual(receipt["status"], "done", receipt)
        self.assertEqual(receipt["wave"], 1)
        self.assertEqual([item["task"] for item in receipt["landed"]], ["T001"])
        self.assertIn("status: pending", (root / ".project/tasks/T002-demo.md").read_text(encoding="utf-8"))
        repeated = self.round(root, "--wait", "60")
        self.assertEqual(repeated["status"], "done", repeated)
        self.assertEqual(repeated["wave"], 1)
        self.assertEqual(repeated["dispatched"], [])
        receipt = self.round(root, "--wait", "60", wave=2)
        self.assertEqual(receipt["wave"], 2)
        self.assertEqual([item["task"] for item in receipt["landed"]], ["T002"])


class DispatchDriverEarlierVerifyTests(DispatchDriverCase):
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

        receipt = self.round(root, "--wait", "60", wave=2)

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
        self.assertEqual(receipt["base"], head)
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
        self.assertEqual(self.head(root), head)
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
                self.assertEqual(self.head(root), head)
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
        self.assertEqual(receipt["blocked"][0]["reason"],
                         f"previous cycle review is missing: {root.resolve() / '.project/review/wave-1.cycle1.md'}")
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


class DispatchDriverTests(DispatchDriverCase):
    def test_helper_json_falls_back_to_the_bundled_helper_the_runtime_lacks(self) -> None:
        runtime = self.root.parent / "runtime"
        runtime.mkdir()
        (runtime / "review_panel.py").write_bytes(b'print(\'{"source": "runtime"}\')\n')
        receipt: dict = {"steps": []}
        with mock.patch.object(dispatch_driver, "_RUNTIME_ROOT", runtime):
            result = dispatch_driver.helper_json(receipt, "review_panel.py", cwd=self.root)
            self.assertEqual(result["source"], "runtime")
            bundled = dispatch_driver.helper_script("token_budget.py")
        self.assertEqual(bundled, Path(dispatch_driver.__file__).resolve().parent / "token_budget.py")

    def test_fix_tasks_resumes_after_only_first_batch_was_written(self) -> None:
        root = self.root
        self.fixture(root)
        reviewer = root / "fake_reviewer.py"
        reviewer.write_bytes(reviewer.read_text(encoding="utf-8").replace(' and task == tasks[0]', '').encode("utf-8"))
        run_git(root, "commit", "-qam", "fixture: block both tasks")
        self.assertEqual(self.round(root, "--wait", "60")["status"], "done")
        self.assertEqual(self.review(root, "--wait", "60", verdict="blocked")["status"], "blocked")
        write = dispatch_driver._common.atomic_write

        def interrupt(path, text):
            if path.name == "T004-fix-wave-1-cycle-1.md":
                raise dispatch_driver.DriverStop("interrupted second batch")
            return write(path, text)

        options = argparse.Namespace(project_dir=".project", wave=1, cycle=1)
        with mock.patch.object(dispatch_driver._common, "atomic_write", side_effect=interrupt):
            stopped = dispatch_driver.fix_tasks(root, options)
        self.assertEqual(stopped["status"], "blocked", stopped)
        first = root / ".project/tasks/T003-fix-wave-1-cycle-1.md"
        first_bytes = first.read_bytes()
        receipt = self.driver(root, "fix-tasks", "--wave", "1", "--cycle", "1")
        self.assertEqual(receipt["status"], "created", receipt)
        self.assertEqual([item["task"] for item in receipt["created"]], ["T004"])
        self.assertEqual([item["task"] for item in receipt["existing"]], ["T003"])
        self.assertEqual(first.read_bytes(), first_bytes)
        self.assertIsNotNone(receipt["checkpoint"])
        self.assertEqual(run_git(root, "status", "--porcelain").stdout, "")
        self.assertEqual(self.round(root, "--wait", "60", wave=2)["status"], "done")

    def test_child_collection_recovers_after_source_removal(self) -> None:
        self.fixture(self.root)
        base = self.head(self.root)
        sidecar = dispatch_driver.isolation.isolate_verify(self.root, base, "collection-recovery")
        relative = ".project/review/wave-1.cycle1.skeptic-t001_ac1.md"
        staged = Path(sidecar["worktree"]) / relative
        staged.parent.mkdir(parents=True, exist_ok=True)
        staged.write_bytes("validated skeptic output".encode("utf-8"))
        record = self.root / ".project/collection-state.json"
        state = {**sidecar, "relative": relative, "exit_code": 0, "_path": str(record)}
        dispatch_driver.save_state(record, state)
        receipt = {"steps": []}
        collect = dispatch_driver.isolation.collect_artifact

        def interrupted(*args):
            collect(*args)
            raise RuntimeError("interrupted after collection")

        with mock.patch.object(dispatch_driver.isolation, "collect_artifact", side_effect=interrupted):
            with self.assertRaisesRegex(RuntimeError, "interrupted after collection"):
                dispatch_driver.collect_file(self.root, receipt, state, lambda path: {"verdict": "refuted"})
        self.assertFalse(staged.exists())
        state = dispatch_driver.load_state(record)
        dispatch_driver.collect_file(self.root, receipt, state,
                                     lambda path: self.fail("resume must use persisted validation"))
        self.assertEqual(state["outcome"], "collected")
        self.assertEqual(state["verdict"], "refuted")
        self.assertEqual((self.root / relative).read_text(encoding="utf-8"), "validated skeptic output")
        self.assertFalse(Path(sidecar["worktree"]).exists())
        self.assertEqual(receipt["steps"][0]["script"], "isolation.py collect-artifact")

    def test_skeptics_run_once_per_locator_and_fix_tasks_batches_what_stands(self) -> None:
        root = self.root
        self.fixture(root)
        self.set_deep_review_with_skeptics(root)
        self.assertEqual(self.round(root, "--wait", "60")["status"], "done")
        review = self.review(root, "--wait", "60", verdict="blocked")
        self.assertEqual(review["status"], "blocked", review)
        locators = review["findings"]["skeptic_groups"]
        self.assertTrue(locators, review["findings"])
        self.assertEqual(self.driver(root, "fix-tasks", "--wave", "1", "--cycle", "1")["escalation"],
                         ["skeptic_groups"])
        receipt = self.skeptics(root, "--wait", "60", default_resources=True)
        self.assertEqual(receipt["status"], "done", receipt)
        self.assertEqual({key: item["verdict"] for key, item in receipt["skeptics"].items()},
                         {locator: "stands" for locator in locators})
        for locator in locators:
            text = (root / f".project/review/wave-1.cycle1.skeptic-{locator}.md").read_text(encoding="utf-8")
            self.assertIn(f"- Criterion locator: {locator}", text)
        self.assertEqual(receipt["findings"]["skeptic_groups"], [])
        self.assertEqual(sorted(receipt["findings"]["fix_groups"]), sorted(locators))
        self.assertEqual(self.branches(root), ["gsd-path/M001"])
        again = self.skeptics(root, "--wait", "60")
        self.assertEqual(again["status"], "done", again)
        self.assertFalse([step for step in again["steps"] if step["script"] == "isolation.py isolate-verify"])
        fixes = self.driver(root, "fix-tasks", "--wave", "1", "--cycle", "1")
        self.assertEqual(fixes["status"], "created", fixes)
        self.assertEqual(run_git(root, "status", "--porcelain").stdout, "")

    def test_skeptics_that_refute_everything_leave_the_ruling_to_the_user(self) -> None:
        root = self.root
        self.fixture(root)
        self.set_deep_review_with_skeptics(root)
        self.assertEqual(self.round(root, "--wait", "60")["status"], "done")
        self.assertEqual(self.review(root, "--wait", "60", verdict="blocked")["status"], "blocked")
        receipt = self.skeptics(root, "--wait", "60", verdict="refuted")
        self.assertEqual(receipt["status"], "done", receipt)
        self.assertTrue(receipt["findings"]["all_refuted"], receipt["findings"])
        self.assertEqual(self.driver(root, "fix-tasks", "--wave", "1", "--cycle", "1")["escalation"],
                         ["all_refuted"])

    def test_skeptics_report_none_for_a_passing_cycle_and_escalate_structural_blockers(self) -> None:
        root = self.root
        self.fixture(root)
        self.set_deep_review_with_skeptics(root)
        self.assertEqual(self.round(root, "--wait", "60")["status"], "done")
        receipt = self.skeptics(root, "--wait", "60")
        self.assertEqual(receipt["status"], "escalate", receipt)
        self.assertEqual(receipt["escalation"], ["structural_blockers"])
        self.assertEqual(self.review(root, "--wait", "60")["status"], "pass")
        self.assertEqual(self.skeptics(root, "--wait", "60")["status"], "none")

    def state(self, root: Path) -> str:
        state, _, _ = pipeline_state.load_state(root)
        return f"{state.phase}/{state.status}"

    def test_round_enters_build_from_plan_done_and_checkpoints_the_transition(self) -> None:
        root = self.root
        self.fixture(root, state=("plan", "done"))
        receipt = self.round(root, "--wait", "60", default_resources=True)
        self.assertEqual(receipt["status"], "done", receipt)
        self.assertEqual(self.state(root), "build/active")
        self.assertIn("build: start milestone", self.subjects(root))
        self.assertIn("build started", (root / ".project/STATE.md").read_text(encoding="utf-8"))

    @unittest.skipIf(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0),
                     "needs POSIX permissions")
    def test_round_stops_before_entry_when_worktree_creation_is_refused(self) -> None:
        root = self.root
        head = self.fixture(root, state=("plan", "done"))
        managed = root.parent / "managed"
        registry = root / ".git" / "worktrees"
        registry.mkdir()
        registry.chmod(0o555)  # what the Claude Code sandbox does from 2.1.325
        self.addCleanup(lambda: registry.is_dir() and registry.chmod(0o755))
        state = (root / ".project/STATE.md").read_bytes()

        receipt = self.round(root, "--wait", "60", default_resources=True,
                             GSD_PATH_WORKTREE_ROOT=str(managed), PATH=os.defpath)

        self.assertEqual(receipt["status"], "blocked", receipt)
        self.assertEqual(receipt["blocked"][0]["code"], "worktree-refused")
        reason = receipt["blocked"][0]["reason"]
        self.assertIn("worktree creation was refused", reason)
        self.assertIn("a sandbox that refuses writes under", reason)
        self.assertIn("Installed Claude Code: unknown", reason)
        self.assertIn("Workaround: pin Claude Code below 2.1.325", reason)
        self.assertEqual(receipt["dispatched"], [])
        self.assertEqual(((root / ".project/STATE.md").read_bytes(), self.head(root)), (state, head))
        self.assertEqual(list((root / ".git/gsd-path/dispatch").rglob("state.json")), [])
        self.assertEqual(run_git(root, "branch", "--list", "gsd-path-*").stdout.strip(), "")
        self.assertEqual(list(registry.iterdir()), [])
        self.assertFalse(managed.exists())

        registry.chmod(0o755)
        receipt = self.round(root, "--wait", "60", default_resources=True,
                             GSD_PATH_WORKTREE_ROOT=str(managed))
        self.assertEqual(receipt["status"], "done", receipt)
        self.assertEqual(receipt["steps"][0]["result"]["status"], "ok")
        self.assertEqual(self.state(root), "build/active")

    def test_round_records_build_blocked_when_recovery_blocks(self) -> None:
        root = self.root
        head = self.fixture(root)
        task = next((root / ".project/tasks").glob("T001*.md"))  # done by hand, no landing commit
        task.write_bytes(task.read_text(encoding="utf-8").replace("status: pending", "status: done", 1)
                        .replace("agent: null", "agent: fake", 1).replace("base: null", f"base: {head}", 1).encode("utf-8"))
        run_git(root, "commit", "-qam", "task: T001 marked done outside land")
        receipt = self.round(root, "--wait", "60")
        self.assertEqual(receipt["status"], "blocked", receipt)
        self.assertEqual(receipt["blocked"][0]["reason"], "recovery blocked")
        self.assertEqual(self.state(root), "build/blocked")
        self.assertEqual(self.subjects(root)[0], "build: record blocked recovery")
        self.assertEqual(run_git(root, "status", "--porcelain").stdout, "")
        again = self.round(root, "--wait", "60")  # recovery re-enters build/active, then blocks again
        self.assertEqual(again["status"], "blocked", again)
        self.assertEqual(self.state(root), "build/blocked")
        self.assertEqual(self.subjects(root)[:3], ["build: record blocked recovery", "build: start milestone",
                                                   "build: record blocked recovery"])

    def test_complete_proves_every_wave_then_enters_ship(self) -> None:
        root = self.root
        self.fixture(root)
        self.assertEqual(self.round(root, "--wait", "60")["status"], "done")
        early = self.driver(root, "complete")
        self.assertEqual(early["status"], "blocked", early)
        self.assertEqual(early["blocked"][0]["reason"], "review cycle waves do not match PLAN.md")
        self.assertEqual(self.review(root, "--wait", "60")["status"], "pass")
        receipt = self.driver(root, "complete")
        self.assertEqual(receipt["status"], "done", receipt)
        self.assertEqual(receipt["review_cycles"], [1])
        self.assertEqual(self.state(root), "ship/active")
        self.assertEqual(self.subjects(root)[0], "build: complete milestone")
        self.assertTrue((root / ".project/build/evidence.json").is_file())
        self.assertEqual(run_git(root, "status", "--porcelain").stdout, "")

    def test_complete_passes_after_an_appended_repair_wave_re_review(self) -> None:
        # Issue #361: a blocked wave's fix lands in an appended wave; the source
        # wave's next cycle judges the repair, so completion must not demand a
        # review artifact of the repair wave's own.
        root = self.root
        self.fixture(root, wave_t002=2)
        self.assertEqual(self.round(root, "--wait", "60")["status"], "done")
        self.assertEqual(self.review(root, "--wait", "60", verdict="blocked")["status"], "blocked")
        self.assertEqual(self.driver(root, "fix-tasks", "--wave", "1", "--cycle", "1")["plan_wave"], 3)
        self.assertEqual([item["task"] for item in self.round(root, "--wait", "60", wave=3)["landed"]], ["T003"])
        self.assertEqual(self.review(root, "--wait", "60", cycle=2)["status"], "pass")
        self.assertEqual(self.round(root, "--wait", "60", wave=2)["status"], "done")
        self.assertEqual(self.review(root, "--wait", "60", wave=2)["status"], "pass")
        receipt = self.driver(root, "complete")
        self.assertEqual(receipt["status"], "done", receipt)
        self.assertEqual(receipt["review_cycles"], [2, 1])
        self.assertEqual(self.state(root), "ship/active")
        self.assertTrue((root / ".project/build/evidence.json").is_file())
        self.assertEqual(run_git(root, "status", "--porcelain").stdout, "")

    def test_complete_recovers_build_done_after_passing_review(self) -> None:
        root = self.root
        self.fixture(root)
        self.assertEqual(self.round(root, "--wait", "60")["status"], "done")
        self.assertEqual(self.review(root, "--wait", "60")["status"], "pass")
        state, _, _ = pipeline_state.load_state(root)
        pipeline_state.transition_state(root, state.json(), {"status": "done"}, "build done")
        run_git(root, "commit", "-qam", "fixture: crash-left build done")
        receipt = self.driver(root, "complete")
        self.assertEqual(receipt["status"], "done", receipt)
        self.assertEqual(receipt["review_cycles"], [1])
        self.assertEqual(self.state(root), "ship/active")
        self.assertEqual(self.subjects(root)[0], "build: complete milestone")
        self.assertTrue((root / ".project/build/evidence.json").is_file())
        self.assertEqual(run_git(root, "status", "--porcelain").stdout, "")

    def test_build_done_rejects_dispatch_and_unfinished_completion(self) -> None:
        root = self.root
        head = self.fixture(root, state=("build", "done"))
        with self.assertRaises(dispatch_driver.build_state.BuildStateError) as raised:
            dispatch_driver.build_state.ready(str(root))
        self.assertEqual(raised.exception.code, "invalid-build-state")
        receipt = self.driver(root, "complete")
        self.assertEqual(receipt["status"], "blocked", receipt)
        self.assertEqual(receipt["blocked"][0]["reason"], "wave 1 is still unfinished")
        self.assertEqual(self.state(root), "build/done")
        self.assertEqual(self.head(root), head)
        self.assertEqual(run_git(root, "status", "--porcelain").stdout, "")

    def test_fix_tasks_escalates_structural_blockers(self) -> None:
        root = self.root
        self.fixture(root)
        self.assertEqual(self.round(root, "--wait", "60")["status"], "done")
        receipt = self.driver(root, "fix-tasks", "--wave", "1", "--cycle", "1")
        self.assertEqual(receipt["status"], "escalate", receipt)
        self.assertEqual(receipt["escalation"], ["structural_blockers"])


class DispatchDriverPanelTests(DispatchDriverCase):
    def panel_options(self) -> argparse.Namespace:
        return argparse.Namespace(project_dir=".project", wave=1, cycle=1, wait=60,
                                  advertised="gpt-6-astra,claude-opus", parent_slug="gemini-pro",
                                  child_command=f"{sys.executable} {self.root / 'fake_panelist.py'} {{model}}",
                                  role_brief=PROJECT_ROOT / "skills/gsd-path-build/references/reviewer.md",
                                  template=PROJECT_ROOT / "skills/gsd-path-build/templates/wave-panel.md",
                                  child_timeout=None)

    def test_panel_resumes_missing_family_and_pending_cleanup(self) -> None:
        root = self.root
        self.fixture(root)
        self.set_panel(root, "gpt,claude")
        self.assertEqual(self.round(root, "--wait", "60")["status"], "done")
        self.assertEqual(self.review(root, "--wait", "60")["status"], "pass")
        options = self.panel_options()
        with self.holding_wrappers(), \
                mock.patch.object(dispatch_driver.isolation, "retire",
                                  side_effect=dispatch_driver.isolation.IsolationError("cleanup failed")):
            panel = dispatch_driver.Panel(root, options)
            receipt = panel.run()
        self.assertEqual(receipt["status"], "blocked", receipt)
        self.assertEqual({item["helper"] for item in receipt["blocked"]}, {"isolation.py retire"})
        self.assertNotIn("merge", receipt)
        roster = dispatch_driver.load_state(panel.root / "wave-1-cycle-1/roster.json")
        self.assertEqual(set(roster["families"]), {"gpt", "claude"})
        state = panel.states()["gpt"]
        dispatch_driver.isolation.retire(root, Path(state["worktree"]), state["branch"], False)
        shutil.rmtree(panel.root / state["task_id"])
        (root / state["relative"]).unlink()
        receipt = self.panel(root, "--wait", "60", advertised="claude-opus")
        self.assertEqual(receipt["status"], "pass", receipt)
        self.assertEqual(set(receipt["families"]), {"gpt", "claude"})
        self.assertFalse(any(item.get("cleanup_pending") for item in panel.states().values()))
        self.assertEqual(self.branches(root), ["gsd-path/M001"])

    def test_blocked_review_panel_does_not_checkpoint(self) -> None:
        for mode, advertised in (("gpt", "gpt-6-astra,claude-opus"), ("detected", "claude-opus")):
            with self.subTest(mode=mode):
                root = self.root / mode
                root.mkdir()
                self.fixture(root)
                self.set_panel(root, mode)
                self.assertEqual(self.round(root, "--wait", "60")["status"], "done")
                self.assertEqual(self.review(root, "--wait", "60", verdict="blocked")["status"], "blocked")
                head = self.head(root)
                receipt = self.panel(root, "--wait", "60", advertised=advertised)
                self.assertEqual(receipt["review_verdict"], "blocked", receipt)
                self.assertIsNone(receipt["checkpoint"])
                self.assertEqual(self.head(root), head)
                artifact = root / (receipt.get("panel") or ".project/review/wave-1.cycle1.panel.skipped.json")
                before = artifact.read_bytes()
                again = self.panel(root, "--wait", "60", advertised=advertised)
                self.assertEqual(again["status"], receipt["status"], again)
                self.assertEqual(again["review_verdict"], "blocked", again)
                self.assertIsNone(again["checkpoint"])
                self.assertEqual(artifact.read_bytes(), before)
                self.assertEqual(self.head(root), head)

    def test_review_blocks_on_a_wave_name_that_the_pinned_runtime_refuses(self) -> None:
        # Another version: its rule also refuses a name that the installed rule accepts.
        runtime = self.root / "pinned-runtime"
        shutil.copytree(PROJECT_ROOT / "scripts", runtime, ignore=shutil.ignore_patterns("__pycache__", "dev"))
        archive = runtime / "archive_milestone.py"
        source = archive.read_text(encoding="utf-8")
        rule = "def canonical_wave_files(reviews: Path) -> Sequence[WaveArtifact]:\n"
        self.assertEqual(source.count(rule), 1)
        archive.write_bytes(source.replace(
            rule, rule + '    if (reviews / "pinned-only.md").exists():\n'
                         '        raise ArchiveError("pinned version refuses pinned-only.md")\n').encode("utf-8"))
        for name, reason in (("pinned-only.md", "pinned version refuses pinned-only.md"),
                             ("wave-1.cycle1.notes.md", "canonical wave artifacts must be real")):
            with self.subTest(name=name):
                root = self.root / name
                root.mkdir()
                self.fixture(root)
                self.assertEqual(self.round(root, "--wait", "60")["status"], "done")
                (root / ".gsd-path").mkdir()
                (root / ".gsd-path/runtime.json").write_text("{}", encoding="utf-8")
                (root / ".gsd-path/status_runtime.py").write_text(f"print({str(runtime)!r})\n", encoding="utf-8")
                (root / ".project/review").mkdir(exist_ok=True)
                (root / ".project/review" / name).write_text("note\n", encoding="utf-8")
                run_git(root, "add", "-f", ".gsd-path", ".project/review")
                run_git(root, "commit", "-qm", "fixture: pinned runtime")

                receipt = self.review(root, "--wait", "60")

                self.assertEqual(receipt["status"], "blocked", receipt)
                self.assertIn(reason, receipt["blocked"][-1]["reason"])
                self.assertEqual(receipt["blocked"][-1]["helper"], "check_handoffs.py wave")
                states = dispatch_driver.latest_states(dispatch_driver.records_root(root) / "reviews")
                self.assertEqual([state["outcome"] for state in states], ["blocked"])
                self.assertFalse((root / ".project/review/wave-1.cycle1.md").exists())

    def collected_panel(self) -> list:
        """Two collected families and a passed review; return the family paths in review/."""
        self.fixture(self.root)
        self.set_panel(self.root, "gpt,claude")
        self.assertEqual(self.round(self.root, "--wait", "60")["status"], "done")
        self.assertEqual(self.review(self.root, "--wait", "60")["status"], "pass")
        return [self.root / f".project/review/wave-1.cycle1.panel.{family}.md" for family in ("claude", "gpt")]

    def assert_panel_lands(self, families: list) -> None:
        receipt = self.panel(self.root, "--wait", "60")
        self.assertEqual(receipt["status"], "pass", receipt)
        self.assertEqual(set(receipt["families"]), {"gpt", "claude"})
        merged = run_git(self.root, "show", f"HEAD:{receipt['panel']}").stdout
        self.assertIn("Family: gpt", merged)
        self.assertIn("Family: claude", merged)
        self.assertEqual([path.exists() for path in families], [False, False])
        self.assertEqual(run_git(self.root, "status", "--porcelain").stdout, "")

    def test_panel_reruns_after_a_failed_checkpoint(self) -> None:
        families = self.collected_panel()
        head = self.head(self.root)
        with self.holding_wrappers(), \
                mock.patch.object(dispatch_driver.isolation, "checkpoint",
                                  side_effect=dispatch_driver.isolation.IsolationError("commit failed")):
            failed = dispatch_driver.Panel(self.root, self.panel_options()).run()
        self.assertEqual((failed["status"], failed["blocked"][-1]["reason"]), ("blocked", "commit failed"), failed)
        self.assertEqual(self.head(self.root), head)
        self.assert_panel_lands(families)

    def test_panel_reruns_after_a_partial_family_delete(self) -> None:
        families = self.collected_panel()
        unlink, removed = Path.unlink, []

        def fail_second(path: Path, *args, **kwargs) -> None:
            if path in families:
                if removed:
                    raise PermissionError("file is in use")
                removed.append(path)
            unlink(path, *args, **kwargs)

        with self.holding_wrappers(), mock.patch.object(Path, "unlink", fail_second):
            failed = dispatch_driver.Panel(self.root, self.panel_options()).run()
        self.assertEqual(failed["status"], "blocked", failed)
        self.assertIn("file is in use", failed["blocked"][-1]["reason"])
        self.assertEqual(sum(path.exists() for path in families), 1)
        self.assert_panel_lands(families)

    def test_panel_rerun_refuses_a_changed_or_missing_family_review(self) -> None:
        families = self.collected_panel()
        with self.holding_wrappers(), \
                mock.patch.object(dispatch_driver.isolation, "checkpoint",
                                  side_effect=dispatch_driver.isolation.IsolationError("commit failed")):
            panel = dispatch_driver.Panel(self.root, self.panel_options())
            self.assertEqual(panel.run()["status"], "blocked")
        head = self.head(self.root)
        merged = self.root / ".project/review/wave-1.cycle1.panel.md"
        before = merged.read_bytes()
        saved = Path(panel.states()["gpt"]["_path"]).with_name(families[1].name)
        original = saved.read_bytes()

        def refused(path: Path) -> None:
            receipt = self.panel(self.root, "--wait", "60")
            self.assertEqual(receipt["status"], "blocked", receipt)
            self.assertEqual(receipt["blocked"][-1]["reason"], "collected panel review is missing or changed")
            self.assertEqual(receipt["blocked"][-1]["path"], str(path))
            self.assertEqual(merged.read_bytes(), before)
            self.assertEqual(self.head(self.root), head)

        families[1].write_bytes(original + b"old review\n")  # a valid saved copy does not hide it
        refused(families[1])
        families[1].unlink()
        saved.write_bytes(original + b"old review\n")
        refused(saved)
        saved.unlink()
        refused(saved)
        saved.write_bytes(original)
        self.assert_panel_lands(families)

    def test_fix_tasks_preserves_verify_lines_and_skips_carried_batches(self) -> None:
        root = self.root
        self.fixture(root)
        task = next((root / ".project/tasks").glob("T001-*.md"))
        task.write_bytes(task.read_text(encoding="utf-8").replace("python3 src/app.py", "python3 src/app.py # check A").encode("utf-8"))
        run_git(root, "commit", "-qam", "fixture: trailing verify comment")
        self.assertEqual(self.round(root, "--wait", "60")["status"], "done")
        self.assertEqual(self.review(root, "--wait", "60", verdict="blocked")["status"], "blocked")
        findings = dispatch_driver.review_findings.compute(root, ".project", 1, 1)
        for group in findings["groups"]:
            group["tasks"] = ["T001", "T002"]
        findings["fix_batches"][0]["files"] = ["src/app.py", "tests/test_app.py"]
        options = argparse.Namespace(project_dir=".project", wave=1, cycle=1)
        with mock.patch.object(dispatch_driver.review_findings, "compute", return_value=findings):
            receipt = dispatch_driver.fix_tasks(root, options)
        self.assertEqual(receipt["status"], "created", receipt)
        command = dispatch_driver._common.task_verify_command((root / receipt["created"][0]["path"]).read_text(encoding="utf-8"))
        texts = dispatch_driver.contracts._task_texts(root, ".project")
        self.assertEqual(command.splitlines(), ["set -e", *[line for source in ("T001", "T002") for line in
            ("(", dispatch_driver._common.task_verify_command(texts[source]), ")")]])
        # A source Verify ending in `exit 0` ends only its own subshell; the next one still runs.
        probe = subprocess.run([BASH, "-c", "set -e\n(\ntrue; exit 0\n)\n(\nexit 7\n)"], capture_output=True)
        self.assertEqual(probe.returncode, 7)
        (root / "tests/test_app.py").write_bytes("raise SystemExit(7)\n".encode("utf-8"))
        result = subprocess.run([BASH, "-c", command], cwd=root, capture_output=True, encoding="utf-8", errors="replace")
        self.assertEqual(result.returncode, 7, result)
        options.cycle = 2
        plan = (root / ".project/plan/PLAN.md").read_bytes()
        with mock.patch.object(dispatch_driver.review_findings, "compute", return_value=findings):
            carried = dispatch_driver.fix_tasks(root, options)
        self.assertEqual(carried["status"], "none", carried)
        self.assertEqual(carried["carried"], findings["fix_batches"])
        self.assertEqual(carried["created"], [])
        self.assertEqual((root / ".project/plan/PLAN.md").read_bytes(), plan)

    def test_fix_tasks_repairs_a_finding_that_repeats_after_its_fix_landed(self) -> None:
        root = self.root
        self.fixture(root)
        self.assertEqual(self.round(root, "--wait", "60")["status"], "done")
        self.assertEqual(self.review(root, "--wait", "60", verdict="blocked")["status"], "blocked")
        first = self.driver(root, "fix-tasks", "--wave", "1", "--cycle", "1")
        self.assertEqual([item["task"] for item in first["created"]], ["T003"], first)
        self.assertEqual(self.round(root, "--wait", "60", wave=2)["status"], "done")
        self.assertEqual(self.review(root, "--wait", "60", verdict="blocked", cycle=2)["status"], "blocked")
        repeat = self.driver(root, "fix-tasks", "--wave", "1", "--cycle", "2")
        self.assertEqual(repeat["status"], "created", repeat)
        self.assertEqual(repeat["carried"], [])
        self.assertEqual([(item["task"], item["wave"]) for item in repeat["created"]], [("T004", 3)])
        # The repeat builds on the landed repair T003, so repair-evidence can link the two.
        self.assertEqual(repeat["created"][0]["deps"], ["T001", "T003"])
        self.assertEqual(dispatch_driver.isolation.task_frontmatter(
            (root / repeat["created"][0]["path"]).read_text(encoding="utf-8"))[0]["deps"], ["T001", "T003"])
        self.assertEqual(dispatch_driver.build_state.ready(str(root))["repair_for_wave"], 1)


class DispatchDriverRecoveryTests(DispatchDriverCase):
    def state_cli(self, root: Path, *args: str) -> dict:
        completed = subprocess.run(
            [sys.executable, "-B", str(PROJECT_ROOT / "scripts/pipeline_state.py"), *args, "--repo", str(root)],
            capture_output=True, encoding="utf-8", errors="replace")
        self.assertEqual(completed.returncode, 0, completed.stderr)
        return json.loads(completed.stdout)

    def move(self, root: Path, phase: str, status: str, event: str) -> dict:
        current = self.state_cli(root, "validate")["state"]
        return self.state_cli(
            root, "transition", "--expect-phase", current["phase"], "--expect-status", current["status"],
            "--expect-branch", current["branch"], "--expect-archive", "null",
            "--set-phase", phase, "--set-status", status, "--event", event)

    def test_fix_tasks_after_recovery_ignores_repairs_of_the_replaced_review(self) -> None:
        root = self.root
        self.fixture(root)
        self.assertEqual(self.round(root, "--wait", "60")["status"], "done")
        self.assertEqual(self.review(root, "--wait", "60", verdict="blocked")["status"], "blocked")
        self.assertEqual(self.driver(root, "fix-tasks", "--wave", "1", "--cycle", "1")["created"][0]["task"], "T003")
        self.assertEqual(self.round(root, "--wait", "60", wave=2)["status"], "done")
        # A plan repair changes wave 1, so its review is set aside and wave 1 is reviewed again from cycle 1.
        self.move(root, "build", "blocked", "wave 1 plan defect")
        run_git(root, "commit", "-qam", "build: checkpoint blocked build")
        self.move(root, "plan", "active", "build plan repair requested")
        self.state_cli(root, "prepare-build-recovery")
        plan = root / ".project/plan/PLAN.md"
        plan.write_bytes(plan.read_text(encoding="utf-8").replace("Goal: ", "Goal: after repair, ", 1).encode("utf-8"))
        self.state_cli(root, "approve", "--kind", "plan", "--expected-head", self.head(root))
        self.move(root, "build", "active", "build started")
        run_git(root, "commit", "-qam", "build: resume after plan repair")
        review = root / ".project/review/wave-1.cycle1.md"
        self.assertFalse(review.exists())
        reviewed = self.review(root, "--wait", "60", verdict="blocked")
        self.assertIn("Wave verdict: blocked", review.read_text(encoding="utf-8") if review.exists() else str(reviewed))
        receipt = self.driver(root, "fix-tasks", "--wave", "1", "--cycle", "1")
        self.assertEqual(receipt["status"], "created", receipt)
        self.assertEqual(receipt["existing"], [])
        self.assertEqual([(item["task"], item["wave"]) for item in receipt["created"]], [("T004", 3)])
        text = plan.read_text(encoding="utf-8")
        self.assertIn("## Wave 2 — fix wave 1 cycle 1 review findings", text)
        self.assertIn("## Wave 3 — fix wave 1 cycle 1 review findings", text)
        self.assertNotIn("T004", text[text.index("## Wave 2"):text.index("## Wave 3")])
        repeated = self.driver(root, "fix-tasks", "--wave", "1", "--cycle", "1")
        self.assertEqual(repeated["status"], "exists", repeated)
        self.assertEqual([item["task"] for item in repeated["existing"]], ["T004"])

    def test_fix_tasks_after_recovery_keeps_a_new_repair_that_reuses_a_deleted_name(self) -> None:
        root = self.root
        self.fixture(root)
        self.assertEqual(self.round(root, "--wait", "60")["status"], "done")
        self.assertEqual(self.review(root, "--wait", "60", verdict="blocked")["status"], "blocked")
        old = self.driver(root, "fix-tasks", "--wave", "1", "--cycle", "1")["created"][0]
        self.assertEqual((old["task"], old["wave"]), ("T003", 2))
        self.assertEqual(run_git(root, "status", "--porcelain").stdout, "")
        self.move(root, "build", "blocked", "wave 1 plan defect")
        run_git(root, "commit", "-qam", "build: checkpoint blocked build")
        self.move(root, "plan", "active", "build plan repair requested")
        self.state_cli(root, "prepare-build-recovery")
        # The plan repair changes wave 1 and deletes the obsolete pending repair with its wave.
        plan = root / ".project/plan/PLAN.md"
        text = plan.read_text(encoding="utf-8").replace("Goal: ", "Goal: after repair, ", 1)
        heading = "## Wave 2 — fix wave 1 cycle 1 review findings"
        start = text.index(heading)
        plan.write_bytes((text[:start] + text[text.index("## ", start + len(heading)):]).encode("utf-8"))
        (root / old["path"]).unlink()
        run_git(root, "add", "-A")
        self.state_cli(root, "approve", "--kind", "plan", "--expected-head", self.head(root))
        self.move(root, "build", "active", "build started")
        run_git(root, "commit", "-qam", "build: resume after plan repair")
        self.assertEqual(run_git(root, "ls-files", old["path"]).stdout, "")
        self.assertEqual(self.review(root, "--wait", "60", verdict="blocked")["status"], "blocked")
        receipt = self.driver(root, "fix-tasks", "--wave", "1", "--cycle", "1")
        self.assertEqual([(item["task"], item["path"], item["wave"]) for item in receipt["created"]],
                         [("T003", old["path"], 2)], receipt)
        repeated = self.driver(root, "fix-tasks", "--wave", "1", "--cycle", "1")
        self.assertEqual(repeated["status"], "exists", repeated)
        self.assertEqual(repeated["created"], [])
        self.assertEqual([item["task"] for item in repeated["existing"]], ["T003"])
        self.assertEqual(sorted(path.name for path in (root / ".project/tasks").glob("*-fix-wave-*.md")),
                         [Path(old["path"]).name])
        self.assertEqual(plan.read_text(encoding="utf-8").count(heading), 1)

    def test_panel_named_family_runs_merges_and_checkpoints_with_the_review(self) -> None:
        root = self.root
        self.fixture(root)
        self.set_panel(root, "gpt")
        self.assertEqual(self.round(root, "--wait", "60")["status"], "done")
        review = self.review(root, "--wait", "60")
        self.assertEqual(review["status"], "pass", review)
        self.assertTrue(review["panel_required"])
        self.assertIsNone(review.get("checkpoint"))
        receipt = self.panel(root, "--wait", "60", default_resources=True)
        self.assertEqual(receipt["status"], "pass", receipt)
        self.assertEqual(receipt["families"]["gpt"]["slug"], "gpt-6-astra")
        self.assertFalse((root / ".project/review/wave-1.cycle1.panel.gpt.md").exists())
        self.assertTrue((root / receipt["panel"]).is_file())
        self.assertEqual(self.subjects(root)[0], "build: record wave 1 cycle 1 review")
        self.assertEqual(run_git(root, "status", "--porcelain").stdout, "")
        self.assertEqual(self.branches(root), ["gsd-path/M001"])

    def test_panel_detected_without_cross_model_families_writes_the_skipped_receipt(self) -> None:
        root = self.root
        self.fixture(root)
        self.set_panel(root, "detected")
        self.assertEqual(self.round(root, "--wait", "60")["status"], "done")
        self.assertEqual(self.review(root, "--wait", "60")["status"], "pass")
        receipt = self.panel(root, "--wait", "60", advertised="claude-opus")
        self.assertEqual(receipt["status"], "skipped", receipt)
        skipped = root / ".project/review/wave-1.cycle1.panel.skipped.json"
        self.assertEqual(json.loads(skipped.read_text(encoding="utf-8"))["status"], "skipped")
        self.assertEqual(self.subjects(root)[0], "build: record wave 1 cycle 1 review")

    def test_panel_blocks_when_inputs_changed_after_the_review_base(self) -> None:
        root = self.root
        self.fixture(root)
        self.set_panel(root, "gpt")
        self.assertEqual(self.round(root, "--wait", "60")["status"], "done")
        self.assertEqual(self.review(root, "--wait", "60")["status"], "pass")
        head = self.head(root)
        with (root / ".project/intent/INTENT.md").open("a") as handle:
            handle.write("\n7. An unreviewed criterion.\n")
        receipt = self.panel(root, "--wait", "60")
        self.assertEqual(receipt["status"], "blocked", receipt)
        self.assertIn("inputs changed after the review base", receipt["blocked"][0]["reason"])
        self.assertEqual(self.head(root), head)
        self.assertIsNone(receipt.get("checkpoint"))
        self.assertFalse((root / ".project/review/wave-1.cycle1.panel.md").exists())

    def test_panel_skipped_retry_blocks_after_a_post_review_intent_commit(self) -> None:
        root = self.root
        self.fixture(root)
        self.set_panel(root, "detected")
        self.assertEqual(self.round(root, "--wait", "60")["status"], "done")
        self.assertEqual(self.review(root, "--wait", "60")["status"], "pass")
        skipped = root / ".project/review/wave-1.cycle1.panel.skipped.json"
        saved = json.dumps({"status": "skipped", "mode": "detected", "selected": []})
        skipped.write_bytes(saved.encode("utf-8"))
        with (root / ".project/intent/INTENT.md").open("a") as handle:
            handle.write("\n7. An unreviewed criterion.\n")
        run_git(root, "add", ".project/intent/INTENT.md")
        run_git(root, "commit", "-m", "intent: add criterion after review")
        head = self.head(root)
        receipt = self.panel(root, "--wait", "60", advertised="claude-opus")
        self.assertEqual(receipt["status"], "blocked", receipt)
        self.assertEqual(receipt["blocked"][0]["reason"],
                         "inputs changed after the review base; run a new cycle")
        self.assertIsNone(receipt.get("checkpoint"))
        self.assertEqual(self.head(root), head)
        self.assertEqual(skipped.read_text(encoding="utf-8"), saved)

    def test_panel_rejects_a_null_skipped_receipt(self) -> None:
        root = self.root
        self.fixture(root)
        self.set_panel(root, "detected")
        self.assertEqual(self.round(root, "--wait", "60")["status"], "done")
        self.assertEqual(self.review(root, "--wait", "60")["status"], "pass")
        head = self.head(root)
        skipped = root / ".project/review/wave-1.cycle1.panel.skipped.json"
        skipped.write_bytes("null".encode("utf-8"))
        receipt = self.panel(root, "--wait", "60", advertised="claude-opus")
        self.assertEqual(receipt["status"], "blocked", receipt)
        self.assertEqual(receipt["blocked"][0]["reason"],
                         "panel skipped receipt exists but is not a skipped receipt")
        self.assertIsNone(receipt.get("checkpoint"))
        self.assertEqual(self.head(root), head)
        self.assertEqual(skipped.read_text(encoding="utf-8"), "null")

    def test_panel_reuses_a_valid_skipped_receipt_after_an_interrupted_checkpoint(self) -> None:
        root = self.root
        self.fixture(root)
        self.set_panel(root, "detected")
        self.assertEqual(self.round(root, "--wait", "60")["status"], "done")
        self.assertEqual(self.review(root, "--wait", "60")["status"], "pass")
        skipped = root / ".project/review/wave-1.cycle1.panel.skipped.json"
        skipped.write_bytes(json.dumps({"status": "skipped", "mode": "detected", "selected": []}).encode("utf-8"))
        receipt = self.panel(root, "--wait", "60", advertised="claude-opus")
        self.assertEqual(receipt["status"], "skipped", receipt)
        self.assertEqual(self.subjects(root)[0], "build: record wave 1 cycle 1 review")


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
                ran = subprocess.run(
                    [sys.executable, "-B", str(driver), "round", "--repo", str(root), "--wave", "1", "--wait", "90",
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


class DispatchPinnedRuntimeTests(unittest.TestCase):
    def test_activate_pinned_runtime_reloads_scripts_isolation(self) -> None:
        self.run_in_process("DispatchPinnedRuntimeInProcessTests")

    def test_plan_approval_uses_the_pinned_panel_rule(self) -> None:
        self.run_in_process("PinnedPlanApprovalTests")  # imports more modules than the class above allows

    def run_in_process(self, name: str) -> None:
        completed = subprocess.run(
            [sys.executable, "-B", "-m", "unittest", "-q",
             f"tests._dispatch_pinned_runtime_inprocess.{name}"],
            cwd=PROJECT_ROOT,
            capture_output=True,
            text=True,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr + completed.stdout)


if __name__ == "__main__":
    unittest.main()
