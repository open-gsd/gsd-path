"""In-process pinned-runtime reload test (run via subprocess from test_dispatch_driver).

The leading underscore keeps unittest discovery from running this module in
the shared test process. The test reloads runtime helper modules from a
temporary copy and must run in an isolated subprocess.
"""

import importlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scripts import dispatch_driver, runtime_store

PROJECT_ROOT = Path(__file__).resolve().parents[1]
PINNED_MARKER = "gsd-path-pinned-runtime-marker-209"


class PinnedRuntimeCase(unittest.TestCase):
    def activate(self, repo: Path, name: str, files: tuple, changes: dict = {}) -> Path:
        runtime = repo / name
        runtime.mkdir()
        for helper in files:
            shutil.copyfile(PROJECT_ROOT / "scripts" / helper, runtime / helper)
        for helper, (old, new) in changes.items():
            source = (runtime / helper).read_text(encoding="utf-8")
            self.assertEqual(source.count(old), 1)
            (runtime / helper).write_bytes(source.replace(old, new).encode("utf-8"))
        completed = subprocess.CompletedProcess([], 0, stdout=str(runtime))
        with mock.patch.object(dispatch_driver.subprocess, "run", return_value=completed):
            dispatch_driver._activate_pinned_runtime(repo)
        return runtime


class DispatchPinnedRuntimeInProcessTests(PinnedRuntimeCase):
    def test_activate_pinned_runtime_reloads_scripts_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            repo = Path(temp)
            (repo / ".gsd-path").mkdir(parents=True)
            (repo / ".gsd-path/runtime.json").write_text('{"digest":"test"}', encoding="utf-8")
            runtime = Path(temp) / "runtime"
            shutil.copytree(
                PROJECT_ROOT / "scripts",
                runtime,
                ignore=shutil.ignore_patterns("__pycache__", "dev"),
            )
            marker = f"\nPINNED_RUNTIME_MARKER = '{PINNED_MARKER}'\n"
            (runtime / "isolation.py").write_bytes(
                (runtime / "isolation.py").read_bytes() + marker.encode("utf-8"))
            completed = subprocess.CompletedProcess([], 0, stdout=str(runtime))
            with mock.patch.object(dispatch_driver.subprocess, "run", return_value=completed):
                dispatch_driver._activate_pinned_runtime(repo)
            self.assertEqual(
                getattr(dispatch_driver.isolation, "PINNED_RUNTIME_MARKER", None),
                PINNED_MARKER,
            )
            self.assertIn(dispatch_driver.isolation.IsolationError, dispatch_driver.STOP_ERRORS)
            # Subprocess helpers (the fix-tasks lint) run from the runtime too.
            self.assertEqual(
                dispatch_driver.helper_script("check_task_briefs.py"),
                runtime / "check_task_briefs.py",
            )

    def bundle_copies(self, runtime: Path) -> list:
        """Loaded helper modules that the runtime has but that did not come from it."""
        return sorted(
            name for name, module in sys.modules.items()
            if name.startswith("scripts.") and (runtime / f"{name[8:]}.py").is_file()
            and Path(module.__file__).parent != runtime)

    def test_driver_runs_every_sibling_that_the_selected_runtime_has(self) -> None:
        files = runtime_store.RUNTIME_FILES
        added = ("review_findings.py", "task_context.py")
        with tempfile.TemporaryDirectory() as temp:
            repo = Path(temp).resolve()
            (repo / ".gsd-path").mkdir()
            (repo / ".gsd-path/runtime.json").write_text('{"digest":"test"}', encoding="utf-8")

            older = self.activate(repo, "older", tuple(name for name in files if name not in added))
            self.assertEqual(self.bundle_copies(older), [])
            for module in (dispatch_driver.review_findings, dispatch_driver.task_context):
                self.assertEqual(Path(module.__file__).parent, PROJECT_ROOT / "scripts")
            self.assertIn(dispatch_driver.review_findings.ReviewFindingsError, dispatch_driver.STOP_ERRORS)

            current = self.activate(repo, "current", files)
            self.assertEqual(self.bundle_copies(current), [])
            for module in (dispatch_driver.review_findings, dispatch_driver.task_context):
                self.assertEqual(Path(module.__file__).parent, current)
            with self.assertRaises(dispatch_driver.STOP_ERRORS):
                raise dispatch_driver.discussion_validate.ArchiveError("review cycles are not valid")

    def test_a_runtime_with_a_name_only_its_own_archive_has_reloads(self) -> None:
        # The v1.7.1 discussion_validate imports a name that the installed archive_milestone dropped.
        with tempfile.TemporaryDirectory() as temp:
            repo = Path(temp).resolve()
            (repo / ".gsd-path").mkdir()
            (repo / ".gsd-path/runtime.json").write_text('{"digest":"test"}', encoding="utf-8")
            older = repo / "older"
            older.mkdir()
            for helper in runtime_store.RUNTIME_FILES:
                shutil.copyfile(PROJECT_ROOT / "scripts" / helper, older / helper)
            for helper, anchor, changed in (
                    ("archive_milestone.py", "WAVE_FILE_PATTERN = re.compile(",
                     "OLDER_ONLY = {}\nWAVE_FILE_PATTERN = re.compile("),
                    ("discussion_validate.py", "    from .archive_milestone import (\n",
                     "    from .archive_milestone import (\n        OLDER_ONLY,\n")):
                source = (older / helper).read_text(encoding="utf-8")
                self.assertEqual(source.count(anchor), 1)
                (older / helper).write_bytes(source.replace(anchor, changed).encode("utf-8"))
            completed = subprocess.CompletedProcess([], 0, stdout=str(older))
            with mock.patch.object(dispatch_driver.subprocess, "run", return_value=completed):
                dispatch_driver._activate_pinned_runtime(repo)

            archive, discussion = dispatch_driver.archive_milestone, dispatch_driver.discussion_validate
            self.assertEqual([Path(module.__file__).parent for module in (archive, discussion)], [older] * 2)
            self.assertIs(discussion.OLDER_ONLY, archive.OLDER_ONLY)
            self.assertIs(discussion.ArchiveError, archive.ArchiveError)
            self.assertIn(archive.ArchiveError, dispatch_driver.STOP_ERRORS)


