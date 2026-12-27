import argparse
import io
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import textwrap
import unittest
from contextlib import ExitStack, contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Iterator
from unittest import mock

from scripts import _common, dispatch_driver, pipeline_state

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
    lines += re.findall(r"`(Approved intent: \\S+)`", brief)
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
    plan = Path(re.search(r"^PLAN.md: (.+)$", brief, re.M).group(1)).read_text(encoding="utf-8")
    owners = dict(re.findall(r"^\\| (SC\\d) \\| (T\\d+) \\|", plan, re.M))
    for criterion, sc in criteria.values():
        task = owners.get(sc)
        if task not in tasks:
            continue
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
    """The setup and helpers of the driver tests in every tests/test_dispatch_driver*.py."""

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "repo"
        self.root.mkdir()

    def head(self, root: Path) -> str:
        return run_git(root, "rev-parse", "HEAD").stdout.strip()

    def assert_only_started(self, root: Path, head: str) -> None:
        """The review committed its start record on top of `head`, and nothing else."""
        self.assertEqual(run_git(root, "rev-parse", "HEAD^").stdout.strip(), head)
        self.assertEqual(run_git(root, "show", "--format=%s", "--name-only").stdout.split("\n\n"),
                         ["build: start wave 1 cycle 1 review", ".project/review/wave-1.cycle1.started.json\n"])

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
        self.assertIn("build blocked: wave 1: blocked recovery",
                      (root / ".project/STATE.md").read_text(encoding="utf-8"))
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
        self.assertIn("wave 1 has no review cycle; run `dispatch_driver.py review", early["blocked"][0]["reason"])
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
