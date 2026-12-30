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
        from scripts import integration, pipeline_git
        from tests.test_archive_milestone import ArchiveMilestoneTests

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
        unverified = subprocess.run(
            [sys.executable, "-B", str(ROOT / "scripts/pipeline_state.py"),
             "program-extension", "--repo", str(repo)],
            check=True,
            capture_output=True,
            encoding="utf-8",
        )
        unverified_payload = json.loads(unverified.stdout)
        self.assertTrue(unverified_payload["roadmap_terminal"])
        self.assertFalse(unverified_payload["integrated"])
        self.assertFalse(unverified_payload["extendable"])
        self.assertTrue(unverified_payload.get("reason"))
        snap = factory_status.snapshot(repo)["factory_snapshot"]["program_extension"]
        self.assertFalse(snap["extendable"])
        self.assertFalse(snap["integrated"])

        case = ArchiveMilestoneTests()
        published = Path(self.tmp.name) / "published"
        published.mkdir()
        case.make_publishable_bound_repo(published, Path(self.tmp.name) / "origin.git")
        (published / ".project/CHARTER.md").write_text("# Charter — demo\n\n## Corrections\n", encoding="utf-8")
        (published / ".project/ROADMAP.md").write_text(
            "# Roadmap — demo\n\n## Milestones\n\n"
            "### M001 — demo\n\n"
            "Goal: demo\n"
            "Depends on: []\n"
            "Surfaces: none\n"
            "Status: active\n"
            "Archive: null\n"
            "Integrated: null\n\n"
            "Scope: in\n- Demo\n\n"
            "Scope: out\n- None\n\n"
            "Success criteria\n1. Demo works\n\n"
            "Risks\n- None known\n\n"
            "Open questions\n- None\n",
            encoding="utf-8",
        )
        run_git(published, "add", ".project/CHARTER.md", ".project/ROADMAP.md")
        run_git(published, "commit", "-q", "-m", "program: add charter and roadmap")
        case.restamp_final_review(published)
        archive = case.prepare_archive(published)
        self.assertEqual(case.render_manifest(published).returncode, 0)
        self.assertEqual(case.preflight(published).returncode, 0)
        reviewed_head = run_git(published, "rev-parse", "HEAD").stdout.strip()
        pipeline_state.record_shipment(
            published,
            ".project/archive/001-demo",
            "archive preflight passed; shipment recorded; program complete",
        )
        run_git(published, "add", ".project")
        run_git(
            published,
            "commit",
            "-q",
            "-m",
            pipeline_git.ship_subject(archive.name),
            "-m",
            pipeline_git.ship_commit_body(archive.relative_to(published).as_posix(), reviewed_head),
        )
        ship_sha = run_git(published, "rev-parse", "HEAD").stdout.strip()
        integrated = case.integrate(published)
        self.assertEqual(integrated.returncode, 0, integrated.stderr)
        verified = subprocess.run(
            [sys.executable, "-B", str(ROOT / "scripts/pipeline_state.py"),
             "program-extension", "--repo", str(published)],
            check=True,
            capture_output=True,
            encoding="utf-8",
        )
        payload = json.loads(verified.stdout)
        self.assertTrue(payload["roadmap_terminal"])
        self.assertTrue(payload["integrated"])
        self.assertTrue(payload["extendable"])
        self.assertEqual(payload["next_id"], "M002")
        self.assertEqual(payload["next_branch"], "gsd-path/M002")
        self.assertEqual(payload["ship"], ship_sha)
        self.assertEqual(payload["mode"], "direct")
        proof = factory_status.snapshot(published)["completion"]["proof"]
        with mock.patch.object(integration, "validate_integrated", return_value=proof):
            (published / ".project/ROADMAP.md").write_text(roadmap_text(), encoding="utf-8")
            intermediate = factory_status.snapshot(published)["factory_snapshot"]["program_extension"]
            self.assertTrue(intermediate["integrated"])
            self.assertFalse(intermediate["extendable"])
            self.assertIn("non-terminal", intermediate["reason"])
        run_git(published, "restore", ".project/ROADMAP.md")
        config = self.home / ".gsd-path/config.json"
        config.parent.mkdir(exist_ok=True)
        for mode in ("off", "verified-pr"):
            with self.subTest(mode=mode):
                config.write_text(json.dumps({"factory": mode}), encoding="utf-8")
                with mock.patch.object(integration, "validate_integrated", wraps=integration.validate_integrated) as verify:
                    snapshot = factory_status.snapshot(published)
                self.assertEqual(snapshot["factory_snapshot"]["factory"]["mode"], mode)
                extension = snapshot["factory_snapshot"]["program_extension"]
                self.assertTrue(extension["extendable"])
                self.assertEqual(extension["landing"], snapshot["completion"]["proof"]["landing"])
                self.assertEqual(verify.call_count, 1)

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