import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scripts import factory_status, pipeline_state, roadmap
from tests.test_pipeline_state import roadmap_text, run_git, state_text

ROOT = Path(__file__).resolve().parents[1]


class FactoryStatusTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / "home"
        self.home.mkdir()
        self.env = mock.patch.dict(
            os.environ, {"HOME": str(self.home), "USERPROFILE": str(self.home)}
        )
        self.env.start()
        self.addCleanup(self.env.stop)

    def _repo(self, phase="build", integration="pull-request"):
        repo = Path(self.tmp.name) / "repo"
        repo.mkdir()
        run_git(repo, "init", "-b", "gsd-path/M001")
        run_git(repo, "config", "user.name", "Test")
        run_git(repo, "config", "user.email", "test@example.com")
        project = repo / ".project"
        project.mkdir()
        text = state_text(
            phase=phase,
            status="active",
            milestone="demo",
            branch="gsd-path/M001",
            integration=integration,
            integration_default=integration,
        )
        (project / "STATE.md").write_bytes(text.encode("utf-8"))
        run_git(repo, "add", ".project")
        run_git(repo, "commit", "-m", "fixture")
        return repo

    def test_program_terminal_detects_complete_roadmap(self):
        terminal = roadmap_text().replace("Status: pending", "Status: shipped")
        self.assertTrue(roadmap.program_terminal(terminal))

    def test_program_extension_command(self):
        repo = self._repo(phase="shipped", integration="pull-request")
        path = repo / ".project/STATE.md"
        path.write_bytes(
            state_text(
                phase="shipped",
                status="done",
                milestone="second",
                branch="gsd-path/M002",
                archive=".project/archive/002-second/",
                integration="pull-request",
                integration_default="pull-request",
                integration_source="default",
            ).encode("utf-8")
        )
        terminal = roadmap_text().replace("Status: pending", "Status: shipped")
        (repo / ".project/ROADMAP.md").write_bytes(terminal.encode("utf-8"))
        result = subprocess.run(
            [sys.executable, "-B", str(ROOT / "scripts/pipeline_state.py"),
             "program-extension", "--repo", str(repo)],
            check=True,
            capture_output=True,
            encoding="utf-8",
        )
        payload = json.loads(result.stdout)
        self.assertTrue(payload["roadmap_terminal"])
        self.assertTrue(payload["extendable"])

    def test_factory_snapshot_disabled_by_default(self):
        repo = self._repo()
        result = subprocess.run(
            [sys.executable, "-B", str(ROOT / "scripts/pipeline_state.py"),
             "factory-snapshot", "--repo", str(repo)],
            check=True,
            capture_output=True,
            encoding="utf-8",
        )
        payload = json.loads(result.stdout)
        snap = payload["factory_snapshot"]
        self.assertFalse(snap["factory"]["enabled"])

    def test_apply_preset_and_status_embeds_factory_snapshot(self):
        repo = self._repo()
        preset = subprocess.run(
            [sys.executable, "-B", str(ROOT / "scripts/path_config.py"),
             "apply-preset", "factory-pull-request", "--scope", "user"],
            check=True,
            capture_output=True,
            encoding="utf-8",
        )
        self.assertIn("verified-pr", preset.stdout)
        result = subprocess.run(
            [sys.executable, "-B", str(ROOT / "scripts/pipeline_state.py"),
             "status", "--repo", str(repo)],
            check=True,
            capture_output=True,
            encoding="utf-8",
        )
        payload = json.loads(result.stdout)
        self.assertIn("factory_snapshot", payload)
        self.assertTrue(payload["factory_snapshot"]["factory"]["enabled"])
        self.assertEqual(payload["factory_snapshot"]["factory"]["stop"], "verified-pr")

    def test_factory_handoff_notes_control_plane_at_terminal(self):
        repo = self._repo(phase="ship", integration="pull-request")
        self.home.mkdir(parents=True, exist_ok=True)
        (self.home / ".gsd-path").mkdir()
        (self.home / ".gsd-path/config.json").write_bytes(
            json.dumps({"factory": "verified-pr", "integration": "pull-request"}).encode()
        )
        state = pipeline_state.load_state(repo)[0].json()
        snap = {
            "factory": {"enabled": True, "stop": "verified-pr"},
            "milestone_terminal": True,
            "pull_request": {
                "url": "https://github.com/o/r/pull/1",
                "merge_ready": True,
            },
        }
        handoff = pipeline_state.phase_handoff(
            state,
            {"action": "run-phase", "phase": "ship"},
            repo / ".project/STATE.md",
            {"status": "not-shipped"},
            snap,
        )
        self.assertIn("factory_next", handoff)
        self.assertIn("merge-ready", handoff["factory_next"])