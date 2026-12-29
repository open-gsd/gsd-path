"""Behavioral proof for returning a blocked build to its contract owner."""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.test_pipeline_state import state_text
from tests.test_task_briefs import PLAN_WAVE, TASK_TEMPLATE, git


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "pipeline_state.py"


class RecoveryHandoffTests(unittest.TestCase):
    def test_closed_recovery_survives_verified_rebase_handoff(self):
        from scripts import integration, pipeline_git
        from tests.test_archive_milestone import ArchiveMilestoneTests

        fixture = ArchiveMilestoneTests()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo = root / "primary"
            repo.mkdir()
            fixture.make_publishable_bound_repo(repo, root / "origin.git")
            fixture.enable_pull_request_integration(repo)
            path = repo / ".project/STATE.md"
            shipping = path.read_text(encoding="utf-8")
            blocked = shipping.replace("phase: ship\n", "phase: build\n").replace(
                "status: active\n", "status: blocked\n")
            path.write_bytes(blocked.encode())
            git(repo, "add", ".project/STATE.md")
            git(repo, "commit", "-qm", "build: checkpoint blocked build")
            base = git(repo, "rev-parse", "HEAD")
            marker = json.dumps({"branch": "gsd-path/M001", "base": base, "kind": "plan"})
            path.write_bytes((shipping.rstrip() + f"\n- 2026-01-01 — plan — build recovery: {marker}"
                              "\n- 2026-01-02 — build — build started\n").encode())
            fixture.restamp_final_review(repo)
            _, ship = fixture.ship_canonical_bound(repo)
            git(repo, "push", "-q", "origin", "gsd-path/M001")
            landing = fixture.rebase_merge(repo, ship, moved=True)
            pull = fixture.merged_pull_request(ship, landing)
            with mock.patch.object(integration, "github_repository", return_value="open-gsd/demo"), \
                    mock.patch.object(integration, "run_command", side_effect=fixture.github_api([pull])):
                result = integration.integrate(repo, "demo")
            pipeline_git.bind_next_milestone_branch(
                repo, "gsd-path/M002", "gsd-path/M001", ship, "origin/main", landing, landing,
                allow_remote_absent=True)

            def transition():
                return fixture.run_command(
                    sys.executable, "-B", str(SCRIPT), "transition", "--repo", str(repo),
                    "--expect-phase", "shipped", "--expect-status", "done",
                    "--expect-branch", "gsd-path/M001", "--expect-archive", result["archive"],
                    "--expect-milestone", "demo", "--set-phase", "inspect", "--set-status", "active",
                    "--set-branch", "gsd-path/M002", "--set-archive", "null",
                    "--set-milestone", "null", "--event", "bound M002", cwd=repo)

            original = path.read_bytes()
            for changed in (
                original.replace(base.encode(), b"0" * 40),
                original.replace(base.encode(), ship.encode()),
                original.replace(b'"branch": "gsd-path/M001"', b'"branch": "gsd-path/M009"'),
                original.replace(b"build started", b"still active"),
                original.replace(b'"kind": "plan"', b'"kind": "define"'),
            ):
                self.assertNotEqual(changed, original)
                path.write_bytes(changed)
                self.assertNotEqual(transition().returncode, 0)
                self.assertEqual(path.read_bytes(), changed)
            path.write_bytes(original)
            journal = repo / ".git/gsd-path-bind-next/M002.json"
            transaction = journal.read_bytes()
            for field, value in (("ship", base), ("stage", "switched"), ("landing", ship)):
                journal.write_text(json.dumps({**json.loads(transaction), field: value}), encoding="utf-8")
                self.assertNotEqual(transition().returncode, 0)
            journal.write_bytes(transaction)
            git(repo, "commit", "--allow-empty", "-qm", "foreign commit")
            self.assertIn("journal base", transition().stderr)
            foreign = git(repo, "rev-parse", "HEAD")
            journal.write_text(json.dumps({**json.loads(transaction), "base": foreign}), encoding="utf-8")
            self.assertNotEqual(transition().returncode, 0)
            journal.write_bytes(transaction)
            git(repo, "reset", "--soft", landing)
            moved = transition()
            self.assertEqual(moved.returncode, 0, moved.stderr)