class PinnedPlanApprovalTests(PinnedRuntimeCase):
    def test_plan_approval_uses_the_panel_rule_of_the_pinned_runtime(self) -> None:
        from scripts import state_checkpoint
        from tests.test_pipeline_state import PipelineStateTests

        with tempfile.TemporaryDirectory() as temp:
            repo, head = PipelineStateTests()._approval_repo(temp, "plan")
            state = repo / ".project/STATE.md"
            before = state.read_bytes()
            rule = ") -> dict:\n    config = plan_review_panel_config(plan_text)\n"
            holder = Path(temp).resolve() / "holder"
            (holder / ".gsd-path").mkdir(parents=True)
            (holder / ".gsd-path/runtime.json").write_text('{"digest":"test"}', encoding="utf-8")
            runtime = self.activate(holder, "pinned", runtime_store.RUNTIME_FILES, {
                "archive_milestone.py": (rule, rule.replace(
                    "    config", '    raise ArchiveError("pinned version refuses this panel")\n    config'))})

            self.assertEqual(Path(state_checkpoint.__file__).parent, runtime)
            for approve in (lambda: state_checkpoint.checkpoint_approval(repo, "plan", head),
                            lambda: state_checkpoint.defer_approval(repo, "plan", patch=True)):
                with self.assertRaisesRegex(
                        dispatch_driver.pipeline_state.PipelineStateError, "pinned version refuses this panel"):
                    approve()
            self.assertEqual(state.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
