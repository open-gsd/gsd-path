"""End-to-end tests for program extension charter corrections, integration gating, and Integrated backfill."""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from scripts import check_handoffs, pipeline_git, pipeline_state, state_checkpoint
from tests.test_pipeline_state import run_git

ROOT = Path(__file__).resolve().parents[1]
PIPELINE_STATE = ROOT / "scripts" / "pipeline_state.py"
PIPELINE_GIT = ROOT / "scripts" / "pipeline_git.py"
CHECK_HANDOFFS = ROOT / "scripts" / "check_handoffs.py"


CHARTER_TEMPLATE = """# Charter — demo

Review panel: off

## Vision

Long-lived demo program.

## Full scope: in

- Core workflow

## Full scope: out (vetoes)

- Telemetry — owner veto

## Constraints

Python stdlib only.

## Program success criteria

1. Core workflow runs cleanly.

## Open questions

- None

## Corrections

- 2026-12-01: "Initial program charter approved"
"""


def _roadmap_entry(
    number: int,
    slug: str,
    *,
    depends: str = "[]",
    status: str = "pending",
    archive: str = "null",
    integrated: str = "null",
    goal: str | None = None,
) -> str:
    return (
        f"### M{number:03d} — {slug}\n\n"
        f"Goal: {goal or f'Deliver {slug}'}\n"
        f"Depends on: {depends}\n"
        "Surfaces: none\n"
        f"Status: {status}\n"
        f"Archive: {archive}\n"
        f"Integrated: {integrated}\n\n"
        "Scope: in\n"
        f"- Deliver {slug}\n\n"
        "Scope: out\n"
        "- None\n\n"
        "Success criteria\n"
        f"1. {slug} works\n\n"
        "Risks\n"
        "- Scope drift\n\n"
        "Open questions\n"
        "- None\n"
    )


def _run_py(script: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        [sys.executable, "-B", str(script), *args],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
    )
    if check and result.returncode != 0:
        raise AssertionError(f"{script.name} {' '.join(args)} failed:\n{result.stderr}\n{result.stdout}")
    return result


class ProgramExtensionFollowupTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def _make_shipped_program(self, *, pending: bool = False) -> tuple[Path, Path, str, str]:
        """Create a shipped external-landing program with a merged landing, published tag, and deleted remote branch."""
        from scripts import integration
        from tests.test_archive_milestone import ArchiveMilestoneTests

        case = ArchiveMilestoneTests()
        repo = self.root / "repo"
        remote = self.root / "origin.git"
        repo.mkdir()
        case.make_publishable_bound_repo(repo, remote)
        case.enable_external_landing_integration(repo)
        project = repo / ".project"
        (project / "CHARTER.md").write_text(CHARTER_TEMPLATE, encoding="utf-8")
        (project / "SYNTHESIS.md").write_text(
            "# Synthesis\n\n## Decisions\n- Use stdlib\n", encoding="utf-8"
        )
        (project / "LESSONS.md").write_text("# Lessons\n- Keep archives immutable\n", encoding="utf-8")
        roadmap_active = "# Roadmap — demo\n\n## Milestones\n\n" + _roadmap_entry(
            1,
            "demo",
            status="active",
            archive="null",
            integrated="null",
        )
        if pending:
            roadmap_active += _roadmap_entry(2, "later", depends="[M001]")
        (project / "ROADMAP.md").write_text(roadmap_active, encoding="utf-8")
        run_git(repo, "add", ".project")
        run_git(repo, "commit", "-q", "-m", "program: record charter, synthesis, and active roadmap")
        case.restamp_final_review(repo)
        archive = case.prepare_archive(repo)
        self.assertEqual(case.render_manifest(repo).returncode, 0)
        self.assertEqual(case.preflight(repo).returncode, 0)
        reviewed_head = run_git(repo, "rev-parse", "HEAD").stdout.strip()
        pipeline_state.record_shipment(
            repo,
            ".project/archive/001-demo",
            "archive preflight passed; shipment recorded" if pending else
            "archive preflight passed; shipment recorded; program complete",
        )
        run_git(repo, "add", ".project")
        ship = run_git(
            repo,
            "commit",
            "-q",
            "-m",
            pipeline_git.ship_subject(archive.name),
            "-m",
            pipeline_git.ship_commit_body(archive.relative_to(repo).as_posix(), reviewed_head),
        )
        self.assertEqual(ship.returncode, 0, ship.stderr)
        ship_sha = run_git(repo, "rev-parse", "HEAD").stdout.strip()

        run_git(repo, "push", "-q", "origin", "gsd-path/M001")
        merger = self.root / "merger"
        run_git(self.root, "clone", "-q", str(remote), str(merger))
        run_git(merger, "config", "user.name", "Merger")
        run_git(merger, "config", "user.email", "merger@example.com")
        run_git(
            merger,
            "merge",
            "--no-ff",
            "-q",
            "origin/gsd-path/M001",
            "-m",
            pipeline_git.integrate_subject("001-demo", "main"),
            "-m",
            pipeline_git.integrate_commit_body(".project/archive/001-demo", ship_sha, "main", "gsd-path/M001"),
        )
        landing_sha = run_git(merger, "rev-parse", "HEAD").stdout.strip()
        run_git(merger, "push", "-q", "origin", "main")
        run_git(merger, "push", "-q", "origin", "--delete", "gsd-path/M001")

        tag_body = integration.external_landing_tag_message("001-demo", ship_sha, landing_sha)
        run_git(repo, "fetch", "-q", "origin")
        run_git(repo, "tag", "-a", "milestone/001-demo", landing_sha, "-m", tag_body)
        run_git(repo, "push", "-q", "origin", "refs/tags/milestone/001-demo")
        return repo, remote, ship_sha, landing_sha

    def test_program_extension_blocks_until_integration_is_verified(self) -> None:
        from tests.test_archive_milestone import ArchiveMilestoneTests

        case = ArchiveMilestoneTests()
        repo = self.root / "unmerged"
        remote = self.root / "unmerged-origin.git"
        repo.mkdir()
        case.make_publishable_bound_repo(repo, remote)
        case.enable_pull_request_integration(repo)
        project = repo / ".project"
        (project / "CHARTER.md").write_text(CHARTER_TEMPLATE, encoding="utf-8")
        (project / "ROADMAP.md").write_text(
            "# Roadmap — demo\n\n## Milestones\n\n"
            + _roadmap_entry(1, "demo", status="active", archive="null"),
            encoding="utf-8",
        )
        run_git(repo, "add", ".project")
        run_git(repo, "commit", "-q", "-m", "program: setup")
        case.restamp_final_review(repo)
        archive = case.prepare_archive(repo)
        self.assertEqual(case.render_manifest(repo).returncode, 0)
        self.assertEqual(case.preflight(repo).returncode, 0)
        reviewed_head = run_git(repo, "rev-parse", "HEAD").stdout.strip()
        pipeline_state.record_shipment(
            repo,
            ".project/archive/001-demo",
            "archive preflight passed; shipment recorded; program complete",
        )
        run_git(repo, "add", ".project")
        run_git(
            repo,
            "commit",
            "-q",
            "-m",
            pipeline_git.ship_subject(archive.name),
            "-m",
            pipeline_git.ship_commit_body(archive.relative_to(repo).as_posix(), reviewed_head),
        )

        before = json.loads(_run_py(PIPELINE_STATE, "program-extension", "--repo", str(repo)).stdout)
        self.assertTrue(before["roadmap_terminal"])
        self.assertFalse(before["integrated"])
        self.assertFalse(before["extendable"])
        self.assertTrue(before.get("reason"))

    def test_verified_intermediate_shipment_explains_pending_work(self):
        from scripts import factory_status

        repo, _, ship, landing = self._make_shipped_program(pending=True)
        command = json.loads(_run_py(PIPELINE_STATE, "program-extension", "--repo", str(repo)).stdout)
        factory = factory_status.snapshot(repo)["factory_snapshot"]["program_extension"]
        for result in (command, factory):
            self.assertTrue(result["integrated"])
            self.assertEqual((result["ship"], result["landing"]), (ship, landing))
            self.assertFalse(result["extendable"])
            self.assertIn("non-terminal", result["reason"])

    def test_end_to_end_extension_with_charter_corrections_and_landing_backfill(self) -> None:
        repo, _, ship_sha, landing_sha = self._make_shipped_program()

        # 1. program-extension reports verified integration, next branch, and proof.
        ext = json.loads(_run_py(PIPELINE_STATE, "program-extension", "--repo", str(repo)).stdout)
        self.assertTrue(ext["roadmap_terminal"])
        self.assertTrue(ext["integrated"])
        self.assertTrue(ext["extendable"])
        self.assertEqual(ext["next_id"], "M002")
        self.assertEqual(ext["next_branch"], "gsd-path/M002")
        self.assertEqual(ext["ship"], ship_sha)
        self.assertEqual(ext["landing"], landing_sha)
        self.assertEqual(ext["mode"], "external-landing")

        # 2. bind-next onto gsd-path/M002 with --allow-missing-previous.
        bound = json.loads(
            _run_py(
                PIPELINE_GIT,
                "bind-next",
                "--repo",
                str(repo),
                "--branch",
                ext["next_branch"],
                "--previous-branch",
                "gsd-path/M001",
                "--ship",
                ship_sha,
                "--remote-default",
                "origin/main",
                "--base",
                ext["base"],
                "--landing",
                landing_sha,
                "--allow-missing-previous",
            ).stdout
        )
        self.assertEqual(bound["branch"], "gsd-path/M002")
        base_head = run_git(repo, "rev-parse", "HEAD").stdout.strip()
        self.assertEqual(base_head, ext["base"])

        # 3. shipped/done -> inspect/active -> inspect/done (milestone: null).
        _run_py(
            PIPELINE_STATE,
            "transition",
            "--repo",
            str(repo),
            "--expect-phase",
            "shipped",
            "--expect-status",
            "done",
            "--expect-milestone",
            "demo",
            "--expect-branch",
            "gsd-path/M001",
            "--expect-archive",
            ".project/archive/001-demo",
            "--set-phase",
            "inspect",
            "--set-status",
            "active",
            "--set-milestone",
            "null",
            "--set-branch",
            "gsd-path/M002",
            "--set-archive",
            "null",
            "--event",
            f"program extension started on gsd-path/M002 from base {ext['base']} landing {landing_sha}",
        )
        research = repo / ".project" / "research"
        research.mkdir(parents=True, exist_ok=True)
        (research / "evidence-codebase.md").write_text("# Codebase Evidence\n\n## Map\n- app\n", encoding="utf-8")
        (research / "DOCS-AUDIT.md").write_text("# Docs Audit\n\nAudited HEAD: " + base_head + "\n", encoding="utf-8")
        _run_py(
            PIPELINE_STATE,
            "transition",
            "--repo",
            str(repo),
            "--expect-phase",
            "inspect",
            "--expect-status",
            "active",
            "--expect-milestone",
            "null",
            "--expect-branch",
            "gsd-path/M002",
            "--expect-archive",
            "null",
            "--set-phase",
            "inspect",
            "--set-status",
            "done",
            "--event",
            "inspection artifacts passed",
        )

        # 4. Route enters define in program-extension mode.
        routed = json.loads(_run_py(PIPELINE_STATE, "route", "--repo", str(repo)).stdout)
        self.assertEqual((routed["route"]["action"], routed["route"]["phase"], routed["route"]["mode"]),
                         ("run-phase", "define", "program-extension"))
        _run_py(
            PIPELINE_STATE,
            "transition",
            "--repo",
            str(repo),
            "--expect-phase",
            "inspect",
            "--expect-status",
            "done",
            "--expect-milestone",
            "null",
            "--expect-branch",
            "gsd-path/M002",
            "--expect-archive",
            "null",
            "--set-phase",
            "define",
            "--set-status",
            "active",
            "--event",
            "definition started",
        )
        routed_define = json.loads(_run_py(PIPELINE_STATE, "route", "--repo", str(repo)).stdout)
        self.assertEqual((routed_define["route"]["phase"], routed_define["route"]["mode"]),
                         ("define", "program-extension"))

        ref = "refs/remotes/origin/" + pipeline_state.load_state(repo)[0].default_branch
        run_git(repo, "update-ref", "-d", ref)
        with self.assertRaisesRegex(pipeline_state.PipelineStateError, "fetched default branch"):
            pipeline_state.transition_state(
                repo, pipeline_state.load_state(repo)[0].json(), {"phase": "roadmap"},
                "program extension roadmap started",
            )
        self.assertEqual(pipeline_state.load_state(repo)[0].phase, "define")
        run_git(repo, "update-ref", ref, base_head)
        extra = repo / ".project/archive/004-unapproved/MANIFEST.md"
        extra.parent.mkdir()
        extra.write_bytes(b"unapproved\n")
        with self.assertRaisesRegex(pipeline_state.PipelineStateError, "landed"):
            pipeline_state.transition_state(
                repo, pipeline_state.load_state(repo)[0].json(), {"phase": "roadmap"},
                "program extension roadmap started",
            )
        extra.unlink()
        extra.parent.rmdir()

        # 5. Illegal CHARTER.md edit outside ## Corrections is refused by charter-correction, transition, and propose.
        charter = repo / ".project" / "CHARTER.md"
        for required in (charter, repo / ".project/ROADMAP.md"):
            with self.subTest(missing=required.name):
                saved = required.read_bytes()
                required.unlink()
                try:
                    self.assertEqual(pipeline_state.route_state(repo)["route"]["mode"], "program-extension")
                    state = pipeline_state.load_state(repo)[0]
                    with self.assertRaisesRegex(pipeline_state.PipelineStateError, required.name):
                        pipeline_state.transition_state(
                            repo, state.json(), {"phase": "roadmap"}, "program extension roadmap started")
                    self.assertEqual(pipeline_state.load_state(repo)[0].phase, "define")
                finally:
                    required.write_bytes(saved)
        roadmap_path = repo / ".project/ROADMAP.md"
        original_map = roadmap_path.read_bytes()
        roadmap_path.write_bytes(b"# Roadmap\n")
        with self.assertRaisesRegex(pipeline_state.PipelineStateError, "ROADMAP.md"):
            pipeline_state.transition_state(
                repo, pipeline_state.load_state(repo)[0].json(), {"phase": "roadmap"},
                "program extension roadmap started",
            )
        roadmap_path.write_bytes(original_map)
        brief = self.root / "brief.md"
        brief.write_text(
            _roadmap_entry(2, "saved-search", depends="[M001]", status="pending")
            + "\n"
            + _roadmap_entry(3, "csv-export", depends="[M002]", status="pending"),
            encoding="utf-8",
        )
        charter.write_text(CHARTER_TEMPLATE.replace("Telemetry — owner veto", "Allowed now"), encoding="utf-8")
        run_git(repo, "add", ".project/CHARTER.md")
        run_git(repo, "commit", "-qm", "draft: change approved charter", "--", ".project/CHARTER.md")
        bad_check = _run_py(CHECK_HANDOFFS, "charter-correction", "--repo", str(repo), check=False)
        self.assertNotEqual(bad_check.returncode, 0)
        self.assertIn("outside ## Corrections is immutable", bad_check.stderr)
        with self.assertRaisesRegex(pipeline_state.PipelineStateError, "charter correction"):
            pipeline_state.transition_state(
                repo, pipeline_state.load_state(repo)[0].json(), {"phase": "roadmap"},
                "program extension roadmap started",
            )
        bad_propose = _run_py(
            PIPELINE_STATE, "program", "propose", "--repo", str(repo), "--brief", str(brief),
            "--landing", landing_sha, check=False,
        )
        self.assertNotEqual(bad_propose.returncode, 0)
        self.assertIn("landed", bad_propose.stderr)

        run_git(repo, "reset", "--soft", base_head)
        run_git(repo, "restore", "--staged", ".project/CHARTER.md")

        # 6. Fabricated non-ancestor landing SHA is refused.
        charter.write_text(
            CHARTER_TEMPLATE + '- 2026-12-30: "Extend program with saved search and CSV export."\n',
            encoding="utf-8",
        )
        good_check = json.loads(_run_py(CHECK_HANDOFFS, "charter-correction", "--repo", str(repo)).stdout)
        self.assertEqual(good_check, {"phase": "charter-correction", "changed": True, "added": 1})
        bad_landing = _run_py(
            PIPELINE_STATE, "program", "propose", "--repo", str(repo), "--brief", str(brief),
            "--landing", "f" * 40, check=False,
        )
        self.assertNotEqual(bad_landing.returncode, 0)
        self.assertIn("ancestor", bad_landing.stderr)

        # 7. Valid propose with --landing backfills Integrated on M001 and enters roadmap/active (mode: extension).
        proposed = json.loads(
            _run_py(
                PIPELINE_STATE,
                "program",
                "propose",
                "--repo",
                str(repo),
                "--brief",
                str(brief),
                "--landing",
                landing_sha,
            ).stdout
        )
        self.assertEqual(proposed["status"], "awaiting-approval")
        self.assertEqual(proposed["milestones"], ["M002", "M003"])
        routed_roadmap = json.loads(_run_py(PIPELINE_STATE, "route", "--repo", str(repo)).stdout)
        self.assertEqual((routed_roadmap["route"]["phase"], routed_roadmap["route"]["mode"]),
                         ("roadmap", "extension"))

        # 8. Approval activates M002, preserves M003 pending, commits charter correction + backfilled Integrated.
        approved = json.loads(
            _run_py(
                PIPELINE_STATE,
                "approve",
                "--repo",
                str(repo),
                "--kind",
                "roadmap",
                "--milestone",
                "saved-search",
                "--expected-head",
                base_head,
            ).stdout
        )
        self.assertEqual(approved["status"], "approved")
        self.assertEqual(approved["state"]["phase"], "roadmap")
        self.assertEqual(approved["state"]["status"], "done")
        self.assertEqual(approved["state"]["milestone"], "saved-search")
        self.assertEqual(run_git(repo, "status", "--porcelain").stdout, "")

        roadmap_text = (repo / ".project" / "ROADMAP.md").read_text(encoding="utf-8")
        self.assertIn(f"Integrated: {landing_sha}", roadmap_text)
        self.assertEqual(roadmap_text.count("Status: shipped"), 1)
        self.assertEqual(roadmap_text.count("Status: active"), 1)
        self.assertEqual(roadmap_text.count("Status: pending"), 1)
        self.assertIn("Extend program with saved search and CSV export.", charter.read_text(encoding="utf-8"))

        # 9. Normal milestone routing resumes: roadmap/done -> define (milestone).
        after_route = json.loads(_run_py(PIPELINE_STATE, "route", "--repo", str(repo)).stdout)
        self.assertEqual((after_route["route"]["phase"], after_route["route"]["mode"]), ("define", "milestone"))

    def test_charter_correction_validator_edge_cases(self) -> None:
        repo = self.root / "charter-edges"
        repo.mkdir()
        run_git(repo, "init", "-b", "gsd-path/M002")
        run_git(repo, "config", "user.name", "Test")
        run_git(repo, "config", "user.email", "test@example.com")
        project = repo / ".project"
        project.mkdir()
        legacy_charter = "# Charter — demo\n\n## Vision\n\nCore app.\n"
        (project / "CHARTER.md").write_bytes(legacy_charter.encode("utf-8"))
        run_git(repo, "add", ".project/CHARTER.md")
        run_git(repo, "commit", "-q", "-m", "fixture: legacy charter without corrections section")

        self.assertEqual(
            check_handoffs.validate_charter_correction(repo),
            {"phase": "charter-correction", "changed": False, "added": 0},
        )

        # Adding ## Corrections to a legacy charter succeeds.
        charter = project / "CHARTER.md"
        committed = (legacy_charter + '\n## Corrections\n\n- 2026-12-30: "Add export feature"\n').encode("utf-8")
        charter.write_bytes(committed)
        self.assertEqual(
            check_handoffs.validate_charter_correction(repo),
            {"phase": "charter-correction", "changed": True, "added": 1},
        )
        run_git(repo, "add", ".project/CHARTER.md")
        run_git(repo, "commit", "-q", "-m", "fixture: charter with first correction")

        charter.write_bytes(committed.rstrip(b"\r\n") + b"\r")
        with self.assertRaisesRegex(check_handoffs.HandoffError, "carriage return"):
            check_handoffs.validate_charter_correction(repo)
        checkout = committed.replace(b"\n", b"\r\n")
        charter.write_bytes(checkout)
        self.assertFalse(check_handoffs.validate_charter_correction(repo)["changed"])
        self.assertEqual(charter.read_bytes(), checkout)

        for amendment in (
            b"- `<date>`\n",
            b"  except for exports\n- New ruling\n",
            b"- New ruling\n  ## Extra\n",
            b"- \n- New ruling\n",
            b"- New ruling\n- <!-- TODO -->\n",
        ):
            with self.subTest(amendment=amendment):
                charter.write_bytes(committed + amendment)
                with self.assertRaises(check_handoffs.HandoffError):
                    check_handoffs.validate_charter_correction(repo)
        charter.write_bytes(committed + b"- Allow export\n  for owners only.\n- Keep the audit log.\n")
        self.assertEqual(check_handoffs.validate_charter_correction(repo)["added"], 2)

        # Editing an earlier correction fails.
        (project / "CHARTER.md").write_text(
            legacy_charter + '\n## Corrections\n\n- 2026-12-30: "Edited earlier ruling"\n',
            encoding="utf-8",
        )
        with self.assertRaisesRegex(check_handoffs.HandoffError, "append-only"):
            check_handoffs.validate_charter_correction(repo)

        # Placeholder inside a new correction fails.
        (project / "CHARTER.md").write_text(
            legacy_charter
            + '\n## Corrections\n\n- 2026-12-30: "Add export feature"\n'
            + '- <date>: "placeholder"\n',
            encoding="utf-8",
        )
        with self.assertRaisesRegex(check_handoffs.HandoffError, "placeholder"):
            check_handoffs.validate_charter_correction(repo)

        # Adding a new top-level section under ## Corrections fails.
        (project / "CHARTER.md").write_text(
            legacy_charter
            + '\n## Corrections\n\n- 2026-12-30: "Add export feature"\n\n## Extra\n- Nope\n',
            encoding="utf-8",
        )
        with self.assertRaisesRegex(check_handoffs.HandoffError, "top-level sections"):
            check_handoffs.validate_charter_correction(repo)

        # Lone CR fails.
        (project / "CHARTER.md").write_bytes(
            (legacy_charter + '\n## Corrections\n\n- 2026-12-30: "Add export feature"\n').encode("utf-8")
            + b'- 2026-12-30: "CR"\r\n'.replace(b"\r\n", b"\r")
        )
        with self.assertRaisesRegex(check_handoffs.HandoffError, "carriage return"):
            check_handoffs.validate_charter_correction(repo)

    def test_program_extension_next_number_respects_higher_archive_prefix(self) -> None:
        repo, _, _, _ = self._make_shipped_program()
        higher = repo / ".project" / "archive" / "004-legacy"
        higher.mkdir(parents=True)
        (higher / "manifest.md").write_text("# Manifest\n", encoding="utf-8")
        ext = json.loads(_run_py(PIPELINE_STATE, "program-extension", "--repo", str(repo)).stdout)
        self.assertTrue(ext["roadmap_terminal"])
        self.assertEqual(ext["next_id"], "M005")
        self.assertEqual(ext["next_branch"], "gsd-path/M005")


if __name__ == "__main__":
    unittest.main()