class BuildReentryTests(unittest.TestCase):
    def test_router_bundle_complete_recovery(self):
        bundled = SCRIPT.parent.parent / "skills/gsd-path/scripts/pipeline_state.py"
        with mock.patch(__name__ + ".SCRIPT", bundled):
            self.test_plan_repair_reapproves_and_returns_to_build()

    def exercise_project_runtime(self, names):
        with tempfile.TemporaryDirectory() as tmp:
            runtime = Path(tmp)
            for name in names:
                shutil.copyfile(SCRIPT.parent / name, runtime / name)
            with mock.patch(__name__ + ".SCRIPT", runtime / "pipeline_state.py"):
                self.test_plan_repair_reapproves_and_returns_to_build()

    def test_python_project_runtime_complete_recovery(self):
        from scripts import install
        self.exercise_project_runtime(install.PROJECT_RUNTIME_SCRIPTS)

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.repo = Path(temporary.name)
        git(self.repo, "init", "-b", "gsd-path/M001")
        git(self.repo, "config", "user.email", "test@example.test")
        git(self.repo, "config", "user.name", "Test")
        self.project = self.repo / ".project"
        for directory in ("plan", "tasks", "intent", "review"):
            (self.project / directory).mkdir(parents=True)
        (self.project / "STATE.md").write_bytes(state_text(
            phase="build", status="blocked", milestone="demo", branch="gsd-path/M001",
        ).encode("utf-8"))
        (self.project / "intent/INTENT.md").write_bytes(
            "# Intent\n\nLane: quick\n\n## Success criteria\n\n- SC1: The demo behavior holds.\n".encode("utf-8")
        )
        (self.project / "plan/PLAN.md").write_bytes(PLAN_WAVE.format(title="demo").encode("utf-8"))
        self.task = self.project / "tasks/T001-demo.md"
        self.task.write_bytes(TASK_TEMPLATE.format(
            task_id="T001", files_block="  - app.py", context="Repair the demo.",
            approach="Keep the public interface.", contract="- None", verify="python3 app.py",
        ).encode("utf-8"))
        (self.repo / "app.py").write_bytes("print('demo')\n".encode("utf-8"))
        (self.project / "review/PLAN-PANEL.md").write_bytes("Old plan approval evidence\n".encode("utf-8"))
        self.base = self.commit()

    def commit(self):
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-m", "build: checkpoint blocked build")
        return git(self.repo, "rev-parse", "HEAD")

    def cli(self, *args, success=True):
        result = subprocess.run([
            sys.executable, "-B", str(SCRIPT), *args, "--repo", str(self.repo),
        ], capture_output=True, encoding="utf-8", errors="replace")
        if success:
            self.assertEqual(result.returncode, 0, result.stderr)
            return json.loads(result.stdout)
        self.assertNotEqual(result.returncode, 0)
        return result.stderr

    def move(self, phase, status, event, success=True):
        current = self.cli("validate")["state"]
        return self.cli(
            "transition", "--expect-phase", current["phase"], "--expect-status", current["status"],
            "--expect-branch", current["branch"], "--expect-archive", "null",
            "--set-phase", phase, "--set-status", status, "--event", event, success=success,
        )

    def reopen(self, phase):
        event = "build intent corrections requested" if phase == "define" else "build plan repair requested"
        return self.move(phase, "active", event)

    def test_plan_repair_reapproves_and_returns_to_build(self):
        from scripts import build_state, dispatch_driver
        old_records = dispatch_driver.records_root(self.repo)
        old_attempt = old_records / "review_wave_1_cycle_1/attempt-1/state.json"
        old_attempt.parent.mkdir(parents=True)
        old_attempt.write_bytes(json.dumps({"outcome": "collected"}).encode("utf-8"))
        self.reopen("plan")
        prepared = self.cli("prepare-build-recovery")
        backup = Path(prepared["path"])
        self.assertEqual((backup / "PLAN-PANEL.md").read_text(encoding="utf-8"), "Old plan approval evidence\n")
        self.assertFalse((self.project / "review/PLAN-PANEL.md").exists())
        self.cli("prepare-build-recovery")
        self.assertEqual(self.cli("route")["route"]["mode"], "build-repair")
        self.assertNotEqual(dispatch_driver.records_root(self.repo), old_records)
        replacement = self.project / "tasks/T001-repaired.md"
        replacement.write_bytes(self.task.read_text(encoding="utf-8").encode("utf-8"))
        self.task.unlink()
        approved = self.cli("approve", "--kind", "plan", "--expected-head", self.base)
        self.assertEqual(approved["state"]["status"], "done")
        self.assertEqual(self.cli("route")["route"]["phase"], "build")
        self.move("build", "active", "build started")
        self.assertNotEqual(dispatch_driver.records_root(self.repo), old_records)
        self.assertFalse(list(dispatch_driver.records_root(self.repo).rglob("state.json")))
        ready = build_state.ready(str(self.repo))
        self.assertEqual([task["id"] for task in ready["ready"]], ["T001"])
        self.assertFalse(self.task.exists())

    def test_intent_correction_reapproves_before_build(self):
        self.reopen("define")
        self.cli("prepare-build-recovery")
        self.assertEqual(self.cli("route")["route"]["mode"], "corrections")
        intent = self.project / "intent/INTENT.md"
        intent.write_bytes((intent.read_text(encoding="utf-8") + "\n## Corrections\n\nUser: change the demo output.\n").encode("utf-8"))
        self.move("define", "done", "milestone intent approved")
        self.assertEqual(self.cli("route")["route"]["mode"], "build-repair")
        self.move("plan", "active", "planning started")
        failure = self.move("build", "active", "build started", success=False)
        self.assertIn("illegal state transition", failure)
        self.cli("approve", "--kind", "plan", "--expected-head", self.base)
        self.move("build", "active", "build started")
        self.assertIn("User: change the demo output.", intent.read_text(encoding="utf-8"))

    def test_recovery_keeps_integration_locked(self):
        self.reopen("define")
        failure = self.cli("configure-integration", "--scope", "milestone", "--mode", "pull-request", success=False)
        self.assertIn("integration mode is locked", failure)

    def test_active_task_blocks_recovery_without_changes(self):
        self.task.write_bytes(self.task.read_text(encoding="utf-8").replace("status: pending", "status: in-progress").encode("utf-8"))
        self.commit()
        original = (self.project / "STATE.md").read_bytes()
        failure = self.move("plan", "active", "build plan repair requested", success=False)
        self.assertIn("settle task ownership", failure)
        self.assertEqual((self.project / "STATE.md").read_bytes(), original)

    def test_plan_only_repair_cannot_change_intent_or_defer_approval(self):
        self.reopen("plan")
        self.cli("prepare-build-recovery")
        failure = self.cli("approve", "--kind", "plan", "--patch", success=False)
        self.assertIn("recovery requires a plan checkpoint", failure)
        intent = self.project / "intent/INTENT.md"
        intent.write_bytes((intent.read_text(encoding="utf-8") + "Changed requirements\n").encode("utf-8"))
        failure = self.cli("approve", "--kind", "plan", "--expected-head", self.base, success=False)
        self.assertIn("cannot change approved intent", failure)
        self.assertEqual(self.cli("validate")["state"]["status"], "active")

    def test_reapproval_reuses_only_reviews_of_unchanged_contracts(self):
        review = self.project / "review/wave-1.cycle1.md"
        review.write_bytes("Previously recorded wave evidence\n".encode("utf-8"))
        self.base = self.commit()
        self.reopen("plan")
        self.cli("prepare-build-recovery")
        self.assertFalse(review.exists())
        self.cli("approve", "--kind", "plan", "--expected-head", self.base)
        self.assertEqual(review.read_text(encoding="utf-8"), "Previously recorded wave evidence\n")

    def test_reapproval_restores_a_partial_copy_of_unchanged_evidence(self):
        review = self.project / "review/wave-1.cycle1.md"
        review.write_bytes("Previously recorded wave evidence\n".encode("utf-8"))
        self.base = self.commit()
        self.reopen("plan")
        self.cli("prepare-build-recovery")
        review.write_bytes("Previously".encode("utf-8"))
        self.cli("approve", "--kind", "plan", "--expected-head", self.base)
        self.assertEqual(review.read_text(encoding="utf-8"), "Previously recorded wave evidence\n")

    def test_changed_contract_cannot_reuse_a_previous_review(self):
        review = self.project / "review/wave-1.cycle1.md"
        review.write_bytes("Previously recorded wave evidence\n".encode("utf-8"))
        self.base = self.commit()
        self.reopen("plan")
        self.cli("prepare-build-recovery")
        self.task.write_bytes(self.task.read_text(encoding="utf-8").replace("demo behavior holds", "new behavior holds").encode("utf-8"))
        review.write_bytes("Previously recorded wave evidence\n".encode("utf-8"))
        failure = self.cli("approve", "--kind", "plan", "--expected-head", self.base, success=False)
        self.assertIn("changed wave must be reviewed after build resumes", failure)

    def reviewed_plan_recovery(self, skeptics="off", cap="- max_review_cycles: 3\n", panel="- review_panel: off\n"):
        """Commit a reviewed wave under a plan with Config and Dependency notes, then open a plan repair."""
        plan = self.project / "plan/PLAN.md"
        plan.write_bytes((
            "# Plan — demo\n\n## Config\n\n" + cap + "- wave_budget: none\n"
            + panel + (f"- finding_skeptics: {skeptics}\n" if skeptics else "") + "\n"
            "## Wave 1 — Deliver the module\n\nGoal: Deliver the module\nReview depth: full\n\n"
            "## Dependency notes\n\nNone.\n"
        ).encode("utf-8"))
        review = self.project / "review/wave-1.cycle1.md"
        review.write_bytes("Previously recorded wave evidence\n".encode("utf-8"))
        self.base = self.commit()
        self.reopen("plan")
        self.cli("prepare-build-recovery")
        return plan, review

    def test_cap_and_dependency_note_edits_keep_wave_reviews(self):
        plan, review = self.reviewed_plan_recovery()
        text = plan.read_text(encoding="utf-8")
        plan.write_bytes(text.replace("max_review_cycles: 3", "max_review_cycles: 5")
                         .replace("wave_budget: none", "wave_budget: 2h")
                         .replace("None.\n", "T002 follows T001: it reads the module T001 writes.\n")
                         .encode("utf-8"))
        approved = self.cli("approve", "--kind", "plan", "--expected-head", self.base)
        self.assertEqual(review.read_text(encoding="utf-8"), "Previously recorded wave evidence\n")
        self.assertEqual(approved["recovery_reviews"], {"restored": [1], "review_again": []})

    def test_governing_config_edit_drops_wave_reviews_and_reports_them(self):
        plan, review = self.reviewed_plan_recovery()
        plan.write_bytes(plan.read_text(encoding="utf-8")
                         .replace("finding_skeptics: off", "finding_skeptics: on").encode("utf-8"))
        approved = self.cli("approve", "--kind", "plan", "--expected-head", self.base)
        self.assertFalse(review.exists())
        self.assertEqual(approved["recovery_reviews"], {
            "restored": [],
            "review_again": [{"wave": 1, "reason": "PLAN.md section `Config` changed"}],
        })

    def test_cap_edit_on_a_line_with_the_template_comment_keeps_wave_reviews(self):
        plan, review = self.reviewed_plan_recovery(cap=(
            "- max_review_cycles: 3   <!-- review→fix→re-review loops per wave\n"
            "                             before escalating -->\n"))
        plan.write_bytes(plan.read_text(encoding="utf-8")
                         .replace("max_review_cycles: 3", "max_review_cycles: 5").encode("utf-8"))
        approved = self.cli("approve", "--kind", "plan", "--expected-head", self.base)
        self.assertEqual(review.read_text(encoding="utf-8"), "Previously recorded wave evidence\n")
        self.assertEqual(approved["recovery_reviews"], {"restored": [1], "review_again": []})

    def test_comment_opened_on_a_cap_line_drops_wave_reviews(self):
        plan, review = self.reviewed_plan_recovery(skeptics="on")
        plan.write_bytes(plan.read_text(encoding="utf-8").replace(
            "- max_review_cycles: 3\n- wave_budget: none\n- review_panel: off\n- finding_skeptics: on\n",
            "- wave_budget: none <!--\n- review_panel: off\n- finding_skeptics: on\n- max_review_cycles: 3 -->\n",
        ).encode("utf-8"))
        approved = self.cli("approve", "--kind", "plan", "--expected-head", self.base)
        self.assertFalse(review.exists())
        self.assertEqual(approved["recovery_reviews"], {
            "restored": [],
            "review_again": [{"wave": 1, "reason": "PLAN.md section `Config` changed"}],
        })

    def test_review_panel_changed_inside_a_closed_comment_drops_wave_reviews(self):
        from scripts import review_panel
        plan, review = self.reviewed_plan_recovery()
        plan.write_bytes(plan.read_text(encoding="utf-8").replace(
            "- max_review_cycles: 3\n- wave_budget: none\n- review_panel: off\n",
            "- max_review_cycles: 3 <!--\n- review_panel: detected\n-->\n- wave_budget: none\n"
            "<!-- x -->- review_panel: off\n",
        ).encode("utf-8"))
        self.assertEqual(review_panel.extract_config_value(
            plan.read_text(encoding="utf-8"), review_panel.PLAN_LINE, "PLAN.md"), "detected")
        # The extractor still reads the commented value, so approval needs the
        # panel artifact that mode requires. The wave-review drop is the claim.
        (review.parent / "PLAN-PANEL.skipped.json").write_text(
            json.dumps(
                review_panel.resolve_panel({"mode": "detected", "families": ()}, ()),
                indent=2,
                sort_keys=True,
            )
            + "\n",
            encoding="utf-8",
        )
        approved = self.cli("approve", "--kind", "plan", "--expected-head", self.base)
        self.assertFalse(review.exists())
        self.assertEqual(approved["recovery_reviews"], {
            "restored": [],
            "review_again": [{"wave": 1, "reason": "PLAN.md `review_panel` setting changed"}],
        })

    def test_cap_value_that_closes_an_open_comment_drops_wave_reviews(self):
        from scripts import review_findings
        plan, review = self.reviewed_plan_recovery(skeptics=None, cap=(
            "<!--\n- max_review_cycles: 3>\n- finding_skeptics: on\n-->\n"))
        before = review_findings.parse_config(plan.read_text(encoding="utf-8"))
        plan.write_bytes(plan.read_text(encoding="utf-8")
                         .replace("max_review_cycles: 3>", "max_review_cycles: 3-->").encode("utf-8"))
        self.assertNotEqual(review_findings.parse_config(plan.read_text(encoding="utf-8")), before)
        approved = self.cli("approve", "--kind", "plan", "--expected-head", self.base)
        self.assertFalse(review.exists())
        self.assertEqual(approved["recovery_reviews"], {
            "restored": [],
            "review_again": [{"wave": 1, "reason": "PLAN.md section `Config` changed"}],
        })

    def test_cost_cap_edit_keeps_wave_reviews(self):
        plan, review = self.reviewed_plan_recovery()
        plan.write_bytes(plan.read_text(encoding="utf-8")
                         .replace("wave_budget: none", "wave_budget: $5/wave").encode("utf-8"))
        approved = self.cli("approve", "--kind", "plan", "--expected-head", self.base)
        self.assertEqual(review.read_text(encoding="utf-8"), "Previously recorded wave evidence\n")
        self.assertEqual(approved["recovery_reviews"], {"restored": [1], "review_again": []})

    def test_review_panel_line_added_in_dependency_notes_drops_wave_reviews(self):
        from scripts import review_panel
        plan, review = self.reviewed_plan_recovery(panel="")
        plan.write_bytes(plan.read_text(encoding="utf-8")
                         .replace("None.\n", "- review_panel: detected\n").encode("utf-8"))
        self.assertEqual(review_panel.extract_config_value(
            plan.read_text(encoding="utf-8"), review_panel.PLAN_LINE, "PLAN.md"), "detected")
        # The live setting now requires the same panel artifact archive already
        # requires. The wave-review drop is what this test is proving.
        receipt = review.parent / "PLAN-PANEL.skipped.json"
        receipt.write_text(
            json.dumps(
                review_panel.resolve_panel({"mode": "detected", "families": ()}, ()),
                indent=2,
                sort_keys=True,
            )
            + "\n",
            encoding="utf-8",
        )
        approved = self.cli("approve", "--kind", "plan", "--expected-head", self.base)
        self.assertFalse(review.exists())
        self.assertEqual(approved["recovery_reviews"], {
            "restored": [],
            "review_again": [{"wave": 1, "reason": "PLAN.md `review_panel` setting changed"}],
        })

    def assert_separator_in_a_cap_line_drops_wave_reviews(self, separator):
        plan, review = self.reviewed_plan_recovery(skeptics=None)
        plan.write_bytes(plan.read_text(encoding="utf-8").replace(
            "- wave_budget: none\n", f"- wave_budget: none{separator}- finding_skeptics: on\n",
        ).encode("utf-8"))
        approved = self.cli("approve", "--kind", "plan", "--expected-head", self.base)
        self.assertFalse(review.exists())
        self.assertEqual(approved["recovery_reviews"], {
            "restored": [],
            "review_again": [{"wave": 1, "reason": "PLAN.md section `Config` changed"}],
        })

    def test_form_feed_inside_a_cap_line_drops_wave_reviews(self):
        self.assert_separator_in_a_cap_line_drops_wave_reviews("\f")

    def test_line_separator_inside_a_cap_line_drops_wave_reviews(self):
        self.assert_separator_in_a_cap_line_drops_wave_reviews("\u2028")

    def test_interrupted_approval_reports_dropped_reviews_on_resume(self):
        from scripts import pipeline_state, state_checkpoint
        plan, review = self.reviewed_plan_recovery()
        plan.write_bytes(plan.read_text(encoding="utf-8")
                         .replace("finding_skeptics: off", "finding_skeptics: on").encode("utf-8"))
        with mock.patch.object(state_checkpoint, "isolation_checkpoint",
                               side_effect=pipeline_state.IsolationError("simulated interruption")):
            with self.assertRaisesRegex(pipeline_state.PipelineStateError, "simulated interruption"):
                state_checkpoint.checkpoint_approval(self.repo, "plan", self.base)
        resumed = self.cli("resume-checkpoint")
        self.assertEqual(resumed["status"], "approved")
        self.assertFalse(review.exists())
        self.assertEqual(resumed["recovery_reviews"], {
            "restored": [],
            "review_again": [{"wave": 1, "reason": "PLAN.md section `Config` changed"}],
        })

    def test_changed_task_reports_its_wave_for_review(self):
        _, review = self.reviewed_plan_recovery()
        self.task.write_bytes(self.task.read_text(encoding="utf-8")
                              .replace("Repair the demo.", "Repair the demo output.").encode("utf-8"))
        approved = self.cli("approve", "--kind", "plan", "--expected-head", self.base)
        self.assertFalse(review.exists())
        self.assertEqual(approved["recovery_reviews"], {
            "restored": [],
            "review_again": [{"wave": 1, "reason": "wave 1 task contracts changed"}],
        })

    def test_plan_repair_preserves_real_landed_task_and_proof(self):
        from scripts import isolation, build_state
        self.move("build", "active", "build resumed")
        base = self.commit()
        self.task.write_bytes(self.task.read_text(encoding="utf-8")
            .replace("status: pending", "status: in-progress")
            .replace("agent: null", "agent: builder")
            .replace("base: null", f"base: {base}")
            .replace("worktree: null", f"worktree: {self.repo}").encode("utf-8"))
        (self.repo / "app.py").write_bytes("print('implemented')\n".encode("utf-8"))
        landed = isolation.land(self.repo, self.repo, base, "T001", "Demo task T001",
                                ".project/tasks/T001-demo.md", ["app.py"])
        self.move("build", "blocked", "plan defect requires repair")
        self.base = self.commit()
        original = self.task.read_text(encoding="utf-8")
        self.reopen("plan")
        self.cli("prepare-build-recovery")
        self.task.write_bytes(original.replace("demo behavior holds", "changed behavior holds").encode("utf-8"))
        failure = self.cli("approve", "--kind", "plan", "--expected-head", self.base, success=False)
        self.assertIn("preserve landed task", failure)
        self.task.write_bytes(original.encode("utf-8"))
        self.cli("approve", "--kind", "plan", "--expected-head", self.base)
        self.move("build", "active", "build started")
        proof = build_state.reconcile(str(self.repo), task_id="T001")
        self.assertEqual(proof["classification"], "proven-landed")
        self.assertEqual(proof["history"]["candidates"][0]["commit"], landed["commit"])

    def test_recovery_rejects_a_changed_review_backup(self):
        self.reopen("plan")
        prepared = self.cli("prepare-build-recovery")
        (Path(prepared["path"]) / "PLAN-PANEL.md").write_bytes("Changed old evidence\n".encode("utf-8"))
        failure = self.cli("prepare-build-recovery", success=False)
        self.assertIn("review backup differs from the recovery base", failure)

    def test_recovery_backup_refusal_names_files_and_direction(self):
        self.reopen("plan")
        prepared = self.cli("prepare-build-recovery")
        backup = Path(prepared["path"])
        (backup / "PLAN-PANEL.md").unlink()
        (backup / "EXTRA.md").write_bytes(b"stray\n")
        failure = self.cli("prepare-build-recovery", success=False)
        self.assertIn("files at the recovery base missing from the review backup: PLAN-PANEL.md", failure)
        self.assertIn("files in the review backup that the recovery base does not have: EXTRA.md", failure)

    def test_recovery_cannot_change_milestone_identity(self):
        self.reopen("define")
        failure = self.cli(
            "transition", "--expect-phase", "define", "--expect-status", "active",
            "--expect-branch", "gsd-path/M001", "--expect-archive", "null",
            "--expect-milestone", "demo", "--set-status", "done", "--set-milestone", "different",
            "--event", "milestone intent approved", success=False,
        )
        self.assertIn("recovery must preserve milestone identity", failure)

    def unnamed_base(self):
        """Issue #374: a legacy define left the milestone unnamed at this checkpoint."""
        state = self.project / "STATE.md"
        state.write_bytes(state.read_bytes().replace(b"milestone: demo", b"milestone: null"))
        self.base = self.commit()

    def name_milestone(self, old, new):
        state = self.project / "STATE.md"
        state.write_bytes(state.read_bytes().replace(
            f"milestone: {old}".encode("utf-8"), f"milestone: {new}".encode("utf-8"),
        ))

    def close_plan_repair(self):
        self.reopen("plan")
        self.cli("prepare-build-recovery")
        self.cli("approve", "--kind", "plan", "--expected-head", self.base)
        self.move("build", "active", "build started")

    def blocked_after_repairs(self, *causes, kind="plan"):
        """Seed committed legacy records and the next blocked build, without a live dispatch."""
        log = self.project / "STATE.md"
        for index, cause in enumerate(causes):
            lines = []
            if index:
                marker = json.dumps(dict(branch="gsd-path/M001", base=self.base, kind=kind))
                lines += [f"{kind} — build recovery: {marker}", "plan — plan approved", "build — build started"]
            lines.append(f"build — build blocked: {cause}")
            with log.open("a", encoding="utf-8", newline="\n") as output:
                for line in lines:
                    output.write(f"- 2026-01-01 — {line}\n")
            self.base = self.commit()

    def test_planning_corrections_do_not_spend_build_repairs(self):
        self.rewrite_state(phase="plan", status="active")
        log = self.project / "STATE.md"
        for _ in range(4):
            base = self.commit()
            marker = json.dumps(dict(branch="gsd-path/M001", base=base, kind="define", source="plan"))
            with log.open("a", encoding="utf-8", newline="\n") as output:
                output.write(f"- 2026-01-01 — define — build recovery: {marker}\n")
                output.write("- 2026-01-01 — plan — planning started\n")
        with log.open("a", encoding="utf-8", newline="\n") as output:
            output.write("- 2026-01-01 — plan — plan approved\n")
        self.rewrite_state(phase="plan", status="done")
        self.move("build", "active", "build started")
        self.move("build", "blocked", "build blocked: wave 1: first blocker")
        self.commit()
        self.assertEqual(self.cli("route")["route"]["action"], "run-phase")
        self.reopen("plan")

    def test_define_laps_count_toward_four_repairs(self):
        self.blocked_after_repairs("a", "b", "c", "d", "e", kind="define")
        self.assertIn("four", self.cli("status")["handoff"]["router_next"])
        self.assertIn("four", self.move("define", "active", "build intent corrections requested", success=False))
        self.assertIn("four", self.move("plan", "active", "build plan repair requested", success=False))

    def test_repair_limit_ignores_new_wave_numbers(self):
        self.blocked_after_repairs("bad graph", "wave 2: bad graph", "wave 3: bad graph")
        self.assertIn("same fault", self.cli("status")["handoff"]["router_next"])
        self.assertIn("same fault", self.move("plan", "active", "build plan repair requested", success=False))

    def test_repair_limit_survives_later_reason_and_define(self):
        self.blocked_after_repairs(*(["wave 1: bad graph"] * 3))
        self.assertEqual(self.cli("route")["route"]["action"], "block")
        self.move("build", "blocked", "build blocked: wave 1: bad graph (again)")
        self.assertEqual(self.cli("route")["route"]["action"], "block")
        self.commit()
        self.assertIn("same fault", self.move("define", "active", "build intent corrections requested", success=False))
        self.assertIn("same fault", self.move("plan", "active", "build plan repair requested", success=False))
        self.assertIn("same fault", self.move("build", "active", "build started", success=False))

    def test_alternating_causes_hit_milestone_limit(self):
        self.blocked_after_repairs("one", "two", "one", "two", "another")
        self.assertIn("four", self.cli("status")["handoff"]["router_next"])
        self.assertIn("four", self.move("define", "active", "build intent corrections requested", success=False))
        self.assertIn("four", self.move("plan", "active", "build plan repair requested", success=False))

    def test_reworded_faults_and_four_fresh_repairs_after_answer(self):
        self.blocked_after_repairs("bad graph", "wrong dependencies", "cycle", "task order", "bad edge")
        self.assertIn("four", self.cli("status")["handoff"]["router_next"])
        ruling = 'Try once more with "T002" first.'
        with tempfile.TemporaryDirectory() as directory:
            reply = Path(directory) / "reply.txt"
            reply.write_bytes((ruling + "\r\n").encode("utf-8-sig"))
            args = ["renew-repair", "--expected-head", self.base, "--ruling-file", str(reply)]
            self.assertEqual(self.cli(*args)["status"], "transitioned")
        self.assertIn(ruling, self.cli("status")["handoff"]["outcome"])
        self.assertIn(ruling, (self.project / "STATE.md").read_text(encoding="utf-8"))
        # The authorized repair is the first of four since the answer.
        for index in range(4):
            if index:
                self.assertEqual(self.cli("route")["route"]["action"], "run-phase")
                self.reopen("plan")
            self.cli("prepare-build-recovery")
            self.cli("approve", "--kind", "plan", "--expected-head", git(self.repo, "rev-parse", "HEAD"))
            self.move("build", "active", "build started")
            self.move("build", "blocked", f"build blocked: wave {index + 1}: new reason {index}")
            self.base = self.commit()
        self.assertIn("four", self.cli("status")["handoff"]["router_next"])
        self.assertIn("four", self.move("plan", "active", "build plan repair requested", success=False))

    def test_third_repair_requires_a_person_across_processes(self):
        event = "build blocked: wave 1: dependency deadlock"
        # An older single-wave dispatch did not include the wave number.
        self.move("build", "blocked", "build blocked: dependency deadlock")
        self.base = self.commit()
        bases = []
        for _ in range(2):
            bases.append(self.base)
            self.close_plan_repair()
            self.move("build", "blocked", event)
            self.base = self.commit()
        self.assertEqual(self.cli("route")["route"]["action"], "block")
        status = self.cli("status")
        handoff = status["handoff"]["router_next"]
        for detail in ("wave 1", "dependency deadlock", "plan and tasks unchanged",
                       *(base[:12] for base in bases)):
            self.assertIn(detail, handoff)
        self.assertIn("renew-repair", self.move(
            "plan", "active", "build plan repair requested", success=False))
        self.assertIn("renew-repair", self.move("build", "active", "build started", success=False))
        self.assertIn("only by the recovery helper", self.move(
            "build", "blocked", "owner renewed plan repair: fake", success=False))
        blocked = status["git"]["head"]
        ruling = "Yes, try once more.  Keep T001's interface."
        args = ["renew-repair", "--expected-head", blocked]
        log = self.project / "STATE.md"
        original = log.read_bytes()
        self.assertIn("--ruling", self.cli(*args, success=False))
        self.assertIn("--expected-head", self.cli("renew-repair", "--ruling", ruling, success=False))
        for invalid in ("", "  ", "TBD", "<owner ruling>", "[placeholder]", "...", "yes\nbuild started",
                        "[insert actual reply here]", "{user approval}", "yes\x01", "yes\tgo"):
            with self.subTest(invalid=invalid):
                self.assertIn("ruling", self.cli(*args, "--ruling", invalid, success=False))
        self.assertEqual(log.read_bytes(), original)
        git(self.repo, "commit", "--allow-empty", "-qm", "HEAD changed while asking")
        self.assertIn("blocked commit", self.cli(*args, "--ruling", ruling, success=False))
        self.assertEqual(log.read_bytes(), original)
        self.assertEqual(self.cli("route")["route"]["action"], "block")
        self.base = self.cli("status")["git"]["head"]
        args = ["renew-repair", "--expected-head", self.base, "--ruling", ruling]
        self.assertEqual(self.cli(*args)["status"], "transitioned")
        self.cli(*args, success=False)
        recorded = log.read_text(encoding="utf-8")
        self.assertEqual(recorded.count(ruling), 1)
        self.assertIn(f"owner renewed plan repair: {self.base}: {ruling}", recorded)
        self.assertIn(ruling, self.cli("status")["handoff"]["outcome"])
        self.assertEqual(self.cli("route")["route"]["mode"], "build-repair")
        self.cli("prepare-build-recovery")
        self.cli("approve", "--kind", "plan", "--expected-head", git(self.repo, "rev-parse", "HEAD"))
        self.move("build", "active", "build started")
        self.move("build", "blocked", event)
        self.commit()
        self.assertNotIn(ruling, self.cli("status")["handoff"]["outcome"])
        self.assertIn("blocked commit", self.cli(*args, success=False))
        self.assertEqual(self.cli("route")["route"]["action"], "block")
        for other in ("wave 2: dependency deadlock", "wave 1: blocked recovery"):
            self.move("build", "blocked", f"build blocked: {other}")
            self.assertEqual(self.cli("route")["route"]["action"], "block")
        blocked = self.commit()
        self.cli("renew-repair", "--expected-head", blocked, "--ruling", "Try a different split.")
        history = git(self.repo, "show", "HEAD:.project/STATE.md")
        self.assertEqual(history.count("owner renewed plan repair:"), 2)
        self.assertIn(f"owner renewed plan repair: {blocked}: Try a different split.", history)

    def test_second_planning_correction_checkpoints_only_prepared_reviews(self):
        self.rewrite_state(phase="plan", status="active")
        self.move("define", "active", "plan intent corrections requested")
        backup = Path(self.cli("prepare-build-recovery")["path"])
        intent = self.project / "intent/INTENT.md"
        intent.write_bytes(intent.read_bytes() + b"\n## Corrections\n\nUser: change the demo output.\n")
        self.move("define", "done", "milestone intent approved")
        self.move("plan", "active", "planning started")
        for extra in (backup / "extra.md", backup.parent / "unexpected.md"):
            extra.write_bytes(b"foreign")
            self.move("define", "active", "plan intent corrections requested", success=False)
            extra.unlink()
        self.move("define", "active", "plan intent corrections requested")
        saved = (backup / "PLAN-PANEL.md").relative_to(self.repo.resolve()).as_posix()
        self.assertIn("Old plan approval", git(self.repo, "show", f"HEAD:{saved}"))
        self.assertEqual(self.cli("route")["recovery"]["source"], "plan")
        self.cli("prepare-build-recovery")

    def retry_failed_correction(self, edit):
        self.rewrite_state(phase="plan", status="active")
        self.commit()
        log = self.project / "STATE.md"
        draft = self.project / "plan/PLAN.md"
        if edit:
            draft.write_bytes(draft.read_bytes() + b"\nEdited plan\n")
        event = "plan intent corrections requested"
        if sys.platform == "win32":
            with log.open("rb"):
                self.assertIn("PermissionError", self.move("define", "active", event, success=False))
        else:
            # POSIX allows replacing open files. Occupy the atomic writer's scratch path instead.
            (self.repo / ".git/info").mkdir(exist_ok=True)
            with (self.repo / ".git/info/exclude").open("a") as exclude:
                exclude.write("\n.STATE.md.gsd-path-tmp\n")
            scratch = self.project / ".STATE.md.gsd-path-tmp"
            scratch.touch()
            self.assertIn("atomic-write", self.move("define", "active", event, success=False))
            scratch.unlink()
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")
        if edit:
            self.assertIn("Edited plan", git(self.repo, "show", "HEAD:.project/plan/PLAN.md"))
        self.assertEqual(self.move("define", "active", event)["state"]["phase"], "define")

    def test_retry_clean_correction_after_failed_write(self):
        self.retry_failed_correction(False)

    def test_retry_edited_correction_after_failed_write(self):
        self.retry_failed_correction(True)

    def test_repeat_correction_after_checkout(self):
        self.rewrite_state(phase="plan", status="active")
        self.commit()
        self.move("define", "active", "plan intent corrections requested")
        git(self.repo, "checkout", "HEAD", "--", ".project/STATE.md")
        self.move("define", "active", "plan intent corrections requested")
        self.assertEqual(self.cli("route")["recovery"]["source"], "plan")

    def test_draft_refuses_handwritten_renewal_until_undone(self):
        self.rewrite_state(phase="plan", status="active")
        self.base = self.commit()
        log = self.project / "STATE.md"
        event = f"owner renewed plan repair: {self.base}: continue"
        log.write_bytes(log.read_bytes() + f"- 2026-01-01 — plan — {event}\r\n".encode())
        for failure in (self.move("define", "active", "plan intent corrections requested", success=False),
                        self.cli("approve", "--kind", "plan", "--expected-head", self.base, success=False)):
            self.assertIn("owner renewed plan repair:", failure)
            self.assertIn("use pipeline_state.py renew-repair", failure)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.base)
        git(self.repo, "checkout", "HEAD", "--", ".project/STATE.md")
        self.move("define", "active", "plan intent corrections requested")

    def test_renewal_commits_once_in_linked_worktree_with_crlf(self):
        self.blocked_after_repairs("graph", "graph", "graph")
        primary = self.repo
        git(primary, "checkout", "-qb", "other")
        with tempfile.TemporaryDirectory() as directory:
            self.repo = Path(directory).resolve() / "linked"
            git(primary, "worktree", "add", "-q", str(self.repo), "gsd-path/M001")
            self.project = self.repo / ".project"
            args = ["renew-repair", "--expected-head", self.base, "--ruling", "Proceed once."]
            self.cli(*args)
            renewed = git(self.repo, "rev-parse", "HEAD")
            self.assertEqual(git(self.repo, "rev-parse", "HEAD^"), self.base)
            self.assertEqual(git(self.repo, "diff", "--name-only", self.base), ".project/STATE.md")
            self.assertEqual(git(self.repo, "status", "--porcelain"), "")
            self.cli(*args, success=False)
            self.assertEqual(git(self.repo, "rev-parse", "HEAD"), renewed)
            self.assertEqual(git(self.repo, "show", "HEAD:.project/STATE.md").count("Proceed once."), 1)
            self.assertEqual(git(primary, "rev-parse", "HEAD"), self.base)
            self.cli("prepare-build-recovery")
            log = self.project / "STATE.md"
            log.write_bytes(log.read_text(encoding="utf-8").replace("\n", "\r\n").encode())
            self.move("define", "active", "plan intent corrections requested")

    def test_rejected_renewal_commit_can_retry(self):
        self.blocked_after_repairs("graph", "graph", "graph")
        hook = self.repo / ".git/hooks/pre-commit"
        hook.parent.mkdir(exist_ok=True)
        hook.write_bytes(b"#!/bin/sh\necho 'reject renewal' >&2\nexit 1\n")
        hook.chmod(0o755)
        args = ["renew-repair", "--expected-head", self.base, "--ruling", "One more time."]
        self.assertIn("reject renewal", self.cli(*args, success=False))
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")
        self.assertEqual(self.cli("route")["route"]["action"], "block")
        hook.unlink()
        self.cli(*args)
        self.assertIn("One more time.", git(self.repo, "show", "HEAD:.project/STATE.md"))

    def test_draft_refuses_nonregular_index_entries(self):
        self.rewrite_state(phase="plan", status="active")
        draft = self.project / "plan/PLAN.md"
        draft.write_bytes(draft.read_bytes() + b"\nstaged draft\n")
        git(self.repo, "add", ".project/plan/PLAN.md")
        index = git(self.repo, "write-tree")
        # Model the index Git produces when the file changes at add time.
        # Use Git modes directly so Windows needs no symlink privilege.
        for mode, oid in (("120000", git(self.repo, "rev-parse", "HEAD:.project/plan/PLAN.md")),
                          ("160000", self.base)):
            with self.subTest(mode=mode):
                script = f"""
import sys, subprocess
sys.path.insert(0, {str(SCRIPT.parent)!r})
import isolation, pipeline_state
stage = isolation._stage_paths
def switched(repo, flag, paths):
    stage(repo, flag, paths)
    if paths:
        subprocess.run(["git", "update-index", "--add", "--cacheinfo",
                        "{mode},{oid},.project/plan/PLAN.md"], cwd=repo, check=True)
isolation._stage_paths = switched
sys.exit(pipeline_state.main())
"""
                result = subprocess.run([
                    sys.executable, "-B", "-c", script, "transition", "--repo", str(self.repo),
                    "--expect-phase", "plan", "--expect-status", "active", "--expect-branch", "gsd-path/M001",
                    "--expect-archive", "null", "--set-phase", "define", "--set-status", "active",
                    "--event", "plan intent corrections requested"], capture_output=True, encoding="utf-8")
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("link or submodule", result.stderr)
                self.assertEqual(git(self.repo, "write-tree"), index)
                self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.base)

    @staticmethod
    def file_link(link, target):
        try:
            link.symlink_to(target)
        except OSError:
            if sys.platform != "win32":
                raise
            os.link(target, link)

    def test_linked_journal_is_not_read_or_removed(self):
        journal = self.legacy_draft()
        with tempfile.TemporaryDirectory() as directory:
            outside = Path(directory) / "outside.json"
            journal.replace(outside)
            self.file_link(journal, outside)
            try:
                failure = self.cli("resume-checkpoint", success=False)
                self.assertIn("journal", failure)
                self.assertTrue(outside.is_file())
                self.assertTrue(os.path.lexists(journal))
            finally:
                journal.unlink(missing_ok=True)

    def test_journal_directory_cannot_redirect(self):
        link = self.repo / ".git/gsd-path-bind-next"
        with tempfile.TemporaryDirectory() as directory:
            if sys.platform == "win32":
                subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(link), directory],
                               check=True, capture_output=True)
            else:
                link.symlink_to(directory, target_is_directory=True)
            try:
                self.assertIn("journal", self.cli("route", success=False))
            finally:
                link.rmdir() if sys.platform == "win32" else link.unlink()

    def test_linked_worktree_checks_its_own_journal(self):
        primary = self.repo
        with tempfile.TemporaryDirectory() as directory:
            self.repo = Path(directory).resolve() / "linked"
            git(primary, "worktree", "add", "-qb", "gsd-path/M002", str(self.repo))
            self.project = self.repo / ".project"
            self.rewrite_state(phase="plan", status="active", branch="gsd-path/M002")
            admin = Path(git(self.repo, "rev-parse", "--absolute-git-dir"))
            journal = admin / "gsd-path-state-checkpoint.json"
            outside = Path(directory) / "journal.json"
            outside.write_text(json.dumps(dict(
                schema="gsd-path/state-checkpoint/v1", repo=str(self.repo), kind="plan-draft",
                project_dir=".project", branch="gsd-path/M002", expected_head=self.base,
                artifact_digest="a" * 64)), encoding="utf-8")
            self.file_link(journal, outside)
            try:
                self.assertIn("journal", self.cli("resume-checkpoint", success=False))
                self.assertTrue(outside.is_file())
            finally:
                journal.unlink(missing_ok=True)
            shutil.copyfile(outside, journal)
            self.assertEqual(self.cli("resume-checkpoint")["status"], "retry")
            self.assertFalse(journal.exists())

    def test_ruling_file_is_bounded_and_regular(self):
        self.blocked_after_repairs("graph", "graph", "graph")
        args = ["renew-repair", "--expected-head", self.base, "--ruling-file"]
        with tempfile.TemporaryDirectory() as directory:
            reply = Path(directory) / "reply"
            link = Path(directory) / "linked"
            reply.write_bytes(b"Try one more repair.")
            self.file_link(link, reply)
            self.assertIn("ruling-file", self.cli(*args, str(link), success=False))
            link.unlink()
            reply.write_bytes(b"x" * 65537)
            self.assertIn("ruling-file", self.cli(*args, str(reply), success=False))
            reply.write_bytes(b"x" * 65536)
            self.assertEqual(self.cli(*args, str(reply))["status"], "transitioned")

    def test_draft_hook_can_format_and_stage(self):
        self.rewrite_state(phase="plan", status="active")
        draft = self.project / "plan/PLAN.md"
        draft.write_bytes(draft.read_bytes() + b"\nDraft\n")
        hook = self.repo / ".git/hooks/pre-commit"
        hook.parent.mkdir(exist_ok=True)
        hook.write_bytes(b"#!/bin/sh\necho formatted >> .project/plan/PLAN.md\ngit add .project/plan/PLAN.md\n")
        hook.chmod(0o755)
        self.move("define", "active", "plan intent corrections requested")
        self.assertIn("formatted", git(self.repo, "show", "HEAD:.project/plan/PLAN.md"))
        self.assertEqual(self.cli("status")["state"]["phase"], "define")
        self.assertFalse((self.repo / ".git/gsd-path-state-checkpoint.json").exists())

    def interrupt_draft(self, after):
        self.rewrite_state(phase="plan", status="active")
        # Exit the CLI process on either side of the real Git checkpoint,
        # without unwinding Python locks or running cleanup handlers.
        script = f"""
import os, sys
sys.path.insert(0, {str(SCRIPT.parent)!r})
import pipeline_state, state_checkpoint
checkpoint = state_checkpoint._commit_draft
def crash(*args):
    if {after}:
        checkpoint(*args)
    os._exit(73)
state_checkpoint._commit_draft = crash
sys.exit(pipeline_state.main())
"""
        result = subprocess.run([
            sys.executable, "-B", "-c", script, "transition", "--repo", str(self.repo),
            "--expect-phase", "plan", "--expect-status", "active", "--expect-branch", "gsd-path/M001",
            "--expect-archive", "null", "--set-phase", "define", "--set-status", "active",
            "--event", "plan intent corrections requested"], capture_output=True)
        self.assertEqual(result.returncode, 73, result.stderr)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD") != self.base, after)
        draft = self.project / "plan/PLAN.md"
        draft.write_bytes(draft.read_bytes() + b"\nEdited after exit\n")
        self.assertEqual(self.cli("status")["state"]["phase"], "plan")
        self.move("define", "active", "plan intent corrections requested")
        self.assertIn("Edited after exit", git(self.repo, "show", "HEAD:.project/plan/PLAN.md"))
        self.assertEqual(self.cli("route")["recovery"]["base"], git(self.repo, "rev-parse", "HEAD"))

    def test_draft_exit_before_commit(self):
        self.interrupt_draft(False)

    def test_draft_exit_after_commit(self):
        self.interrupt_draft(True)

    def test_failed_draft_hook_restores_index_and_allows_retry(self):
        self.rewrite_state(phase="plan", status="active")
        draft = self.project / "plan/PLAN.md"
        draft.write_bytes(draft.read_bytes() + b"\nstaged version\n")
        git(self.repo, "add", ".project/plan/PLAN.md")
        staged = git(self.repo, "write-tree")
        draft.write_bytes(draft.read_bytes() + b"unstaged edit\n")
        # The checkpoint would lose the staged version, so it stops before anything changes.
        refusal = self.move("define", "active", "plan intent corrections requested", success=False)
        self.assertIn("the staged version differs from the file on disk", refusal)
        self.assertIn(".project/plan/PLAN.md", refusal)
        self.assertEqual(git(self.repo, "write-tree"), staged)
        git(self.repo, "add", ".project/plan/PLAN.md")
        staged = git(self.repo, "write-tree")
        hook = self.repo / ".git/hooks/pre-commit"
        hook.parent.mkdir(exist_ok=True)
        hook.write_bytes(b"#!/bin/sh\necho revised >> .project/plan/PLAN.md\necho 'fix the draft title' >&2\nexit 1\n")
        hook.chmod(0o755)
        failure = self.move("define", "active", "plan intent corrections requested", success=False)
        self.assertIn("fix the draft title", failure)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.base)
        self.assertFalse((self.repo / ".git/gsd-path-state-checkpoint.json").exists())
        self.assertEqual(git(self.repo, "write-tree"), staged)
        self.assertIn(b"unstaged edit\nrevised", draft.read_bytes())
        self.assertEqual(self.cli("status")["state"]["phase"], "plan")
        hook.unlink()
        draft.write_bytes(draft.read_bytes() + b"corrected\n")
        git(self.repo, "add", ".project/plan/PLAN.md")
        self.move("define", "active", "plan intent corrections requested")
        self.assertIn("corrected", git(self.repo, "show", "HEAD:.project/plan/PLAN.md"))

    def test_draft_refuses_junction_or_symlink_to_outside(self):
        self.rewrite_state(phase="plan", status="active")
        link = self.project / "research"
        with tempfile.TemporaryDirectory() as other:
            outside = Path(other)
            (outside / "foreign.md").write_bytes(b"foreign research")
            if sys.platform == "win32":
                subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(outside)],
                               check=True, capture_output=True)
            else:
                link.symlink_to(outside, target_is_directory=True)
            try:
                error = self.move("define", "active", "plan intent corrections requested", success=False)
                self.assertIn("link", error)
                self.assertIn("research", error)
                self.assertNotIn("member Prepare", error)
                self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.base)
                self.assertFalse((self.repo / ".git/gsd-path-state-checkpoint.json").exists())
            finally:
                if sys.platform == "win32":
                    link.rmdir()
                else:
                    link.unlink()

    def legacy_draft(self):
        from scripts import pipeline_state, state_checkpoint
        self.rewrite_state(phase="plan", status="active")
        path = self.repo / ".git/gsd-path-state-checkpoint.json"
        path.write_text(json.dumps(dict(
            schema=pipeline_state.CHECKPOINT_SCHEMA, repo=str(self.repo.resolve()), kind="plan-draft",
            project_dir=".project", branch="gsd-path/M001", expected_head=self.base,
            artifact_digest=state_checkpoint._checkpoint_artifact_digest(self.project, set()),
        )), encoding="utf-8")
        return path

    def test_legacy_draft_before_commit_can_retry_edited_files(self):
        journal = self.legacy_draft()
        draft = self.project / "plan/PLAN.md"
        draft.write_bytes(draft.read_bytes() + b"\nEdited before commit\n")
        self.assertIn("resume-checkpoint", self.move("plan", "blocked", "planning blocked", success=False))
        self.assertEqual(self.cli("route")["route"]["action"], "resume-checkpoint")
        self.assertEqual(self.cli("resume-checkpoint")["status"], "retry")
        self.assertFalse(journal.exists())
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.base)
        self.move("plan", "blocked", "planning blocked")
        self.move("define", "active", "plan intent corrections requested")
        self.assertIn("Edited before commit", git(self.repo, "show", "HEAD:.project/plan/PLAN.md"))

    def test_draft_bookkeeping_names_checkpoint_helper(self):
        self.rewrite_state(phase="plan", status="blocked")
        for name in ("discuss/log.md", "REPOSITORY.md", "MEMBERS.md", "config.json", "LESSONS.md"):
            path = self.project / name
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(b"{}")
            with self.subTest(name=name):
                error = self.move("define", "active", "plan intent corrections requested", success=False)
                self.assertIn("isolation.py checkpoint", error)
                self.assertIn(name, error)
            path.unlink()

    def test_draft_correction_checkpoints_without_approval(self):
        self.rewrite_state(phase="plan", status="active")
        draft = self.project / "plan/PLAN.md"
        draft.write_bytes(draft.read_bytes() + b"\nDraft changes\n")
        self.move("define", "active", "plan intent corrections requested")
        base = git(self.repo, "rev-parse", "HEAD")
        self.assertNotEqual(base, self.base)
        self.assertIn("Draft changes", git(self.repo, "show", "HEAD:.project/plan/PLAN.md"))
        committed = git(self.repo, "show", "HEAD:.project/STATE.md")
        self.assertIn("phase: plan", committed)
        self.assertNotIn("plan approved", committed)
        self.assertEqual(self.cli("route")["recovery"]["base"], base)
        self.cli("prepare-build-recovery")

    def test_plan_draft_refuses_staged_and_untracked_nonplanning_files(self):
        self.rewrite_state(phase="plan", status="blocked")
        for name in ("app.py", ".project/archive/001-demo/foreign.md", ".project/build/output"):
            path = self.repo / name
            path.parent.mkdir(exist_ok=True, parents=True)
            path.write_bytes(b"foreign")
            if name == "app.py":
                git(self.repo, "add", name)
            self.assertIn(name, self.move("define", "active", "plan intent corrections requested", success=False))
            self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.base)
            self.assertFalse((self.repo / ".git/gsd-path-state-checkpoint.json").exists())
            if name == "app.py":
                git(self.repo, "restore", "--staged", "--worktree", name)
            else:
                path.unlink()

    def test_legacy_draft_after_formatted_commit_preserves_later_edits(self):
        journal = self.legacy_draft()
        draft = self.project / "plan/PLAN.md"
        draft.write_bytes(draft.read_bytes() + b"\nformatted\n")
        git(self.repo, "add", ".project")
        git(self.repo, "commit", "-qm", "build: checkpoint planning draft",
            "-m", "Why: preserve the unapproved plan before intent correction")
        head = git(self.repo, "rev-parse", "HEAD")
        draft.write_bytes(draft.read_bytes() + b"later edit\n")
        self.assertEqual(self.cli("status")["route"]["kind"], "plan-draft")
        result = self.cli("resume-checkpoint")
        self.assertEqual(result["commit"], head)
        self.assertFalse(journal.exists())
        self.assertIn(b"later edit", draft.read_bytes())
        self.assertNotIn("later edit", git(self.repo, "show", "HEAD:.project/plan/PLAN.md"))
        self.move("define", "active", "plan intent corrections requested")
        self.assertIn("later edit", git(self.repo, "show", "HEAD:.project/plan/PLAN.md"))

    def test_interrupted_draft_rejects_a_foreign_commit(self):
        journal = self.legacy_draft()
        foreign = self.commit()
        self.assertIn("primary HEAD differs", self.cli("resume-checkpoint", success=False))
        self.assertTrue(journal.exists())
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), foreign)

    def test_naming_a_legacy_milestone_after_recovery_closes_keeps_status_alive(self):
        from scripts import dispatch_driver
        self.unnamed_base()
        self.close_plan_repair()
        records = dispatch_driver.records_root(self.repo)
        self.name_milestone("null", "demo")
        self.assertEqual(self.cli("validate")["state"]["milestone"], "demo")
        self.assertEqual(self.cli("route")["route"]["phase"], "build")
        self.assertEqual(self.cli("status")["state"]["milestone"], "demo")
        self.assertEqual(dispatch_driver.records_root(self.repo), records)

    def test_naming_a_legacy_milestone_during_recovery_still_fails_the_proof(self):
        self.unnamed_base()
        self.reopen("plan")
        self.name_milestone("null", "demo")
        for command in ("route", "status"):
            self.assertIn("does not prove this blocked milestone", self.cli(command, success=False))

    def test_renaming_a_named_milestone_after_recovery_closes_still_fails_the_proof(self):
        self.close_plan_repair()
        self.name_milestone("demo", "different")
        for command in ("route", "status"):
            self.assertIn("does not prove this blocked milestone", self.cli(command, success=False))

    def rewrite_state(self, **fields):
        state = self.project / "STATE.md"
        text = state.read_text(encoding="utf-8")
        start = text.index("---\n") + 4
        end = text.index("\n---\n", start)
        body = text[start:end]
        for key, value in fields.items():
            body, count = re.subn(rf"(?m)^{key}:.*$", f"{key}: {value}", body, count=1)
            self.assertEqual(count, 1, key)
        state.write_text(text[:start] + body + text[end:], encoding="utf-8")

    def test_closed_recovery_of_an_abandoned_milestone_does_not_block_route(self):
        self.close_plan_repair()
        self.move("build", "active", "build started")
        self.rewrite_state(milestone="null", phase="roadmap")
        for command in ("route", "status"):
            self.assertIn("does not prove this blocked milestone", self.cli(command, success=False))
        state = self.project / "STATE.md"
        abandoned = (
            state.read_text(encoding="utf-8")
            + "- 2026-11-28 — roadmap — milestone abandoned: demo; "
            "archive: .project/archive/001-demo/; ruling: stop\n"
        )
        state.write_text(abandoned, encoding="utf-8")
        self.assertEqual(self.cli("route")["route"]["phase"], "roadmap")
        self.assertIsNone(self.cli("status")["state"]["milestone"])
        self.rewrite_state(milestone="next", phase="inspect")
        routed = self.cli("route")
        self.assertEqual(routed["route"]["phase"], "inspect")
        self.assertEqual(routed["state"]["milestone"], "next")

    def abandon_repaired_build(self):
        from scripts import archive_milestone
        (self.project / "CHARTER.md").write_bytes(b"# Charter\n")
        (self.project / "ROADMAP.md").write_bytes(
            "# Roadmap\n\n### M001 — demo\n\nStatus: active\n".encode())
        (self.project / "research").mkdir(exist_ok=True)
        (self.project / "research/SYNTHESIS.md").write_bytes(b"# Synthesis\n")
        self.commit()
        archive_milestone.abandon(self.repo, "demo", "stop")

    def test_reused_milestone_name_gets_its_own_recovery(self):
        from scripts import build_recovery
        self.close_plan_repair()
        records = build_recovery.records_root(self.repo)
        self.abandon_repaired_build()
        self.cli("transition", "--expect-phase", "roadmap", "--expect-status", "active",
                 "--expect-branch", "gsd-path/M001", "--expect-archive", "null",
                 "--expect-milestone", "null", "--set-phase", "inspect", "--set-milestone", "demo",
                 "--event", "roadmap approved after abandoned milestone: demo")
        changed = self.cli("configure-integration", "--scope", "milestone", "--mode", "pull-request")
        self.assertEqual(changed["state"]["integration"], "pull-request")
        self.assertIsNone(build_recovery.context(self.repo))
        # The attempts before the abandoned repair do not count for the replacement.
        self.assertEqual(build_recovery.records_root(self.repo), records)
        # A later repair of the replacement build still owns its dispatch records.
        self.rewrite_state(phase="build", status="blocked")
        self.blocked_after_repairs("first", "second")
        self.assertEqual(build_recovery.records_root(self.repo).name, git(self.repo, "rev-parse", "HEAD^"))

    def test_abandon_retires_legacy_recovery_named_after_build_resumed(self):
        from scripts import build_recovery
        self.unnamed_base()
        self.blocked_after_repairs("first", "second")
        self.name_milestone("null", "demo")
        self.abandon_repaired_build()
        self.assertIsNone(build_recovery.context(self.repo))
        self.assertEqual(self.cli("route")["route"]["phase"], "roadmap")

    def test_unsettled_reviewer_blocks_recovery(self):
        from scripts import dispatch_driver
        record = dispatch_driver.records_root(self.repo) / "reviews/wave-1/attempt-1/state.json"
        record.parent.mkdir(parents=True)
        record.write_bytes(json.dumps({"outcome": None, "task_id": "review_wave_1"}).encode("utf-8"))
        failure = self.move("plan", "active", "build plan repair requested", success=False)
        self.assertIn("settle dispatch records before recovery", failure)

    def test_pending_reviewer_cleanup_blocks_recovery_until_settled(self):
        from scripts import dispatch_driver
        records = dispatch_driver.records_root(self.repo)
        record = records / "reviews/wave-1/attempt-1/state.json"
        record.parent.mkdir(parents=True)
        record.write_bytes(json.dumps({"outcome": "collected", "cleanup_pending": True}).encode("utf-8"))
        original = (self.project / "STATE.md").read_bytes()
        for phase, event in (
            ("define", "build intent corrections requested"),
            ("plan", "build plan repair requested"),
        ):
            with self.subTest(phase=phase):
                failure = self.move(phase, "active", event, success=False)
                self.assertIn("settle dispatch records before recovery", failure)
                self.assertEqual((self.project / "STATE.md").read_bytes(), original)
                self.assertEqual(dispatch_driver.records_root(self.repo), records)
            (self.project / "STATE.md").write_bytes(original)
        record.write_bytes(json.dumps({
            "outcome": "collected", "cleanup_pending": False, "cleanup_complete": True,
        }).encode("utf-8"))
        self.assertEqual(self.reopen("plan")["state"]["phase"], "plan")
        self.assertNotEqual(dispatch_driver.records_root(self.repo), records)

    def test_owned_reviewer_requires_recorded_retirement(self):
        from scripts import dispatch_driver
        records = dispatch_driver.records_root(self.repo)
        record = records / "reviews/wave-1/attempt-1/state.json"
        record.parent.mkdir(parents=True)
        original = (self.project / "STATE.md").read_bytes()
        for outcome in ("blocked", "collected"):
            for phase, event in (
                ("define", "build intent corrections requested"),
                ("plan", "build plan repair requested"),
            ):
                with self.subTest(outcome=outcome, phase=phase):
                    record.write_bytes(json.dumps({"outcome": outcome}).encode("utf-8"))
                    self.assertEqual(self.reopen(phase)["state"]["phase"], phase)
                    (self.project / "STATE.md").write_bytes(original)
                    ownership = {
                        "outcome": outcome, "base": self.base,
                        "worktree": str(self.repo / "review-sidecar"),
                        "branch": "gsd-path/verify/wave-1-cycle-1",
                    }
                    record.write_bytes(json.dumps(ownership).encode("utf-8"))
                    failure = self.move(phase, "active", event, success=False)
                    self.assertIn("settle dispatch records before recovery", failure)
                    self.assertEqual((self.project / "STATE.md").read_bytes(), original)
                    self.assertEqual(dispatch_driver.records_root(self.repo), records)
                    record.write_bytes(json.dumps({**ownership, "cleanup_complete": True}).encode("utf-8"))
                    self.assertEqual(self.reopen(phase)["state"]["phase"], phase)
                    self.assertNotEqual(dispatch_driver.records_root(self.repo), records)
                (self.project / "STATE.md").write_bytes(original)

    def test_blocked_build_returns_to_requested_contract_owner(self):
        for phase, event in (
            ("define", "build intent corrections requested"),
            ("plan", "build plan repair requested"),
        ):
            with self.subTest(phase=phase), tempfile.TemporaryDirectory() as tmp:
                repo = Path(tmp)
                git(repo, "init", "-b", "gsd-path/M001")
                git(repo, "config", "user.email", "test@example.test")
                git(repo, "config", "user.name", "Test")
                project = repo / ".project"
                for directory in ("plan", "tasks", "intent"):
                    (project / directory).mkdir(parents=True)
                (project / "STATE.md").write_bytes(state_text(
                    phase="build", status="blocked", milestone="demo",
                    branch="gsd-path/M001",
                ).encode("utf-8"))
                (project / "intent/INTENT.md").write_bytes(
                    "# Intent\n\nLane: quick\n\n## Success criteria\n\n"
                    "- SC1: The demo behavior holds.\n".encode("utf-8")
                )
                (project / "plan/PLAN.md").write_bytes(PLAN_WAVE.format(title="demo").encode("utf-8"))
                (project / "tasks/T001-demo.md").write_bytes(TASK_TEMPLATE.format(
                    task_id="T001", files_block="  - app.py",
                    context="Repair the demo.", approach="Keep the public interface.",
                    contract="- None", verify="python3 app.py",
                ).encode("utf-8"))
                (repo / "app.py").write_bytes("print('demo')\n".encode("utf-8"))
                git(repo, "add", ".")
                git(repo, "commit", "-m", "build: checkpoint blocked build")
                original_task = (project / "tasks/T001-demo.md").read_bytes()
                result = subprocess.run([
                    sys.executable, "-B", str(SCRIPT), "transition", "--repo", str(repo),
                    "--expect-phase", "build", "--expect-status", "blocked",
                    "--expect-branch", "gsd-path/M001", "--expect-archive", "null",
                    "--set-phase", phase, "--set-status", "active", "--event", event,
                ], capture_output=True, encoding="utf-8", errors="replace")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout)["state"]["phase"], phase)
                routed = subprocess.run([
                    sys.executable, "-B", str(SCRIPT), "route", "--repo", str(repo),
                ], capture_output=True, encoding="utf-8", errors="replace", check=True)
                self.assertEqual(json.loads(routed.stdout)["route"]["phase"], phase)
                self.assertEqual((project / "tasks/T001-demo.md").read_bytes(), original_task)


if __name__ == "__main__":
    unittest.main()
