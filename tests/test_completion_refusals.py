"""Completion still refuses a wave without a passing review of its own, also after a plan repair."""

import json
import tempfile
from pathlib import Path

from scripts import archive_milestone, discussion_validate
from tests.test_completion_dead_ends import CompletionCase


class CompletionStillRefusesTests(CompletionCase):
    """The real faults that no later gate would catch."""

    def test_review_faults(self) -> None:
        both = ("T001", "T002")
        blocked_then_pass = ((1, both, "blocked"), (2, both, "pass"))
        order = "must review exactly T001, T002 in task id order"
        cases = (
            ("unreviewed live task", ((1, both, "blocked"), (2, ("T001",), "pass")), (), order),
            ("missing cycle", ((2, both, "pass"),), (), "review cycles for wave 1 are not contiguous"),
            ("blocked last cycle", ((1, both, "pass"), (2, both, "blocked")), (), "wave 1 is still unfinished"),
            ("wrong task", blocked_then_pass, ("2", "## T001 —", "## T009 —"), order),
            ("wrong cycle", blocked_then_pass, ("2", "Cycle: 2", "Cycle: 1"), "Cycle field does not match"),
            ("no evidence", blocked_then_pass, ("2", "- ✅ ", "- "), "T001 lacks pass evidence"),
            ("failed task", blocked_then_pass, ("2", "T002: pass", "T002: fail"), "T002 lacks fail evidence"),
        )
        self.fixture(self.root)
        self.land()
        landed = self.head(self.root)
        for name, cycles, change, reason in cases:
            with self.subTest(name):
                self.go_back(landed)
                last = [self.write_review(cycle, tasks, verdict=verdict) for cycle, tasks, verdict in cycles][-1]
                if change:
                    cycle, before, after = change
                    self.edit(f".project/review/wave-1.cycle{cycle}.md", (before, after))
                self.commit(name)
                self.assert_refused(reason)
                if name != "blocked last cycle":
                    self.assertEqual(self.gate(last).returncode, 1)
                else:
                    with self.assertRaisesRegex(archive_milestone.ArchiveError, "wave 1 did not pass"):
                        discussion_validate.review_cycle_counts(self.root / ".project")

    def test_unreviewed_live_wave_beside_a_withdrawn_task(self) -> None:
        self.fixture(self.root)
        self.own_both_criteria()
        self.withdraw()
        self.commit("plan: withdraw T002")
        self.land()
        self.follow(self.assert_refused("wave 1 has no review cycle"))
        self.assert_completes([1])

    def test_withdrawal_without_the_words_of_the_owner(self) -> None:
        for wave in (1, 2):
            with self.subTest(wave=wave), tempfile.TemporaryDirectory() as directory:
                self.root = Path(directory).resolve() / "repo"
                self.root.mkdir()
                self.fixture(self.root, wave_t002=wave)
                self.own_both_criteria()
                self.edit(".project/tasks/T002-demo.md", ("- SC2", "- None"))
                self.commit("plan: T001 owns both criteria")
                self.land()
                self.write_review(1, ("T001",))
                self.withdraw(ruling="- dropped by the orchestrator\n")
                self.commit("build: withdraw T002 without a ruling")
                if wave == 1:
                    self.assertIn("withdrawn without an owner citation",
                                  self.gate(".project/review/wave-1.cycle1.md").stderr)
                self.assert_refused("T002 is withdrawn without an owner citation")

    def test_unfilled_template_title(self) -> None:
        change = ("title: Demo task T001", "title: <imperative, specific>")
        self.fixture(self.root)
        self.edit(".project/tasks/T001-demo.md", change)
        self.commit("plan: title an older plan gate accepted")
        refused = self.round(self.root, "--wait", "60")
        self.assertIn("T001 title still contains the placeholder <imperative, specific>", json.dumps(refused))
        self.edit(".project/tasks/T001-demo.md", change[::-1])
        self.commit("plan: correct the title")
        self.land()
        self.edit(".project/tasks/T001-demo.md", change)
        self.write_review(1)
        self.commit("build: record wave 1 cycle 1 review")
        self.assert_refused("T001: done but no landing commit proves it")
        with self.assertRaisesRegex(archive_milestone.ArchiveError, "T001 title still contains the placeholder"):
            discussion_validate.review_cycle_counts(self.root / ".project")


class CompletionAfterPlanRepairTests(CompletionCase):
    """Issue #584: a build recovery sets cycle 1 aside and the new review is cycle 2."""

    def test_re_review_numbered_after_the_set_aside_cycle_completes(self) -> None:
        self.repair()
        self.pass_gate(self.write_review(2))
        self.commit("build: record wave 1 cycle 2 review")
        self.assert_completes([2])

    def test_set_aside_cycle_copied_back_completes(self) -> None:
        backup = self.repair()
        self.pass_gate(self.write_review(2))
        (self.root / ".project/review/wave-1.cycle1.md").write_bytes((backup / "wave-1.cycle1.md").read_bytes())
        self.commit("build: record wave 1 cycle 2 review")
        self.assert_completes([2])

    def test_edited_or_missing_set_aside_cycle_is_refused(self) -> None:
        kept = self.repair() / "wave-1.cycle1.md"
        self.pass_gate(self.write_review(2))
        original = kept.read_bytes()
        kept.write_bytes(original + b"One more line.\n")
        self.assertIn("not contiguous", self.gate(".project/review/wave-1.cycle2.md").stderr)
        self.commit("build: record wave 1 cycle 2 review")
        self.assert_refused("review cycles for wave 1 are not contiguous")
        kept.unlink()
        self.commit("delete the set-aside review")
        self.assert_refused("review cycles for wave 1 are not contiguous")
        kept.write_bytes(original)
        self.commit("restore the set-aside review")
        self.pass_gate(".project/review/wave-1.cycle2.md")
        # Only line ends may differ from the recorded review.
        kept.write_bytes(original.replace(b"\n", b"\r\n"))
        self.pass_gate(".project/review/wave-1.cycle2.md")
        kept.write_bytes(original.rstrip(b"\n"))
        self.assertIn("not contiguous", self.gate(".project/review/wave-1.cycle2.md").stderr)
        self.commit("cut the last line end")
        self.follow(self.assert_refused("cycle 1 is missing"))
        self.assert_completes([2])

    def test_re_review_numbered_from_one_completes(self) -> None:
        self.repair()
        self.pass_gate(self.write_review(1))
        self.commit("build: record wave 1 cycle 1 review")
        self.assert_completes([1])
