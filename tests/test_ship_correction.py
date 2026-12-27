"""A single milestone with a blocked final review can correct its intent (#601).

Each test lands real tasks, blocks the final review, and then uses only the
commands that the router names.
"""

import json
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from unittest import mock

from scripts import build_recovery, pipeline_state
from tests.test_completion_dead_ends import HANDOFFS, SC1, SC2, CompletionCase
from tests.test_dispatch_driver import run_git

INTENT = ".project/intent/INTENT.md"
OFFER = "The owner can correct the intent instead"
REQUESTED = "ship intent corrections requested"
DECLINED = "ship intent corrections declined"
OTHER_INTENT = "is a review of an earlier version of the intent"
OTHER_WORDS = "INTENT.md differs from the text that the owner approved"
NOT_STAGED = "the staged version differs from the file on disk"
PUT_OFF = "Put off by C1: the demo test suite is green on the target machine."
FINDING = "The help text has a spelling error."


class ShipCorrectionTests(CompletionCase):
    def setUp(self) -> None:
        super().setUp()
        self.criteria = {"SC1": SC1, "SC2": SC2}

    blocked = None  # The blocked repository is built once, and every test gets a copy.

    @classmethod
    def tearDownClass(cls) -> None:
        if cls.blocked is not None:
            cls.blocked.cleanup()
            cls.blocked = None
        super().tearDownClass()

    def block_ship(self) -> str:
        """Land and review both tasks, then block the final review as SHIP.md says."""
        cls = type(self)
        if cls.blocked is None:
            head = self.build_blocked_ship()
            cls.blocked = tempfile.TemporaryDirectory()
            shutil.copytree(self.root, Path(cls.blocked.name) / "repo", symlinks=True)
            return head
        shutil.copytree(Path(cls.blocked.name) / "repo", self.root, symlinks=True, dirs_exist_ok=True)
        return self.head(self.root)

    def build_blocked_ship(self) -> str:
        self.fixture(self.root)
        self.edit(INTENT, ("Surfaces: none", "Lane: quick\nSurfaces: none"))
        self.commit("define: choose the quick lane")
        self.land()
        self.complete_build()
        self.block_final()
        return self.head(self.root)

    def write_review(self, cycle: int, *args, **options) -> str:
        """After a correction a review names the approved intent that it was made for."""
        relative = super().write_review(cycle, *args, **options)
        log = (self.root / ".project/STATE.md").read_text(encoding="utf-8")
        approved = re.findall(r'corrected intent approved: \{"blob": "([0-9a-f]+)"', log)
        if approved:
            self.edit(relative, ("Depth: full\n", f"Depth: full\nApproved intent: {approved[-1]}\n"))
        return relative

    def complete_build(self) -> None:
        self.pass_gate(self.write_review(1, criteria=tuple(self.criteria.items())))
        self.commit("build: record wave 1 cycle 1 review")
        receipt = self.driver(self.root, "complete")
        self.assertEqual(receipt["status"], "done", receipt)

    def block_final(self) -> None:
        self.final_reviews()
        self.edit(".project/review/FINAL.md", ("Overall verdict: pass", "Overall verdict: blocked"),
                  (f"### SC2 — {self.criteria['SC2']}\n\n- **Verdict**: met",
                   f"### SC2 — {self.criteria['SC2']}\n\n- **Verdict**: not-met"))
        path = self.root / ".project/review/FINAL.md"
        head, _, last = path.read_text(encoding="utf-8").rpartition("- **Finding**: none\n- **Fix direction**: none")
        path.write_bytes(f"{head}- **Finding**: {FINDING}\n- **Fix direction**: Correct the text.{last}".encode())
        (self.root / ".project/review/PATCH-FINDINGS.md").write_bytes((
            f"# Patch Findings\n\nReviewed HEAD: {self.head(self.root)}\nState: ship/blocked\n\n## Findings\n\n"
            "### P001 — Help text\n\n- **Source**: `.project/review/FINAL.md`\n- **Locator**: SC2\n"
            f"- **Evidence**: {FINDING}\n- **Fix direction**: Correct the text.\n").encode())
        self.move("ship", "blocked", "final review blocked")
        result = self.cli(HANDOFFS, "patch")
        self.assertEqual(result.returncode, 0, result.stderr)

    def final_reviews(self) -> None:
        self.write_final_reviews()
        path = self.root / ".project/review/FINAL.md"
        path.write_bytes(path.read_text(encoding="utf-8").replace(
            f"### SC2 — {SC2}", f"### SC2 — {self.criteria['SC2']}").encode())

    def try_move(self, phase: str, status: str, event: str) -> subprocess.CompletedProcess:
        state = self.pipeline("validate")["state"]
        return self.cli(
            Path(pipeline_state.__file__), "transition", "--expect-phase", state["phase"],
            "--expect-status", state["status"], "--expect-branch", state["branch"], "--expect-archive", "null",
            "--set-phase", phase, "--set-status", status, "--event", event)

    def refuse_move(self, phase: str, status: str, event: str, reason: str) -> None:
        before = (self.root / ".project/STATE.md").read_bytes()
        result = self.try_move(phase, status, event)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(reason, result.stderr)
        self.assertEqual((self.root / ".project/STATE.md").read_bytes(), before)

    def correct(self, words: str, *changes: tuple) -> None:
        """Record the owner's words as the next correction, then approve the intent."""
        path = self.edit(INTENT, *changes) if changes else self.root / INTENT
        text = path.read_text(encoding="utf-8").rstrip("\n") + "\n"
        if "## Corrections" not in text:
            text += "\n## Corrections\n\n"
        number = text.count("\n- C") + 1
        path.write_bytes((text + f"- C{number} 2026-12-27: {words}\n").encode())
        self.move("define", "done", "milestone intent approved")

    def rebuild(self) -> None:
        """Approve the plan again, repeat the reviews, and return to ship."""
        self.start_build()
        self.assertNotEqual(self.driver(self.root, "complete")["status"], "done")
        self.complete_build()
        self.assertEqual(self.state(), "ship/active")

    def archive_refusal(self) -> str:
        """The first archive step that refuses, or an empty text."""
        for step in (("prepare", "--slug", "demo"), ("render-manifest",), ("preflight",)):
            result = self.cli(Path(pipeline_state.__file__).with_name("archive_milestone.py"), *step)
            if result.returncode:
                return result.stderr
        return ""

    def start_build(self) -> None:
        self.assertEqual(self.pipeline("route")["route"]["phase"], "plan")
        self.move("plan", "active", "planning started")
        plan = self.cli(HANDOFFS, "plan")
        self.assertEqual(plan.returncode, 0, plan.stderr)
        approved = self.pipeline("approve", "--kind", "plan", "--expected-head", self.head(self.root))
        self.assertEqual([item["wave"] for item in approved["recovery_reviews"]["review_again"]], [1])
        self.move("build", "active", "build started")
        self.commit("build: start corrected milestone")

    def ship(self) -> None:
        """No final review is left over: the archive needs a fresh one."""
        self.assertFalse((self.root / ".project/review/FINAL.md").exists())
        self.assertNotEqual(self.cli(HANDOFFS, "final").returncode, 0)
        self.final_reviews()
        for step in (("prepare", "--slug", "demo"), ("render-manifest",), ("preflight",)):
            result = self.cli(Path(pipeline_state.__file__).with_name("archive_milestone.py"), *step)
            self.assertEqual(result.returncode, 0, f"{step[0]}: {result.stderr}")

    def tasks(self) -> dict:
        return {path.name: path.read_bytes() for path in (self.root / ".project/tasks").iterdir()}

    def enter(self) -> dict:
        self.move("define", "active", REQUESTED)
        return self.pipeline("prepare-build-recovery")

    def test_router_offers_the_correction_in_one_sentence(self) -> None:
        self.block_ship()
        status = self.pipeline("status")
        self.assertEqual((status["route"]["phase"], status["route"]["mode"]), ("plan", "patch"))
        for key in ("next", "router_next"):
            self.assertEqual(status["handoff"][key].count(OFFER), 1)
        self.assertEqual(status["route"]["offer"].count(". "), 0)
        # Without a valid finding list there is no patch plan, and the offer is the only way.
        (self.root / ".project/review/PATCH-FINDINGS.md").unlink()
        blocked = self.pipeline("status")
        self.assertEqual(blocked["route"]["action"], "block")
        self.assertIn(OFFER, blocked["handoff"]["next"])

    def test_criterion_put_off_ships_after_a_fresh_final_review(self) -> None:
        reviewed = self.block_ship()
        tasks = self.tasks()
        evidence = (self.root / ".project/review/FINAL.md").read_bytes()
        backup = Path(self.enter()["path"])
        self.assertEqual((backup / "FINAL.md").read_bytes(), evidence)
        base = self.head(self.root)
        self.assertEqual(run_git(self.root, "rev-parse", f"{base}^").stdout.strip(), reviewed)
        self.assertEqual(run_git(self.root, "show", f"{base}:.project/review/FINAL.md").stdout.encode(), evidence)
        self.assertEqual(self.pipeline("route")["route"]["mode"], "corrections")
        self.criteria["SC2"] = PUT_OFF
        self.correct("Put SC2 off to the next milestone.", (SC2, PUT_OFF))
        self.rebuild()
        self.assertEqual(self.tasks(), tasks)
        self.ship()

    def test_low_finding_is_accepted_with_a_reason(self) -> None:
        self.block_ship()
        tasks = self.tasks()
        self.enter()
        self.correct(f"I accept this finding, it is cosmetic: {FINDING}")
        self.rebuild()
        self.assertEqual(self.tasks(), tasks)
        self.ship()

    def test_owner_declines_and_everything_is_as_before(self) -> None:
        self.block_ship()
        review = {path.name: path.read_bytes() for path in (self.root / ".project/review").iterdir()}
        intent = (self.root / INTENT).read_bytes()
        records = build_recovery.records_root(self.root)
        self.enter()
        draft = self.edit(INTENT, (SC2, PUT_OFF)).read_bytes()
        self.move("ship", "blocked", DECLINED)
        self.assertEqual((self.root / INTENT).read_bytes(), intent)
        self.assertEqual({path.name: path.read_bytes() for path in (self.root / ".project/review").iterdir()}, review)
        kept = list((self.root / ".project/plan").glob("build-recovery-*/declined-intent-1.md"))
        self.assertEqual([path.read_bytes() for path in kept], [draft])
        self.assertEqual(build_recovery.records_root(self.root), records)
        route = self.pipeline("route")["route"]
        self.assertEqual((route["phase"], route["mode"]), ("plan", "patch"))
        self.assertIn(OFFER, route["offer"])
        # The patch plan still opens, and the owner can also change their mind.
        self.enter()
        self.correct("Put SC2 off after all.")
        self.assertEqual(self.pipeline("route")["route"]["phase"], "plan")

    def test_patch_plan_still_opens_after_a_declined_correction(self) -> None:
        self.block_ship()
        self.enter()
        self.move("ship", "blocked", DECLINED)
        self.move("plan", "active", "patch plan reopened")
        self.assertEqual(self.cli(HANDOFFS, "patch").returncode, 0)
        self.assertEqual(self.pipeline("approve", "--kind", "plan", "--patch")["state"]["status"], "done")

    def test_nothing_changed_cannot_go_on(self) -> None:
        self.block_ship()
        self.enter()
        approved = ("define", "done", "milestone intent approved")
        self.refuse_move(*approved, "nothing is corrected")
        # A reworded criterion alone is not a recorded decision of the owner.
        self.edit(INTENT, (SC2, PUT_OFF))
        self.refuse_move(*approved, "nothing is corrected")
        self.refuse_move("ship", "active", DECLINED, "illegal state transition")
        # The event alone does not close the correction either.
        self.assertEqual(self.try_move("define", "active", DECLINED).returncode, 0)
        self.assertEqual(self.try_move("define", "active", "build started").returncode, 0)
        self.refuse_move(*approved, "nothing is corrected")

    def test_correction_taken_out_again_stops_the_plan_approval(self) -> None:
        self.block_ship()
        intent = (self.root / INTENT).read_bytes()
        self.enter()
        self.correct("Put SC2 off.")
        (self.root / INTENT).write_bytes(intent)
        self.refuse_move("plan", "active", "planning started", OTHER_WORDS)

    def test_review_of_the_old_intent_never_counts(self) -> None:
        self.block_ship()
        backup = Path(self.enter()["path"])
        self.correct("One word is better.", ("# Intent — demo", "# Intent — sample"))
        self.start_build()
        name = "wave-1.cycle1.md"
        (self.root / ".project/review").mkdir(exist_ok=True)
        shutil.copyfile(backup / name, self.root / ".project/review" / name)
        self.old_review_is_refused(self.gate(f".project/review/{name}").stderr)
        self.commit("build: put the old review back")
        self.old_review_is_refused(self.gate(f".project/review/{name}").stderr)
        # The id of other words is as wrong as none.
        self.edit(f".project/review/{name}", ("Depth: full\n", f"Depth: full\nApproved intent: {'0' * 40}\n"))
        self.old_review_is_refused(self.gate(f".project/review/{name}").stderr)
        run_git(self.root, "checkout", "--", f".project/review/{name}")
        receipt = self.driver(self.root, "complete")
        self.assertNotEqual(receipt["status"], "done")
        self.assertNotIn(build_recovery.require_approved_intent(self.root), json.dumps(receipt))
        self.assertNotIn("Approved intent:", json.dumps(receipt))
        self.assertEqual(self.state(), "build/active")
        # The archive asks again, also when STATE.md came to ship in another way.
        self.edit(".project/STATE.md", ("phase: build", "phase: ship"))
        self.commit("ship: skip the gate")
        self.final_reviews()
        self.old_review_is_refused(self.archive_refusal())
        run_git(self.root, "reset", "-q", "--hard", "HEAD~1")
        for left in (".project/review/FINAL.md", ".project/review/final-gap-1.md"):
            (self.root / left).unlink()
        # The command that the refusal names makes a real review, and that one counts.
        receipt = self.review(self.root, "--wait", "60", cycle=2)
        self.assertEqual(receipt["status"], "pass", receipt)
        self.assertEqual(self.driver(self.root, "complete")["status"], "done")

    def old_review_is_refused(self, text: str) -> None:
        self.assertIn(OTHER_INTENT, text)
        self.assertEqual(text.count("dispatch_driver.py review"), 1, text)
        self.assertIn("--wave 1 --cycle 2", text)
        self.assertNotIn("Approved intent:", text)
        self.assertNotIn(build_recovery.require_approved_intent(self.root), text)

    def test_milestone_without_a_corrected_intent_needs_no_line(self) -> None:
        self.fixture(self.root)
        self.land()
        self.complete_build()
        self.assertEqual(self.state(), "ship/active")
        review = (self.root / ".project/review/wave-1.cycle1.md").read_text(encoding="utf-8")
        self.assertNotIn("Approved intent:", review)
        self.final_reviews()
        self.assertEqual(self.archive_refusal(), "")

    def test_driver_reviews_the_corrected_intent(self) -> None:
        self.block_ship()
        self.enter()
        self.correct("I accept this spelling mistake.")
        self.start_build()
        receipt = self.review(self.root, "--wait", "60")
        self.assertEqual(receipt["status"], "pass", receipt)
        self.assertEqual(self.driver(self.root, "complete")["status"], "done")

    def test_words_of_the_owner_are_kept_at_the_approval(self) -> None:
        self.block_ship()
        self.enter()
        self.move("ship", "blocked", DECLINED)
        self.enter()
        self.correct("I accept this spelling mistake.")
        approved = (self.root / INTENT).read_bytes()
        other = approved.replace(b"I accept this spelling mistake.", b"Completely different words.")
        self.assertNotEqual(other, approved)

        def with_other_words(check) -> None:
            (self.root / INTENT).write_bytes(other)
            check()
            (self.root / INTENT).write_bytes(approved)

        with_other_words(lambda: self.refuse_move("plan", "active", "planning started", OTHER_WORDS))
        self.move("plan", "active", "planning started")

        def approve() -> None:
            result = self.cli(Path(pipeline_state.__file__), "approve", "--kind", "plan",
                              "--expected-head", self.head(self.root))
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(OTHER_WORDS, result.stderr)

        with_other_words(approve)
        self.pipeline("approve", "--kind", "plan", "--expected-head", self.head(self.root))
        with_other_words(lambda: self.refuse_move("build", "active", "build started", OTHER_WORDS))
        self.move("build", "active", "build started")
        self.commit("build: start corrected milestone")
        self.complete_build()
        self.final_reviews()

        def finish() -> None:
            self.assertIn(OTHER_WORDS, self.cli(HANDOFFS, "final").stderr)
            self.assertIn(OTHER_WORDS, self.archive_refusal())

        with_other_words(finish)
        self.assertEqual(self.cli(HANDOFFS, "final").returncode, 0)

    def test_other_words_need_a_new_approval_in_define(self) -> None:
        self.block_ship()
        self.enter()
        self.correct("I accept this spelling mistake.")
        first = build_recovery.require_approved_intent(self.root)
        self.move("plan", "active", "planning started")
        self.move("define", "active", "plan intent corrections requested")
        self.edit(INTENT, ("I accept this spelling mistake.", "I accept this one mistake."))
        self.move("define", "done", "milestone intent approved")
        self.assertNotEqual(build_recovery.require_approved_intent(self.root), first)
        self.move("plan", "active", "planning started")

    def test_staged_only_work_stops_the_entry(self) -> None:
        head = self.block_ship()
        final = self.root / ".project/review/FINAL.md"
        plain = final.read_bytes()
        final.write_bytes(plain + b"\nA staged note.\n")
        run_git(self.root, "add", ".project/review/FINAL.md")
        index = run_git(self.root, "write-tree").stdout
        final.write_bytes(plain)
        self.refuse_move("define", "active", REQUESTED, NOT_STAGED)
        self.assertEqual(run_git(self.root, "write-tree").stdout, index)
        self.assertEqual((self.head(self.root), final.read_bytes()), (head, plain))

    def test_declined_staged_draft_leaves_nothing_behind(self) -> None:
        self.block_ship()
        self.enter()
        before = run_git(self.root, "write-tree").stdout
        self.edit(INTENT, (SC2, PUT_OFF))
        run_git(self.root, "add", INTENT)
        staged = run_git(self.root, "write-tree").stdout
        kept = self.edit(INTENT, (PUT_OFF, "Another draft.")).read_bytes()
        self.refuse_move("ship", "blocked", DECLINED, NOT_STAGED)
        self.assertEqual(run_git(self.root, "write-tree").stdout, staged)
        self.assertEqual((self.root / INTENT).read_bytes(), kept)
        run_git(self.root, "add", INTENT)
        self.move("ship", "blocked", DECLINED)
        self.assertEqual(run_git(self.root, "write-tree").stdout, before)
        self.assertEqual(run_git(self.root, "status", "--porcelain", "--", INTENT).stdout, "")
        self.enter()

    def test_second_correction_keeps_the_first(self) -> None:
        self.block_ship()
        self.enter()
        self.correct("I accept the spelling error.")
        self.rebuild()
        self.block_final()
        first = (self.root / INTENT).read_bytes()
        self.enter()
        self.edit(INTENT, ("- C1 2026-12-27: I accept", "- C1 2026-12-27: I do not accept"))
        self.refuse_move("define", "done", "milestone intent approved", "append-only")
        (self.root / INTENT).write_bytes(first)
        self.refuse_move("define", "done", "milestone intent approved", "nothing is corrected")
        self.criteria["SC2"] = PUT_OFF.replace("C1", "C2")
        self.correct("Put SC2 off.", (SC2, self.criteria["SC2"]))
        self.rebuild()
        self.ship()
        archived = next((self.root / ".project/archive").iterdir())
        self.assertEqual(len(list((archived / "plan").glob("build-recovery-*/review/FINAL.md"))), 2)

    def interrupt(self, target: object, name: str, action) -> None:
        with mock.patch.object(target, name, side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                action()

    def transition(self, phase: str, status: str, event: str) -> None:
        state = pipeline_state.load_state(self.root)[0]
        pipeline_state.transition_state(self.root, state.json(), {"phase": phase, "status": status}, event)

    def test_entry_interrupted_after_each_step_runs_again(self) -> None:
        reviewed = self.block_ship()

        def enter():
            self.transition("define", "active", REQUESTED)

        checkpoint = pipeline_state._build_recovery().checkpoint_runtime()
        self.interrupt(checkpoint.isolation, "_stage_paths", enter)
        self.assertEqual((self.state(), self.head(self.root)), ("ship/blocked", reviewed))
        self.interrupt(pipeline_state, "_atomic_write", enter)  # the commit exists, STATE does not name it
        base = self.head(self.root)
        self.assertNotEqual(base, reviewed)
        self.assertEqual(self.state(), "ship/blocked")
        self.assertIn(OFFER, self.pipeline("route")["route"]["offer"])
        enter()
        self.assertEqual(self.head(self.root), base)
        self.assertEqual(self.pipeline("route")["recovery"]["base"], base)
        self.interrupt(Path, "rename", lambda: build_recovery.prepare(self.root))
        self.pipeline("prepare-build-recovery")
        self.pipeline("prepare-build-recovery")
        self.correct("Put SC2 off.")

    def test_decline_interrupted_after_each_step_runs_again(self) -> None:
        self.block_ship()
        review = {path.name: path.read_bytes() for path in (self.root / ".project/review").iterdir()}
        intent = (self.root / INTENT).read_bytes()
        self.enter()
        self.edit(INTENT, (SC2, PUT_OFF))
        git = pipeline_state._run_git

        def no_restore(repo, *args, **options):
            if args[0] == "restore":
                raise KeyboardInterrupt
            return git(repo, *args, **options)

        def decline():
            self.transition("ship", "blocked", DECLINED)

        self.interrupt(Path, "rename", decline)
        with mock.patch.object(pipeline_state, "_run_git", side_effect=no_restore):
            with self.assertRaises(KeyboardInterrupt):
                decline()
        write = pipeline_state._atomic_write

        def no_state(path, content):
            if path.name == "STATE.md":
                raise KeyboardInterrupt
            write(path, content)

        with mock.patch.object(pipeline_state, "_atomic_write", side_effect=no_state):
            with self.assertRaises(KeyboardInterrupt):
                decline()
        self.assertEqual(self.state(), "define/active")
        decline()
        self.assertEqual(self.state(), "ship/blocked")
        self.assertEqual((self.root / INTENT).read_bytes(), intent)
        self.assertEqual({path.name: path.read_bytes() for path in (self.root / ".project/review").iterdir()}, review)
        self.assertEqual(len(list((self.root / ".project/plan").glob("build-recovery-*/declined-intent-*.md"))), 1)

    def test_product_changes_stay_out_of_the_checkpoint(self) -> None:
        head = self.block_ship()
        (self.root / "src/app.py").write_bytes(b"print('other')\n")
        self.refuse_move("define", "active", REQUESTED, "unexpected path beside the blocked final review: src/app.py")
        self.assertEqual(self.head(self.root), head)
        self.assertEqual(run_git(self.root, "diff", "--cached", "--name-only").stdout, "")

    def test_program_keeps_its_own_way(self) -> None:
        self.block_ship()
        for name in ("CHARTER.md", "ROADMAP.md"):
            path = self.root / ".project" / name
            path.write_bytes(b"# Program\n")
            with self.subTest(name=name):
                route = self.pipeline("route")["route"]
                self.assertEqual((route["phase"], route["mode"]), ("plan", "patch"))
                self.assertNotIn("offer", route)
                self.refuse_move("define", "active", REQUESTED, "only a single milestone")
            path.unlink()

    def test_abandoned_integration_keeps_its_patch_plan(self) -> None:
        self.block_ship()
        self.edit(".project/STATE.md", ("final review blocked", "published integration abandoned"))
        route = self.pipeline("route")["route"]
        self.assertEqual((route["phase"], route["mode"]), ("plan", "patch"))
        self.assertNotIn("offer", route)
        self.refuse_move("define", "active", REQUESTED, "an abandoned integration its patch findings")

    def test_unreadable_committed_state_gives_no_offer(self) -> None:
        self.block_ship()
        path = self.root / ".project/STATE.md"
        current = path.read_bytes()
        self.edit(".project/STATE.md", ("branch: gsd-path/M001", "branch: main"))
        self.commit("an older state")
        path.write_bytes(current)
        route = self.pipeline("route")["route"]
        self.assertEqual((route["phase"], route["mode"]), ("plan", "patch"))
        self.assertNotIn("offer", route)

    def test_blocked_build_keeps_its_own_way(self) -> None:
        self.fixture(self.root)
        self.move("build", "blocked", "build blocked: wave 1: the owner changes a criterion")
        self.commit("build: checkpoint blocked build")
        self.assertNotIn("offer", self.pipeline("route")["route"])
        self.refuse_move("define", "active", REQUESTED, "build intent corrections requested")
        self.move("define", "active", "build intent corrections requested")
        self.refuse_move("ship", "blocked", DECLINED, "only an open intent correction of a blocked ship")
        self.move("define", "done", "milestone intent approved")  # as before: no new entry is demanded here
