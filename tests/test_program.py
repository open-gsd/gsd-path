"""Exercise parallel milestones against real, private Git origins."""
from argparse import Namespace
from concurrent.futures import ThreadPoolExecutor
import json
import os
import shlex
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from scripts import build_state, check_handoffs, integration, pipeline_state, program, roadmap
from tests.test_build_state import run_git as git, task_text
from tests.test_pipeline_state import PIPELINE_STATE_SCRIPT, state_text


def entry(number, slug, dependencies="[]", status="pending"):
    return (f"### M{number:03d} — {slug}\nGoal: {slug}\nDepends on: {dependencies}\n"
            f"Status: {status}\nArchive: null\nIntegrated: null\n\n")


class ProgramTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.repo = self.root / "primary"
        self.other = self.root / "second"
        self.repo.mkdir()
        git(self.root, "init", "--bare", "-b", "trunk", "remote")
        git(self.repo, "init", "-b", "trunk")
        git(self.repo, "config", "user.name", "Fixture")
        git(self.repo, "config", "user.email", "fixture@example.org")
        git(self.repo, "remote", "add", "origin", str(self.root / "remote"))
        git(self.repo, "commit", "--allow-empty", "-m", "base")
        git(self.repo, "push", "origin", "trunk")
        git(self.repo, "switch", "-c", "gsd-path/M001")
        project = self.repo / ".project"
        project.mkdir()
        self.plan(self.repo, "first", "src/one")
        self.map = entry(1, "first", status="active") + entry(2, "second") + entry(3, "third", "[M001]")
        for name, body in [("ROADMAP", self.map), ("CHARTER", "Approved program"), ("SYNTHESIS", "## Decisions\n- Yes")]:
            (project / f"{name}.md").write_text(body, encoding="utf-8")
        (self.repo / "first-only").write_text("in progress")
        self.commit(self.repo)

    def commit(self, repo):
        git(repo, "add", ".")
        git(repo, "commit", "-m", "fixture")

    def plan(self, repo, slug, path):
        project = repo / ".project"
        branch = git(repo, "branch", "--show-current")
        (project / "STATE.md").write_text(state_text(
            milestone=slug, phase="build", status="active", branch=branch, default_branch="trunk"), encoding="utf-8")
        for name in ("tasks", "plan"):
            (project / name).mkdir(exist_ok=True)
        (project / "plan/PLAN.md").write_text("## Wave 1\n")
        (project / "tasks/T001-change.md").write_text(task_text("T001", "Change", 1, (), (path,)), encoding="utf-8")

    def command(self, repo, action, *args, error=None):
        result = subprocess.run([sys.executable, "-B", str(PIPELINE_STATE_SCRIPT),
                                 "program", action, "--repo", str(repo), *args],
                                capture_output=True, encoding="utf-8")
        if error:
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(error, result.stderr)
            return
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def start(self):
        return self.command(self.repo, "open", "--milestone", "second", "--checkout", str(self.other))

    def test_two_builds_with_same_task_id_and_one_ship_turn(self):
        initial = git(self.repo, "rev-parse", "HEAD")
        self.start()
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), initial)
        self.assertFalse((self.other / "first-only").exists())
        self.assertFalse((self.other / ".project/tasks").exists())
        state = pipeline_state.load_state(self.other)[0]
        self.assertEqual((state.branch, state.phase, state.default_branch), ("gsd-path/M002", "inspect", "trunk"))
        self.assertEqual(pipeline_state.route_state(self.other)["route"]["phase"], "inspect")
        self.plan(self.other, "second", "src/two")
        self.commit(self.other)
        for repo in (self.repo, self.other):
            self.assertEqual([task["id"] for task in build_state.ready(str(repo))["ready"]], ["T001"])
        from scripts import isolation
        with mock.patch.dict(os.environ, {"GSD_PATH_WORKTREE_ROOT": str(self.root / "worktrees")}):
            isolates = [isolation.isolate_task(r, git(r, "rev-parse", "HEAD"), "T001", 2)
                        for r in (self.repo, self.other)]
            self.assertNotEqual(isolates[0]["worktree"], isolates[1]["worktree"])
            self.assertEqual([i["task_branch"] for i in isolates], ["gsd-path-task/T001"] * 2)

            def land(repo, isolate, path):
                source = Path(isolate["worktree"])
                (source / "src").mkdir()
                (source / path).write_text(path)
                relative = ".project/tasks/T001-change.md"
                task = source / relative
                task.write_text(task.read_text(encoding="utf-8").replace("agent: null", "agent: coder"),
                                encoding="utf-8")
                return isolation.land(repo, source, isolate["base"], "T001", "Change", relative, [path])

            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(land, (self.repo, self.other), isolates, ("src/one", "src/two")))
            self.assertEqual([r["bound_branch"] for r in results], ["gsd-path/M001", "gsd-path/M002"])
            self.assertFalse((self.repo / "src/two").exists())
            self.assertFalse((self.other / "src/one").exists())
            self.assertEqual((self.repo / "src/one").read_text(), "src/one")
            self.assertEqual((self.other / "src/two").read_text(), "src/two")
        board = self.command(self.other, "list")
        self.assertEqual([row["phase"] for row in board["tracks"]], ["build", "build"])
        self.assertEqual(board["ship_turn"], "first")
        self.command(self.other, "sync", error="waiting for first")
        self.command(self.repo, "finish", error="verified integration")
        self.command(self.repo, "open", "--milestone", "second", "--checkout", str(self.root / "extra"),
                     error="already open")

    def test_dependency_and_ownership_conflicts(self):
        self.command(self.repo, "open", "--milestone", "third", "--checkout", str(self.other),
                     error="M001")
        self.assertFalse(self.other.exists())
        self.start()
        self.plan(self.other, "second", "src")
        self.commit(self.other)
        with self.assertRaisesRegex(build_state.BuildStateError, "src/one"):
            build_state.ready(str(self.other))

    def test_ship_waits_for_proof_and_imports_landing_before_review(self):
        self.start()
        self.plan(self.other, "second", "src/two")
        (self.other / "second-only").write_text("local")
        self.commit(self.other)
        with self.assertRaisesRegex(pipeline_state.PipelineStateError, "waiting for first"):
            pipeline_state.record_shipment(self.other, ".project/archive/002-second", "premature")
        project = self.repo / ".project"
        archive = ".project/archive/001-first"
        (self.repo / archive).mkdir(parents=True)
        (self.repo / archive / "evidence").write_text("preserved")
        (project / "STATE.md").write_text(state_text(
            milestone="first", phase="shipped", status="done", archive=archive,
            branch="gsd-path/M001", default_branch="trunk"), encoding="utf-8")
        (project / "ROADMAP.md").write_text(
            self.map.replace("active", "shipped", 1).replace("Archive: null", "Archive: " + archive, 1),
            encoding="utf-8")
        self.commit(self.repo)
        self.command(self.repo, "finish", error="verified integration")
        git(self.repo, "push", "origin", "HEAD:trunk")
        landing = git(self.repo, "rev-parse", "HEAD")
        with mock.patch.object(integration, "validate_integrated", return_value={"landing": landing}):
            program.run(Namespace(repo=self.repo, operation="finish"))
        self.command(self.other, "sync")
        git(self.other, "merge-base", "--is-ancestor", landing, "HEAD")
        self.assertEqual((self.other / archive / "evidence").read_text(), "preserved")
        self.assertEqual((self.other / "second-only").read_text(), "local")
        self.assertEqual((self.other / "first-only").read_text(), "in progress")
        self.assertEqual(pipeline_state.load_state(self.other)[0].milestone, "second")
        roadmap = (self.other / ".project/ROADMAP.md").read_text(encoding="utf-8")
        self.assertIn("Integrated: " + landing, roadmap)
        self.assertEqual(roadmap.count("Status: active"), 1)
        self.assertIn("Status: active", roadmap.split("### M002")[1].split("### M003")[0])
        self.assertEqual(git(self.other, "status", "--porcelain"), "")
        self.assertEqual(self.command(self.other, "sync")["status"], "current")

    def test_propose_external_brief_at_terminal_boundary_and_after_single(self):
        from scripts import state_checkpoint
        project = self.repo / ".project"
        brief = self.root / "brief.md"

        def block(number, slug):
            return entry(number, slug).replace("Status:", "Surfaces: none\nStatus:") + (
                "Scope: in\n- Tracker ABC-17\nScope: out\n- None\nSuccess criteria\n"
                "1. Export works\nRisks\n- Format drift\nOpen questions\n- None\n")

        history = ("# Roadmap\n\n## Milestones\n\n" + block(1, "first")).replace(
            "Status: pending", "Status: abandoned").replace("Archive: null", "Archive: .project/archive/001-first")
        history += block(2, "second").replace("pending", "shipped").replace("Archive: null", "Archive: .project/archive/002-second")
        old = project / "archive/001-first"
        old.mkdir(parents=True)
        (old / "manifest.md").write_text("immutable")
        for single in (True, False):
            with self.subTest(single=single):
                number, slug = (2, "second") if single else (3, "third")
                branch = f"gsd-path/M{number:03d}"
                git(self.repo, "switch", "-c", branch)
                draft = block(number, slug)
                roadmap = project / "ROADMAP.md"
                if single:
                    roadmap.unlink()
                else:
                    roadmap.write_text(history, encoding="utf-8")
                    (project / "CHARTER.md").write_text("## Corrections\n", encoding="utf-8")
                    (project / "LESSONS.md").write_text("# Lessons\n- Keep", encoding="utf-8")
                    roadmap.chmod(0o755)  # Landed executable: the atomic rewrite by propose drops the bit legally.
                (project / "STATE.md").write_text(state_text(
                    milestone="null", phase="roadmap" if single else "define", status="active",
                    branch=branch, default_branch="trunk"), encoding="utf-8")
                self.commit(self.repo)
                head = git(self.repo, "rev-parse", "HEAD")
                git(self.repo, "push", "origin", "HEAD:trunk")
                brief.write_text(draft.replace("Status: pending", "Status: shipped"), encoding="utf-8")
                self.command(self.repo, "propose", "--brief", str(brief), error="pending")
                self.assertEqual(git(self.repo, "status", "--porcelain"), "")
                if single:
                    (project / "CHARTER.md").write_text("# Approved charter\n", encoding="utf-8")
                else:
                    blocked = draft.replace("Depends on: []", "Depends on: [M001]")
                    hidden = draft + "## Milestones\n\n" + block(4, "fourth").replace("Depends on: []", "Depends on: [M999]")
                    for invalid, reason in [(blocked, "dependency-ready"), (hidden, "Milestones section")]:
                        brief.write_text(invalid, encoding="utf-8")
                        self.command(self.repo, "propose", "--brief", str(brief), error=reason)
                    charter = project / "CHARTER.md"
                    brief.write_text(draft, encoding="utf-8")
                    charter.write_text("# Rewritten\n## Corrections\n", encoding="utf-8")
                    self.command(self.repo, "propose", "--brief", str(brief), error="landed")
                    charter.write_text("## Corrections\n", encoding="utf-8")
                    if os.name != "nt":  # Git on Windows does not track the executable bit.
                        charter.chmod(0o755)
                        self.command(self.repo, "propose", "--brief", str(brief), error="landed")
                        charter.chmod(0o644)
                    charter.write_text('## Corrections\n- 2026-12-29: "Allow exports."\n', encoding="utf-8")
                    lessons = project / "LESSONS.md"
                    lessons.write_text("# Lessons\n- Keep it\n", encoding="utf-8")
                    self.command(self.repo, "propose", "--brief", str(brief), error="landed")
                    lessons.write_text("# Lessons\n- Keep", encoding="utf-8")
                    if os.name != "nt":  # Git on Windows does not track the executable bit.
                        lessons.chmod(0o755)
                        self.command(self.repo, "propose", "--brief", str(brief), error="landed")
                        lessons.chmod(0o644)
                    lessons.write_text("# Lessons\n- Keep\n- Grow by lines\n", encoding="utf-8")
                brief.write_text(draft, encoding="utf-8")
                result = self.command(self.repo, "propose", "--brief", str(brief))
                self.assertEqual(result["status"], "awaiting-approval")
                self.assertEqual(git(self.repo, "rev-parse", "HEAD"), head)
                self.assertIsNone(pipeline_state.load_state(self.repo)[0].milestone)
                if not single:
                    self.assertTrue(roadmap.read_text(encoding="utf-8").startswith(history))
                    baseline = project / "ROADMAP.before-reslice.md"
                    baseline.write_bytes(roadmap.read_bytes())
                    with self.assertRaisesRegex(program.Error, "program propose"):
                        state_checkpoint.checkpoint_approval(self.repo, "roadmap-reslice", head, selected_milestone=slug)
                    baseline.unlink()
                state_checkpoint.checkpoint_approval(self.repo, "roadmap", head, selected_milestone=slug)
                self.assertIn("Status: active", roadmap.read_text(encoding="utf-8"))
                self.assertEqual((old / "manifest.md").read_text(), "immutable")

    def test_backfill_requires_fetched_terminal_history_at_proposal_and_approval(self):
        from scripts import state_checkpoint
        from tests.test_program_extension import _roadmap_entry

        project = self.repo / ".project"
        git(self.repo, "update-ref", "refs/remotes/origin/trunk", "HEAD")
        git(self.repo, "switch", "-c", "gsd-path/M002")
        (project / "STATE.md").write_text(state_text(
            phase="roadmap", status="active", milestone="null", branch="gsd-path/M002",
            default_branch="trunk"), encoding="utf-8")
        history = "# Roadmap\n\n## Milestones\n\n" + _roadmap_entry(
            1, "first", status="shipped", archive=".project/archive/001-first")
        path = project / "ROADMAP.md"
        git(self.repo, "config", "core.autocrlf", "false")
        path.write_bytes(history.encode("utf-8"))
        self.commit(self.repo)
        pending_ref = git(self.repo, "rev-parse", "HEAD^")
        terminal_ref = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "update-ref", "refs/remotes/origin/trunk", terminal_ref)
        state = pipeline_state.load_state(self.repo)[0]
        brief = self.root / "brief.md"
        draft = _roadmap_entry(2, "second", depends="[M001]")
        brief.write_bytes(draft.encode("utf-8"))
        sha = "f" * 40
        candidate = "# Roadmap\n\n## Milestones\n\n" + _roadmap_entry(
            1, "first", status="shipped", archive=".project/archive/001-first", integrated=sha) + draft
        second = _roadmap_entry(2, "second", status="shipped", archive=".project/archive/002-second")
        self.assertIsNone(roadmap.shipped_integrated_prefix(
            history + second, history.replace("Integrated: null", "Integrated: " + terminal_ref) + second))
        protected = project / "MEMBERS.md"
        protected.write_bytes(b"# Unauthorized membership\n")
        with self.assertRaisesRegex(program.Error, "landed"):
            program.validate_proposal(self.repo, state, brief=brief)
        protected.unlink()
        self.assertEqual(program.validate_proposal(self.repo, state, brief=brief)[2], history + draft)
        with self.assertRaisesRegex(program.Error, "ancestor"):
            program.validate_proposal(self.repo, state, candidate=candidate, selected="second")
        git(self.repo, "update-ref", "refs/remotes/origin/trunk", pending_ref)
        for missing in (False, True):
            with self.subTest(missing=missing):
                if missing:
                    git(self.repo, "update-ref", "-d", "refs/remotes/origin/trunk")
                with self.assertRaisesRegex(program.Error, "fetched default branch"):
                    program.validate_proposal(self.repo, state, brief=brief, landing=sha)
                with self.assertRaisesRegex(program.Error, "fetched default branch"):
                    program.validate_proposal(self.repo, state, candidate=candidate, selected="second")

        git(self.repo, "rm", ".project/ROADMAP.md")
        self.commit(self.repo)
        path.write_bytes(candidate.removesuffix(draft).encode("utf-8"))
        self.commit(self.repo)
        with self.assertRaisesRegex(program.Error, "fetched default branch"):
            program.validate_proposal(self.repo, state, candidate=candidate, selected="second")
        path.write_bytes(candidate.encode("utf-8"))
        self.commit(self.repo)
        head = git(self.repo, "rev-parse", "HEAD")
        for missing in (False, True):
            with self.subTest(committed=True, missing=missing):
                if not missing:
                    git(self.repo, "update-ref", "refs/remotes/origin/trunk", pending_ref)
                else:
                    git(self.repo, "update-ref", "-d", "refs/remotes/origin/trunk")
                with self.assertRaisesRegex(program.Error, "fetched default branch"):
                    state_checkpoint.checkpoint_approval(
                        self.repo, "roadmap", head, selected_milestone="second")
                self.assertEqual(path.read_bytes(), candidate.encode("utf-8"))
                with self.assertRaisesRegex(program.Error, "fetched default branch"):
                    program.validate_proposal(self.repo, state, brief=brief)
                with self.assertRaisesRegex(check_handoffs.HandoffError, "fetched default branch"):
                    check_handoffs.validate_charter_correction(self.repo)
        git(self.repo, "update-ref", "refs/remotes/origin/trunk", terminal_ref)
        with self.assertRaisesRegex(program.Error, "ancestor"):
            program.validate_proposal(self.repo, state, candidate=candidate, selected="second")

    def test_finished_history_rejects_archive_additions_and_executable_charter(self):
        from scripts import state_checkpoint
        from tests.test_program_extension import _roadmap_entry

        project = self.repo / ".project"
        git(self.repo, "switch", "-c", "gsd-path/M002")
        (project / "STATE.md").write_bytes(state_text(
            phase="roadmap", status="active", milestone="null", branch="gsd-path/M002",
            default_branch="trunk").encode())
        history = "# Roadmap\n\n## Milestones\n\n" + _roadmap_entry(
            1, "first", status="shipped", archive=".project/archive/001-first")
        path = project / "ROADMAP.md"
        path.write_bytes(history.encode())
        self.commit(self.repo)
        git(self.repo, "push", "origin", "HEAD:trunk")
        state = pipeline_state.load_state(self.repo)[0]
        brief = self.root / "brief.md"
        draft = _roadmap_entry(2, "second", depends="[M001]")
        brief.write_bytes(draft.encode())
        for stage in ("untracked", "staged", "committed"):
            with self.subTest(archive=stage):
                extra = project / "archive/004-legacy/MANIFEST.md"
                extra.parent.mkdir(parents=True, exist_ok=True)
                extra.write_bytes(b"# Extra\n")
                if stage == "staged":
                    git(self.repo, "add", ".project/archive")
                if stage == "committed":
                    self.commit(self.repo)
                with self.assertRaisesRegex(program.Error, "landed"):
                    program.validate_proposal(self.repo, state, brief=brief)
                with self.assertRaisesRegex(program.Error, "landed"):
                    program.validate_proposal(self.repo, state, candidate=history + draft, selected="second")
        with self.assertRaisesRegex(check_handoffs.HandoffError, "landed"):
            check_handoffs.validate_charter_correction(self.repo)
        path.write_bytes((history + draft).encode())
        self.commit(self.repo)
        with self.assertRaisesRegex(program.Error, "landed"):
            state_checkpoint.checkpoint_approval(
                self.repo, "roadmap", git(self.repo, "rev-parse", "HEAD"), selected_milestone="second")
        binding = project / "REPOSITORY.md"
        binding.write_bytes(b"Kind: new-github\n")
        with self.assertRaisesRegex(program.Error, "landed"):
            state_checkpoint.defer_approval(self.repo, "roadmap", selected_milestone="second")
        binding.unlink()
        git(self.repo, "rm", "-r", ".project/archive/004-legacy")
        self.commit(self.repo)
        path.write_bytes((history + draft.replace("Status: pending", "Status: abandoned")).encode())
        with self.assertRaisesRegex(check_handoffs.HandoffError, "landed"):
            check_handoffs.validate_charter_correction(self.repo)
        path.write_bytes((history + draft).encode())
        git(self.repo, "config", "core.filemode", "false")
        git(self.repo, "update-index", "--chmod=+x", ".project/CHARTER.md")
        for committed in (False, True):
            with self.subTest(executable=committed):
                if committed:
                    git(self.repo, "commit", "-m", "mode-only change")
                with self.assertRaisesRegex(check_handoffs.HandoffError, "executable"):
                    check_handoffs.validate_charter_correction(self.repo)
                with self.assertRaisesRegex(program.Error, "executable"):
                    program.validate_proposal(self.repo, state, brief=brief)

    def test_four_digit_dependencies_survive_proposal_and_approval(self):
        from scripts import state_checkpoint
        from tests.test_program_extension import _roadmap_entry

        project = self.repo / ".project"
        git(self.repo, "switch", "-c", "gsd-path/M1000")
        (project / "STATE.md").write_text(state_text(
            phase="roadmap", status="active", milestone="null", branch="gsd-path/M1000",
            default_branch="trunk"), encoding="utf-8")
        path = project / "ROADMAP.md"
        history = "# Roadmap\n\n## Milestones\n\n" + _roadmap_entry(
            999, "prior", status="shipped", archive=".project/archive/999-prior")
        path.write_text(history, encoding="utf-8")
        self.commit(self.repo)
        head = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "push", "origin", "HEAD:trunk")
        brief = self.root / "brief.md"
        first = _roadmap_entry(1000, "next-step", depends="[M999]")
        second = _roadmap_entry(1001, "later", depends="[M1000]")
        brief.write_text(first + second, encoding="utf-8")
        result = self.command(self.repo, "propose", "--brief", str(brief))
        self.assertEqual(result["milestones"], ["M1000", "M1001"])
        state_checkpoint.checkpoint_approval(self.repo, "roadmap", head, selected_milestone="next-step")
        self.assertEqual(path.read_text(encoding="utf-8"),
                         history + first.replace("Status: pending", "Status: active") + second)

    def test_checkout_conversion_preserves_landed_blob_during_extension(self):
        from scripts import state_checkpoint
        from tests.test_program_extension import _roadmap_entry

        project = self.repo / ".project"
        git(self.repo, "switch", "-c", "gsd-path/M002")
        (project / ".gitattributes").write_bytes(b"ROADMAP.md text eol=crlf\n")
        (project / "STATE.md").write_bytes(state_text(
            phase="roadmap", status="active", milestone="null", branch="gsd-path/M002",
            default_branch="trunk").encode())
        path = project / "ROADMAP.md"
        original = ("# Roadmap\n\n## Milestones\n\n" + _roadmap_entry(
            1, "first", status="shipped", archive=".project/archive/001-first")).encode()
        path.write_bytes(original)
        self.commit(self.repo)
        head = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "push", "origin", "HEAD:trunk")
        path.unlink()
        git(self.repo, "restore", ".project/ROADMAP.md")
        checkout = original.replace(b"\n", b"\r\n")
        self.assertEqual(path.read_bytes(), checkout)
        brief = self.root / "brief.md"
        brief.write_bytes(_roadmap_entry(2, "second", depends="[M001]").encode())
        self.command(self.repo, "propose", "--brief", str(brief), "--landing", head)
        expected = checkout.replace(b"Integrated: null", b"Integrated: " + head.encode())
        self.assertTrue(path.read_bytes().startswith(expected))
        state_checkpoint.checkpoint_approval(self.repo, "roadmap", head, selected_milestone="second")
        self.assertTrue(path.read_bytes().startswith(expected))
        blob = subprocess.check_output(["git", "show", "HEAD:.project/ROADMAP.md"], cwd=self.repo)
        self.assertTrue(blob.startswith(original.replace(b"Integrated: null", b"Integrated: " + head.encode())))

    def test_unfinished_approval_rechecks_charter_mode_and_fetched_history(self):
        from scripts import state_checkpoint
        from tests.test_program_extension import _roadmap_entry

        project = self.repo / ".project"
        git(self.repo, "switch", "-c", "gsd-path/M002")
        git(self.repo, "config", "core.filemode", "true" if os.name != "nt" else "false")
        (project / "STATE.md").write_bytes(state_text(
            phase="roadmap", status="active", milestone="null", branch="gsd-path/M002",
            default_branch="trunk").encode())
        history = "# Roadmap\n\n## Milestones\n\n" + _roadmap_entry(
            1, "first", status="shipped", archive=".project/archive/001-first")
        path = project / "ROADMAP.md"
        path.write_bytes(history.encode())
        self.commit(self.repo)
        head = git(self.repo, "rev-parse", "HEAD")
        ref = "refs/remotes/origin/trunk"
        git(self.repo, "push", "origin", "HEAD:trunk")
        path.write_bytes((history + _roadmap_entry(2, "second", depends="[M001]")).encode())

        def approve():
            state_checkpoint.checkpoint_approval(self.repo, "roadmap", head, selected_milestone="second")

        with mock.patch.object(state_checkpoint, "isolation_checkpoint", side_effect=state_checkpoint.IsolationError("interrupted")):
            with self.assertRaisesRegex(program.Error, "interrupted"):
                approve()
        charter = project / "CHARTER.md"
        mode = charter.stat().st_mode
        if os.name != "nt":
            charter.chmod(mode | 0o100)
            with self.assertRaisesRegex(program.Error, "executable"):
                approve()
            self.assertEqual(git(self.repo, "rev-parse", "HEAD"), head)
            charter.chmod(mode)
        git(self.repo, "update-ref", "-d", ref)
        with self.assertRaisesRegex(program.Error, "fetched"):
            state_checkpoint.resume_checkpoint(self.repo)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), head)
        git(self.repo, "update-ref", ref, head)
        self.assertEqual(state_checkpoint.resume_checkpoint(self.repo)["state"]["milestone"], "second")

    def test_archive_gap_and_crlf_history_survive_proposal_and_approval(self):
        from scripts import state_checkpoint
        from tests.test_program_extension import _roadmap_entry

        project = self.repo / ".project"
        git(self.repo, "switch", "-c", "gsd-path/M005")
        git(self.repo, "config", "core.autocrlf", "false")
        (project / "STATE.md").write_text(state_text(
            phase="roadmap", status="active", milestone="null", branch="gsd-path/M005",
            default_branch="trunk"), encoding="utf-8")
        old = project / "archive/004-legacy"
        old.mkdir(parents=True)
        (old / "manifest.md").write_bytes(b"# Manifest\n")
        path = project / "ROADMAP.md"
        landed = ("# Roadmap\n\n## Milestones\n\n" + _roadmap_entry(
            1, "first", status="shipped", archive=".project/archive/001-first")).replace("\n", "\r\n").encode()
        path.write_bytes(landed)
        self.commit(self.repo)
        head = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "push", "origin", "HEAD:trunk")
        brief = self.root / "brief.md"
        first = _roadmap_entry(5, "fifth", depends="[M001]")
        second = _roadmap_entry(6, "sixth", depends="[M005]")
        brief.write_text(first + _roadmap_entry(7, "seventh"), encoding="utf-8")
        self.command(self.repo, "propose", "--brief", str(brief), error="contiguous")
        brief.write_text(first + second, encoding="utf-8")
        result = self.command(self.repo, "propose", "--brief", str(brief), "--landing", head)
        self.assertEqual(result["milestones"], ["M005", "M006"])
        expected = landed.replace(b"Integrated: null", b"Integrated: " + head.encode())
        self.assertEqual(path.read_bytes(), expected + (first + second).encode())
        path.write_bytes(path.read_bytes().replace(b"\r\n", b"\n", 1))
        with self.assertRaisesRegex(program.Error, "history"):
            state_checkpoint.checkpoint_approval(self.repo, "roadmap", head, selected_milestone="fifth")
        path.write_bytes(expected + (first + second).encode())
        state_checkpoint.checkpoint_approval(self.repo, "roadmap", head, selected_milestone="fifth")
        self.assertEqual(path.read_bytes(), expected + (first.replace("Status: pending", "Status: active") + second).encode())

        (project / "STATE.md").write_bytes(state_text(
            phase="inspect", status="active", milestone="fifth", branch="gsd-path/M005",
            default_branch="trunk").encode())
        (project / "ROADMAP.before-reslice.md").write_bytes(path.read_bytes())
        state_checkpoint.checkpoint_approval(
            self.repo, "roadmap-reslice", git(self.repo, "rev-parse", "HEAD"), selected_milestone="fifth")
        self.assertTrue(subprocess.check_output(["git", "show", "HEAD:.project/ROADMAP.md"], cwd=self.repo).startswith(expected))
        (project / "REPOSITORY.md").write_bytes(b"Kind: new-github\n")
        (project / "ROADMAP.before-reslice.md").write_bytes(path.read_bytes())
        state_checkpoint.defer_approval(self.repo, "roadmap-reslice", selected_milestone="fifth")
        self.assertTrue(path.read_bytes().startswith(expected))

    def test_abandoned_entry_keeps_separator_during_reslice_and_handoff(self):
        from tests.test_program_extension import _roadmap_entry

        project = self.repo / ".project"
        (project / "STATE.md").write_text(state_text(
            phase="roadmap", status="active", milestone="null", branch="gsd-path/M001"), encoding="utf-8")
        first = "# Roadmap\n\n## Milestones\n\n" + _roadmap_entry(
            1, "first", status="abandoned", archive=".project/archive/001-first")
        second = _roadmap_entry(2, "second")
        path = project / "ROADMAP.md"
        path.write_text(first.rstrip("\n"), encoding="utf-8")
        self.commit(self.repo)
        self.assertEqual(check_handoffs.validate_roadmap(self.repo, candidate=first + second)["milestones"],
                         ["M001", "M002"])
        before = first + "\n" + second
        path.write_text(before, encoding="utf-8")
        self.commit(self.repo)
        self.assertEqual(check_handoffs.validate_roadmap(self.repo)["milestones"], ["M001", "M002"])
        self.assertIn("Status: active", roadmap.reslice(before, before, "roadmap", "second"))
        for separator in ("", "\n\n"):
            with self.subTest(separator=separator):
                candidate = first + separator + second
                with self.assertRaisesRegex(check_handoffs.HandoffError, "changed abandoned"):
                    check_handoffs.validate_roadmap(self.repo, candidate=candidate)
                with self.assertRaisesRegex(roadmap.RoadmapError, "abandoned"):
                    roadmap.reslice(before, candidate, "roadmap", "second")

    def test_reslice_after_abandon_for_every_lessons_ending(self):
        project, brief, start = self.repo / ".project", self.root / "brief.md", git(self.repo, "rev-parse", "HEAD")

        def block(number, slug, status="pending"):
            return entry(number, slug, status=status).replace("Status:", "Surfaces: none\nStatus:").replace(
                "Archive: null", "Archive: null" if status == "pending" else f"Archive: .project/archive/{number:03d}-{slug}") + (
                "Scope: in\n- Export\nScope: out\n- None\nSuccess criteria\n1. Export works\n"
                "Risks\n- Format drift\nOpen questions\n- None\n")

        git(self.repo, "config", "core.autocrlf", "false")
        closed = block(1, "first", "abandoned") + block(2, "second", "shipped")
        prefix = ("# Roadmap\n\n## Milestones\n\n" + closed).replace("\n", "\r\n").encode()
        brief.write_text(block(3, "third") + block(4, "fourth"), encoding="utf-8")

        def run(script, *args):
            result = subprocess.run([sys.executable, "-B", str(Path(PIPELINE_STATE_SCRIPT).with_name(script)), *args,
                                     "--repo", str(self.repo)], capture_output=True, encoding="utf-8")
            self.assertEqual(result.returncode, 0, result.stderr)

        def state(**fields):
            (project / "STATE.md").write_text(state_text(
                status="active", branch="gsd-path/M003", default_branch="trunk", **fields), encoding="utf-8")
            self.commit(self.repo)

        for ending in ("\n\n", "\n\n\n", " \n", ""):
            with self.subTest(ending=ending):
                git(self.repo, "switch", "-C", "gsd-path/M003", start)
                git(self.repo, "clean", "-fdq")
                (project / "ROADMAP.md").write_bytes(prefix)
                (project / "LESSONS.md").write_bytes(("# Lessons\n- Keep" + ending).encode())
                state(milestone="null", phase="define")
                git(self.repo, "push", "--force", "origin", "HEAD:trunk")
                self.command(self.repo, "propose", "--brief", str(brief))
                run("pipeline_state.py", "approve", "--kind", "roadmap", "--milestone", "third",
                    "--expected-head", git(self.repo, "rev-parse", "HEAD"))
                for name in ("intent/INTENT.md", "research/SYNTHESIS.md"):
                    (project / name).parent.mkdir(exist_ok=True)
                    (project / name).write_text("# Demo\n", encoding="utf-8")
                state(milestone="third", phase="build")
                run("archive_milestone.py", "abandon", "--slug", "third", "--reason", "stop")
                self.assertTrue((project / "ROADMAP.md").read_bytes().startswith(prefix))
                self.assertEqual((project / "LESSONS.md").read_text(encoding="utf-8"),
                                 "# Lessons\n- Keep\n\n- 003-third — abandoned: stop\n")
                (project / "ROADMAP.before-reslice.md").write_bytes((project / "ROADMAP.md").read_bytes())
                run("pipeline_state.py", "approve", "--kind", "roadmap-reslice", "--milestone", "fourth",
                    "--expected-head", git(self.repo, "rev-parse", "HEAD"))
                self.assertEqual(pipeline_state.load_state(self.repo)[0].milestone, "fourth")
                self.assertTrue((project / "ROADMAP.md").read_bytes().startswith(prefix))
                (project / "ROADMAP.before-reslice.md").write_bytes((project / "ROADMAP.md").read_bytes())
                run("pipeline_state.py", "approve", "--kind", "roadmap-reslice", "--milestone", "fourth",
                    "--expected-head", git(self.repo, "rev-parse", "HEAD"))
                self.assertTrue((project / "ROADMAP.md").read_bytes().startswith(prefix))

    def test_extend_shipped_program(self):
        from scripts import archive_milestone, members, pipeline_git, promote_lookahead, state_checkpoint
        from tests.test_archive_milestone import ArchiveMilestoneTests
        from tests.test_handoffs import ROADMAP
        case = ArchiveMilestoneTests()
        repo, origin = self.root / "publisher", self.root / "published.git"
        repo.mkdir()
        case.make_publishable_bound_repo(repo, origin, default="trunk")
        project = repo / ".project"
        charter = project / "CHARTER.md"
        original = "## Vision\nDemo\n## Corrections\n"
        charter.write_text(original, encoding="utf-8")
        (project / "SYNTHESIS.md").write_text("## Decisions\n- Demo\n")
        (project / "LESSONS.md").write_text("# Lessons\n- Keep history\n")
        (project / "MEMBERS.md").write_text(members.render([
            dict(name="sdk", checkout=str(self.repo), remote=str(self.root / "remote"), integration="direct")
        ]), encoding="utf-8")
        roadmap = project / "ROADMAP.md"
        history = ROADMAP.replace("active", "shipped").replace("Archive: null", "Archive: .project/archive/001-demo")
        roadmap.write_text(history, encoding="utf-8")
        git(repo, "add", ".project/MEMBERS.md")
        git(repo, "commit", "-m", "register sdk")
        case.restamp_final_review(repo)
        _, ship = case.ship_canonical_bound(repo)
        integration.integrate(repo, "demo")
        landing = integration.validate_integrated(repo, "demo")["integrate"]
        git(repo, "fetch", "origin")
        base = git(repo, "rev-parse", "origin/trunk")
        self.assertEqual(promote_lookahead.select_fetched_base(repo, base, "origin/trunk", False)["status"], "complete")
        branch = "gsd-path/M002"
        pipeline_git.bind_next_milestone_branch(repo, branch, "gsd-path/M001", ship, "origin/trunk", base, landing)

        def transition(event, **changes):
            pipeline_state.transition_state(repo, pipeline_state.load_state(repo)[0].json(), changes, event)

        transition("extend with a slug", phase="inspect", status="active", branch=branch, milestone="export", archive=None)
        row, reslice = ROADMAP[ROADMAP.index("### M001"):], project / "ROADMAP.before-reslice.md"
        for path in (roadmap, reslice):
            path.write_text(history + row.replace("M001 — demo", "M002 — export") + row.replace(
                "M001 — demo", "M003 — share").replace("Status: active", "Status: shipped"), encoding="utf-8")
        git(repo, "commit", "-m", "rows without a proposal", "--", str(roadmap))
        with self.assertRaisesRegex(program.Error, "landed"):
            state_checkpoint.checkpoint_approval(
                repo, "roadmap-reslice", git(repo, "rev-parse", "HEAD"), selected_milestone="export")
        reslice.unlink()
        git(repo, "reset", "--hard", base)
        transition(f"extend from {base} after {landing}", phase="inspect", status="active",
                   branch=branch, milestone=None, archive=None)
        self.assertEqual(pipeline_state.route_state(repo)["route"]["phase"], "inspect")
        transition("inspection complete", status="done")
        route = pipeline_state.route_state(repo)["route"]
        self.assertEqual((route["action"], route["phase"], route["mode"]), ("run-phase", "define", "program-extension"))
        bundle = Path(__file__).resolve().parents[1] / "skills/path"
        router = (bundle / "SKILL.md").read_text(encoding="utf-8").split("explicit extension request")[1]
        script, *args = shlex.split(router.split("```text")[1].split("```")[0])
        self.assertEqual(script, "pipeline_state.py")
        bindings = {"<root>": str(repo), "<branch>": branch}
        subprocess.run([sys.executable, "-B", str(bundle / "scripts/pipeline_state.py"),
                        *(bindings.get(arg, arg) for arg in args)], check=True, capture_output=True)
        state = pipeline_state.load_state(repo)[0]
        self.assertEqual((state.phase, state.status, state.branch, state.milestone, state.archive),
                         ("define", "active", branch, None, None))
        brief = self.root / "brief.md"
        first = ROADMAP[ROADMAP.index("### M001"):].replace("M001 — demo", "M002 — export").replace(
            "Status: active", "Status: pending")
        appendix = first + first.replace("M002 — export", "M003 — share")
        hidden = first + "## Milestones\n\n" + appendix[len(first):].replace("Depends on: []", "Depends on: [M999]")
        brief.write_text(appendix, encoding="utf-8")
        amended = original + '- 2026-12-29: "Allow exports."\n'

        def drafts():
            return (project / "STATE.md").read_bytes(), roadmap.read_bytes()

        synthesis = project / "SYNTHESIS.md"
        journal = pipeline_state._git_path(repo, pipeline_state.BIND_NEXT_JOURNAL_DIR) / "M002.json"
        binding = json.loads(journal.read_text(encoding="utf-8"))

        def committed_edits(approve):
            saved = drafts()
            edits = [(charter, b"changed"), (synthesis, b"changed"), (project / "archive/001-demo/MANIFEST.md", None),
                     (roadmap, saved[1].replace(b"First release", b"Changed release"))]
            for path, data in edits:
                with self.subTest(committed=path.name, approve=approve):
                    path.unlink() if data is None else path.write_bytes(data)
                    git(repo, "commit", "-m", "inspect edit", "--", str(path))
                    head, before = git(repo, "rev-parse", "HEAD"), drafts()
                    journal.write_text(json.dumps({**binding, "base": head}), encoding="utf-8")
                    args = ("approve", "--kind", "roadmap", "--milestone", "export", "--expected-head", head) if approve else (
                        "program", "propose", "--brief", str(brief))
                    result = subprocess.run([sys.executable, "-B", str(PIPELINE_STATE_SCRIPT), *args, "--repo", str(repo)], capture_output=True)
                    self.assertEqual((result.returncode, drafts(), git(repo, "rev-parse", "HEAD")), (1, before, head))
                git(repo, "reset", "--hard", base)
                (project / "STATE.md").write_bytes(saved[0])
                roadmap.write_bytes(saved[1])
                journal.write_text(json.dumps(binding), encoding="utf-8")

        committed_edits(False)
        roadmap.unlink()
        self.command(repo, "propose", "--brief", str(brief), error="landed")
        self.assertFalse(roadmap.exists())
        git(repo, "restore", str(roadmap))
        for path in (synthesis, project / "LESSONS.md"):
            with self.subTest(propose=path.name):
                before = drafts()
                path.write_bytes(path.read_bytes().rstrip() + b"\r changed\n")  # A lone CR is no line boundary.
                result = subprocess.run([sys.executable, "-B", str(PIPELINE_STATE_SCRIPT), "program",
                                         "propose", "--repo", str(repo), "--brief", str(brief)], capture_output=True)
                self.assertEqual(result.returncode, 1)
                self.assertIn(b"history", result.stderr)
                self.assertEqual(drafts(), before)
            git(repo, "restore", str(path))
        self.command(repo, "propose", "--brief", str(brief))
        committed_edits(True)
        saved = drafts()
        for path in (roadmap, reslice, charter):
            path.write_bytes(saved[1].replace(b"Status: shipped", b"Status: abandoned"))
        git(repo, "commit", "-am", "tamper before a re-slice")
        with self.assertRaisesRegex(program.Error, "landed"):
            state_checkpoint.checkpoint_approval(
                repo, "roadmap-reslice", git(repo, "rev-parse", "HEAD"), selected_milestone="export")
        reslice.unlink()
        git(repo, "reset", "--hard", base)
        (project / "STATE.md").write_bytes(saved[0])
        roadmap.write_bytes(saved[1])
        candidate = history + appendix
        self.assertIsNone(pipeline_state.load_state(repo)[0].milestone)
        with self.assertRaisesRegex(program.Error, "approval requires"):
            transition("program roadmap approved", status="done", milestone="export")

        def refuse(reason, slug="export"):
            with self.assertRaisesRegex(program.Error, reason):
                state_checkpoint.checkpoint_approval(repo, "roadmap", base, selected_milestone=slug)
            self.assertEqual(git(repo, "rev-parse", "HEAD"), base)

        before = drafts()
        synthesis.write_bytes(b"changed")
        with self.subTest(approval="regular"):
            refuse("history")
            self.assertEqual(drafts(), before)
        binding = project / "REPOSITORY.md"
        binding.write_text("Kind: new-github\n", encoding="utf-8")
        with self.subTest(approval="deferred"):
            with self.assertRaisesRegex(program.Error, "history"):
                state_checkpoint.defer_approval(repo, "roadmap", selected_milestone="export")
            self.assertEqual(drafts(), before)
        binding.unlink()
        git(repo, "restore", str(synthesis))
        (project / "research").mkdir(exist_ok=True)
        for path in (project / "LESSONS.md", project / "MEMBERS.md", project / "archive/001-demo/MANIFEST.md"):
            moved = project / "research" / path.name
            git(repo, "mv", str(path), str(moved))
            refuse("history")
            git(repo, "mv", str(moved), str(path))
            for change in (path.unlink, lambda: path.write_bytes(b"edited")):
                change()
                refuse("history")
                git(repo, "restore", str(path))
        with tempfile.TemporaryDirectory(dir=project / "archive/001-demo") as extra:
            (Path(extra) / "extra.md").write_bytes(b"unreviewed")
            refuse("history")
        transition("review blocked", status="blocked")
        transition("review resumed", status="active")
        self.assertEqual(self.command(repo, "propose", "--brief", str(brief))["status"], "awaiting-approval")
        for slug, text, draft, reason in [
            ("export", original + "\n## Extra\n- Nope\n", candidate, "landed"),
            ("export", "replacement", candidate, "landed"),
            ("export", original, candidate.replace("First release", "changed", 1), "history"),
            ("export", original, history + hidden, "landed"),
            ("share", original, candidate, "first pending"),
        ]:
            with self.subTest(reason=reason):
                charter.write_text(text, encoding="utf-8")
                roadmap.write_text(draft, encoding="utf-8")
                refuse(reason, slug)
        charter.write_text(original, encoding="utf-8")
        roadmap.write_text(candidate, encoding="utf-8")
        git(repo, "commit", "-am", "checkpoint the proposed roadmap")
        state_checkpoint.checkpoint_approval(repo, "roadmap", git(repo, "rev-parse", "HEAD"), selected_milestone="export")
        self.assertEqual(pipeline_state.route_state(repo)["route"]["phase"], "define")
        self.assertEqual(pipeline_state.load_state(repo)[0].milestone, "export")
        self.assertEqual(git(repo, "show", "HEAD:.project/ROADMAP.md"),
                         candidate.replace("Status: pending", "Status: active", 1).strip())
        self.assertEqual(git(repo, "diff", ship, "HEAD", "--", ".project/CHARTER.md", ".project/LESSONS.md",
                             ".project/MEMBERS.md", ".project/archive"), "")
        git(self.root, "clone", str(origin), str(self.other))
        self.assertEqual(archive_milestone.validate(self.other, historical=True)["commit"], ship)
        self.assertEqual(integration.validate_integrated(self.other, "demo", historical=True)["commit"], ship)
        transition("definition started", phase="define", status="active")
        approved = roadmap.read_text(encoding="utf-8")
        for grown in (approved.replace("\n### M002", "\n- Also shipped\n### M002"),
                      approved.replace("Status: pending", "Status: shipped"),
                      approved + "## Milestones\n\n" + first.replace("M002 — export", "M004 — later"), approved):
            for path in (roadmap, reslice):
                path.write_text(grown, encoding="utf-8")
            with self.assertRaisesRegex(program.Error, "landed") if grown != approved else self.subTest("legal re-slice"):
                state_checkpoint.checkpoint_approval(
                    repo, "roadmap-reslice", git(repo, "rev-parse", "HEAD"), selected_milestone="export")
        # The abandon step on the extension branch, written by hand as that step writes it, then its re-slice.
        state = project / "STATE.md"
        state.write_text(state.read_text(encoding="utf-8").replace("phase: define", "phase: roadmap").replace(
            "milestone: export", "milestone: null") + "- 2026-12-29 — roadmap — milestone abandoned: export; "
            "archive: .project/archive/002-export; ruling: stop\n", encoding="utf-8")
        roadmap.write_text(roadmap.read_text(encoding="utf-8").replace("Status: active", "Status: abandoned").replace(
            "Archive: null", "Archive: .project/archive/002-export", 1), encoding="utf-8")
        (project / "archive/002-export").mkdir()
        (project / "archive/002-export/MANIFEST.md").write_text("abandoned\n", encoding="utf-8")
        archive_milestone.append_abandon_lesson(project / "LESSONS.md", "002-export", "stop")
        git(repo, "add", ".project")
        git(repo, "commit", "-m", "build: abandon milestone export")
        reslice.write_bytes(roadmap.read_bytes())
        abandoned_head = git(repo, "rev-parse", "HEAD")
        extra = project / "archive/004-extra/MANIFEST.md"
        extra.parent.mkdir()
        extra.write_bytes(b"unapproved\n")
        git(repo, "add", ".project/archive/004-extra")
        git(repo, "commit", "-m", "unrelated change after abandonment")
        with self.assertRaisesRegex(program.Error, "program propose"):
            state_checkpoint.checkpoint_approval(
                repo, "roadmap-reslice", git(repo, "rev-parse", "HEAD"), selected_milestone="share")
        git(repo, "reset", "--keep", abandoned_head)
        state_checkpoint.checkpoint_approval(repo, "roadmap-reslice", git(repo, "rev-parse", "HEAD"), selected_milestone="share")
        self.assertEqual(pipeline_state.load_state(repo)[0].milestone, "share")
        reslice.write_bytes(roadmap.read_bytes())
        head = git(repo, "rev-parse", "HEAD")
        manifest = project / "archive/002-export/MANIFEST.md"
        manifest.write_bytes(b"changed\n")
        with self.assertRaisesRegex(program.Error, "archive"):
            state_checkpoint.checkpoint_approval(repo, "roadmap-reslice", head, selected_milestone="share")
        git(repo, "restore", ".project/archive/002-export")
        state_checkpoint.checkpoint_approval(repo, "roadmap-reslice", head, selected_milestone="share")

    def test_finish_uses_actual_archive_and_remote_tag_proof(self):
        from tests.test_archive_milestone import ArchiveMilestoneTests
        case = ArchiveMilestoneTests()
        repo = self.root / "publisher"
        repo.mkdir()
        case.make_publishable_bound_repo(repo, self.root / "published.git")
        case.ship_canonical_bound(repo)
        removed = {"root": str(self.root / "removed"), "milestone": "earlier", "branch": "gsd-path/M000",
                   "synced": True, "files": [], "landing": {"commit": "1"*40}}
        pipeline_state._write_json(program.registry(repo), {"tracks": [
            removed, {"root": str(repo), "milestone": "demo", "branch": "gsd-path/M001",
                      "synced": True, "files": []}]})
        self.command(repo, "finish", error="verified integration")
        result = case.integrate(repo)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.command(repo, "finish")["status"], "integrated")
        board = self.command(repo, "list")
        self.assertIsNone(board["ship_turn"])
        self.assertEqual([(row["milestone"], row["phase"], row["status"]) for row in board["tracks"]],
                         [("earlier", "shipped", "done"), ("demo", "shipped", "done")])

    def test_queue_blocks_serial_restart_and_missing_link_blocks_ship(self):
        from scripts import pipeline_git
        self.start()
        with self.assertRaisesRegex(pipeline_git.PipelineGitError, "parallel program"):
            pipeline_git.bind_next_milestone_branch(self.repo, "gsd-path/M002", "gsd-path/M001",
                                                     "0"*40, "origin/trunk", "0"*40, "0"*40)
        (self.other / ".git/gsd-path-program-owner.json").unlink()
        with self.assertRaisesRegex(pipeline_state.PipelineStateError, "missing program"):
            program.gate(self.other, "ship")

    def test_runtime_and_unsynced_final_are_guarded(self):
        from scripts import lean_verification, check_handoffs
        self.start()
        state = self.other / ".project/STATE.md"
        state.write_text(state_text(milestone="second", phase="ship", status="active",
                                    branch="gsd-path/M002", default_branch="trunk"), encoding="utf-8")
        self.commit(self.other)
        with self.assertRaisesRegex(check_handoffs.HandoffError, "waiting for first"):
            lean_verification.prepare_final(self.other, git(self.other, "rev-parse", "HEAD"))
        self.assertFalse((self.other / ".project/build/verify-ledger.jsonl").exists())
        self.assertFalse((self.other / ".project/review").exists())

    def test_refuses_an_active_pipeline_on_the_default_branch(self):
        git(self.repo, "push", "origin", "HEAD:trunk")
        self.command(self.repo, "open", "--milestone", "second", "--checkout", str(self.other),
                     error="active pipeline")
        self.assertFalse(self.other.exists())

    def test_pinned_runtime_opens_three_tracks_and_reports_blockers(self):
        from scripts import runtime_store
        package = PIPELINE_STATE_SCRIPT.parents[1]
        (self.repo / ".project/ROADMAP.md").write_text(self.map.replace("[M001]", "[]"), encoding="utf-8")
        self.commit(self.repo)
        home = self.root / "home"
        home.mkdir()
        with mock.patch.dict(os.environ, {"HOME": str(home), "USERPROFILE": str(home)}):
            pin = runtime_store.publish(package)
            helper = home / ".gsd-path/runtimes" / pin["digest"] / "pipeline_state.py"
            for slug in ("second", "third"):
                opened = subprocess.run([sys.executable, "-B", str(helper), "program", "open",
                                         "--repo", str(self.repo), "--milestone", slug,
                                         "--checkout", str(self.root / slug),
                                         "--template", str(package / "skills/gsd-path/templates/state.md")],
                                        cwd=self.repo, capture_output=True, encoding="utf-8")
                self.assertEqual(opened.returncode, 0, opened.stderr)
        board = self.command(self.root / "third", "list")
        self.assertEqual([r["milestone"] for r in board["tracks"]], ["first", "second", "third"])
        self.assertEqual([r["status"] for r in board["tracks"]], ["active"] * 3)
        self.assertEqual(board["tracks"][2]["waiting_for"], "first")

    def test_sync_rejects_product_drift_without_modifying_either_tree(self):
        self.start()
        writer = self.root / "writer"
        git(self.root, "clone", "remote", str(writer))
        git(writer, "config", "user.email", "test@example.org")
        git(writer, "config", "user.name", "Fixture")
        (writer / "src").mkdir()
        (writer / "src/one").write_text("conflict")
        self.commit(writer)
        git(writer, "push", "origin", "trunk")
        head = git(self.repo, "rev-parse", "HEAD")
        self.command(self.repo, "sync", error="src/one")
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), head)
        self.assertFalse((self.repo / "src/one").exists())
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")
        with self.assertRaisesRegex(program.Error, "sync"):
            program.gate(self.repo, "ship")

    def interrupt_sync(self, *, after_merge):
        self.start()
        writer = self.root / "writer"
        git(self.root, "clone", "remote", str(writer))
        git(writer, "config", "user.email", "test@example.org")
        git(writer, "config", "user.name", "Fixture")
        (writer / "upstream").write_text("incoming")
        self.commit(writer)
        git(writer, "push", "origin", "trunk")

        run_git = program.git

        def interrupt(repo, *args):
            if args[0] != "merge":
                return run_git(repo, *args)
            if after_merge:
                run_git(repo, *args)
            raise OSError("interrupted sync")

        with mock.patch.object(program, "git", side_effect=interrupt):
            with self.assertRaisesRegex(OSError, "interrupted sync"):
                program.run(Namespace(repo=self.repo, operation="sync"))
        with self.assertRaisesRegex(program.Error, "sync"):
            program.gate(self.repo, "ship")
        return git(self.repo, "rev-parse", "HEAD")

    def test_sync_resumes_after_fast_forward_without_reapplying_product(self):
        head = self.interrupt_sync(after_merge=True)
        self.assertEqual((self.repo / "upstream").read_text(), "incoming")
        self.command(self.repo, "sync")
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), head)
        program.gate(self.repo, "ship")

    def test_sync_rechecks_upstream_before_fast_forward(self):
        self.interrupt_sync(after_merge=False)
        self.assertFalse((self.repo / "upstream").exists())
        self.command(self.repo, "sync")
        self.assertEqual((self.repo / "upstream").read_text(), "incoming")
        program.gate(self.repo, "ship")

    def test_interrupted_sync_rejects_unexpected_head(self):
        self.interrupt_sync(after_merge=False)
        git(self.repo, "commit", "--allow-empty", "-m", "unrelated commit")
        self.command(self.repo, "sync", error="moved during sync")
        self.assertFalse((self.repo / "upstream").exists())

    def test_sync_rejects_unrelated_program_changes_on_default(self):
        self.start()
        writer = self.root / "writer"
        git(self.root, "clone", "remote", str(writer))
        git(writer, "config", "user.email", "test@example.org")
        git(writer, "config", "user.name", "Fixture")
        (writer / ".project").mkdir()
        (writer / ".project/CHARTER.md").write_text("another program")
        self.commit(writer)
        git(writer, "push", "origin", "trunk")
        head = git(self.repo, "rev-parse", "HEAD")
        self.command(self.repo, "sync", error="program files changed")
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), head)
