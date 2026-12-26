"""Completion refuses a build that its last review does not cover, and names the way out.

Each wrong build stands beside its honest twin, and each test runs the command
that a new refusal names until the build completes.
"""

from scripts import _common, archive_milestone, discussion_validate
from tests import test_handoffs
from tests.test_completion_dead_ends import HANDOFFS, RULING, SC1, CompletionCase, run_git

APP = "src/app.py"
CHANGED = "changed the files of the wave"


class ReviewCoversTheCodeTests(CompletionCase):
    """The last review is about the code that is there now, for the files of its wave."""

    def change(self, relative: str, text: str) -> None:
        (self.root / relative).write_bytes(text.encode("utf-8"))
        self.commit(f"change {relative}")

    def reviewed(self, wave: int = 1, cycle: int = 1, verdict: str = "pass") -> None:
        receipt = self.review(self.root, "--wait", "60", wave=wave, cycle=cycle, verdict=verdict)
        self.assertEqual(receipt["status"], verdict, receipt)
        if verdict == "blocked":
            self.commit(f"build: record wave {wave} cycle {cycle} review")

    def test_code_changed_after_the_last_pass(self) -> None:
        self.fixture(self.root)
        self.land()
        self.reviewed()
        self.change("notes.txt", "bookkeeping\n")
        self.reviewed(cycle=2)
        twice = self.head(self.root)
        self.change(APP, "print('wrong')\n")
        self.assertIn(CHANGED, self.gate(".project/review/wave-1.cycle2.md").stderr)
        self.follow(self.assert_refused(CHANGED))
        self.assert_completes([3])
        # The honest twin: a second review of the same code, and an unrelated commit after it.
        self.go_back(twice)
        self.change("notes.txt", "more bookkeeping\n")
        self.assert_completes([2])

    def test_replaced_or_deleted_review(self) -> None:
        self.fixture(self.root)
        self.land()
        self.reviewed()
        self.reviewed(cycle=2, verdict="blocked")
        blocked = self.head(self.root)
        last = ".project/review/wave-1.cycle2.md"
        self.assertIn("replaced or changed a recorded review", self.gate(self.write_review(2)).stderr)
        self.commit("replace the blocked review")
        self.follow(self.assert_refused("replaced or changed a recorded review"))
        self.assert_completes([3])
        self.go_back(blocked)
        (self.root / last).unlink()
        self.commit("delete the blocked review")
        self.assertIn("cycle 2 is missing", self.gate(".project/review/wave-1.cycle1.md").stderr)
        self.follow(self.assert_refused("cycle 2 is missing"))
        self.assert_refused("wave 1 is still unfinished")
        self.reviewed(cycle=3)
        self.assert_completes([3])

    def test_later_wave_on_the_same_file(self) -> None:
        self.fixture(self.root, wave_t002=2, files_t002=APP)
        self.edit("fake_coder.py", ('"print(\'hello\')\\n"', 'f"print(\'hello\')  # {task_id}\\n"'))
        self.commit("the stand-in coder signs its work")
        self.land()
        self.reviewed()
        self.land(2)
        self.assertIn("T002", (self.root / APP).read_text(encoding="utf-8"))
        self.reviewed(wave=2)
        done = self.head(self.root)
        self.assert_completes([1, 1])
        self.go_back(done)
        self.change(APP, "print('wrong')\n")
        self.follow(self.assert_refused("wave-1.cycle1.md is older than"))
        self.follow(self.assert_refused("wave-2.cycle1.md is older than"))
        self.assert_completes([2, 2])

    def test_task_withdrawn_after_it_landed(self) -> None:
        self.fixture(self.root, wave_t002=2)
        self.own_both_criteria()
        self.edit(".project/tasks/T002-demo.md", ("- SC2", "- None"))
        self.commit("plan: T001 owns both criteria")
        self.land()
        self.reviewed()
        self.land(2)
        self.withdraw()
        self.commit("build: withdraw T002")
        withdrawn = self.head(self.root)
        for name in ("kept", "removed"):
            with self.subTest(code=name):
                self.go_back(withdrawn)
                if name == "removed":
                    run_git(self.root, "rm", "-q", "tests/test_app.py")
                    self.commit("remove the withdrawn work")
                self.follow(self.assert_refused("wave 2 has no review cycle"))
                review = (self.root / ".project/review/wave-2.cycle1.md").read_text(encoding="utf-8")
                self.assertIn("## T002 — ", review)
                self.assert_completes([1, 1])

    def test_review_from_before_the_withdrawal(self) -> None:
        self.fixture(self.root)
        self.own_both_criteria()
        self.edit(".project/tasks/T002-demo.md", ("- SC2", "- None"))
        self.commit("plan: T001 owns both criteria")
        self.land()
        self.reviewed()
        self.withdraw()
        self.commit("build: withdraw T002")
        withdrawn = self.head(self.root)
        self.follow(self.assert_refused("older than the withdrawal of T002"))
        self.assert_completes([2])
        self.go_back(withdrawn)
        self.write_review(2, ("T001",))
        self.commit("review without the withdrawn task")
        self.follow(self.assert_refused("must review exactly T001, T002"))
        self.assert_completes([3])

    def test_ruling_without_real_words(self) -> None:
        task = "# T002\n\n## Log\n\n- Withdrawn — 2026-12-11: {}\n"
        for ruling, counts in (
            ("   ", 0), ("<owner ruling verbatim>", 0), ("owner ruling: <owner ruling verbatim>", 0),
            ('"..."', 0), ("none", 0), ("TBD", 0), ("drop it", 1), ("owner ruling: drop `<v>`", 1), ("取消", 1),
        ):
            with self.subTest(ruling=ruling):
                self.assertEqual(len(_common.withdrawn_citations(task.format(ruling))), counts)
        self.fixture(self.root, state=("plan", "active"))
        self.own_both_criteria()
        self.withdraw(ruling="- Withdrawn — 2026-12-11: <owner ruling verbatim>\n")
        self.assertIn("citation", self.cli(HANDOFFS, "plan").stderr)
        test_handoffs.HandoffValidationTests().write_state(self.root, "build", "active")
        self.commit("build: start with a plan that an older version approved")
        self.assertIn("withdrawn without an owner citation", self.gate(self.write_review(1, ("T001",))).stderr)
        with self.assertRaisesRegex(archive_milestone.ArchiveError, "with the owner's real words"):
            discussion_validate.review_cycle_counts(self.root / ".project")
        (self.root / ".project/review/wave-1.cycle1.md").unlink()
        path = self.root / ".project/tasks/T002-demo.md"
        path.write_bytes(path.read_bytes() + RULING.encode("utf-8"))
        self.commit("build: record the ruling of the owner")
        self.land()
        self.reviewed()
        self.assert_completes([1])

    def test_review_of_another_milestone_as_a_backup(self) -> None:
        self.fixture(self.root)
        self.land()
        landed = self.head(self.root)
        source = self.write_review(1)
        self.commit("another milestone reviews its own code")
        foreign = self.head(self.root)
        content = (self.root / source).read_bytes()
        self.go_back(landed)
        backup = self.root / f".project/plan/build-recovery-{foreign}/review/wave-1.cycle1.md"
        backup.parent.mkdir(parents=True)
        backup.write_bytes(content)
        last = self.write_review(2)
        self.commit("build: record wave 1 cycle 2 review")
        self.assertIn("cycle 1 is missing", self.gate(last).stderr)
        self.follow(self.assert_refused("cycle 1 is missing"))
        self.assert_completes([2])

    def test_faulty_recorded_review_is_replaced_by_a_new_cycle(self) -> None:
        # The gate refuses each fault that completion refuses.
        self.fixture(self.root)
        self.land()
        landed = self.head(self.root)
        for name, old, new, reason in (
            ("heading", "# Review — wave 1, cycle 1", "# Wave 1 review, cycle 1", "heading does not match"),
            ("claim", f"- ✅ {SC1}", "- ✅ observation with no claim", "does not account for"),
            ("lens", "Depth: full", "Depth: full\nLens: contract", "must not declare a review lens"),
        ):
            with self.subTest(name):
                self.go_back(landed)
                review = self.write_review(1)
                self.edit(review, (old, new))
                self.commit("build: record wave 1 cycle 1 review")
                self.assertIn(reason, self.gate(review).stderr)
                self.follow(self.assert_refused(reason))
                if name == "heading":  # the same command solves each of them
                    self.assert_completes([2])

    def test_deep_cycle_without_one_lens(self) -> None:
        self.fixture(self.root)
        self.edit(".project/plan/PLAN.md", ("Review depth: full", "Review depth: deep"))
        self.commit("plan: deep review")
        self.land()
        self.reviewed()
        run_git(self.root, "rm", "-q", ".project/review/wave-1.cycle1.adversarial.md")
        self.commit("lose one lens")
        self.follow(self.assert_refused("requires contract and adversarial reviews"))
        self.assert_completes([2])
