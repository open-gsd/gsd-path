"""A review counts only for the product files that its reviewers saw.

Each test uses the real commands. A rebase, a cherry-pick and an amended commit
put a review on top of code that nobody reviewed; the honest twins bring no
change to a file that a task of the wave names.
"""

import re

from scripts import check_handoffs
from tests.test_completion_dead_ends import ARCHIVE, CompletionCase, run_git

APP = "src/app.py"
REVIEW = ".project/review/wave-1.cycle1.md"
FIELD = "Product fingerprint: "
OTHER = "its reviewers saw other product files"


class ReviewFingerprintTests(CompletionCase):
    def reviewed(self) -> tuple:
        """A landed wave with a passing driver review: the commits (review base, review)."""
        self.fixture(self.root)
        self.land()
        base = self.head(self.root)
        receipt = self.review(self.root, "--wait", "60")
        self.assertEqual(receipt["status"], "pass", receipt)
        return base, self.head(self.root)

    def change(self, relative: str, text: str) -> None:
        (self.root / relative).write_bytes(text.encode("utf-8"))
        self.commit(f"change {relative}")

    def replay(self, base: str, review: str, *, onto: str, text: str = "changed\n", pick: bool = False) -> None:
        """Put the review commit on top of a change that came after the review base."""
        self.go_back(base)
        self.change(onto, text)
        changed = self.head(self.root)
        if pick:
            run_git(self.root, "cherry-pick", review)
            return
        run_git(self.root, "reset", "-q", "--hard", review)
        run_git(self.root, "rebase", "-q", "--onto", changed, base)
        self.assertEqual(run_git(self.root, "rev-parse", "HEAD^").stdout.strip(), changed)

    def assert_both_refuse(self, reason: str) -> str:
        gate = self.gate(REVIEW)
        self.assertNotEqual(gate.returncode, 0, gate.stdout)
        self.assertIn(reason, gate.stderr)
        return self.assert_refused(reason)

    def test_review_on_top_of_other_code(self) -> None:
        base, review = self.reviewed()
        wrong = "print('wrong')\n"
        for name in ("rebase", "cherry-pick", "amend"):
            with self.subTest(name):
                if name == "amend":
                    self.go_back(review)
                    (self.root / APP).write_bytes(wrong.encode("utf-8"))
                    run_git(self.root, "commit", "-qa", "--amend", "--no-edit")
                else:
                    self.replay(base, review, onto=APP, text=wrong, pick=name == "cherry-pick")
                refusal = self.assert_both_refuse(OTHER)
        self.follow(refusal)
        self.assert_completes([2])

    def test_review_on_top_of_notes(self) -> None:
        base, review = self.reviewed()
        self.replay(base, review, onto=".project/notes.md", pick=True)
        self.pass_gate(REVIEW)
        # The accepted limit: a changed file that no task of the wave names.
        self.replay(base, review, onto="notes.txt")
        self.pass_gate(REVIEW)
        self.assert_completes([1])

    def test_edited_or_removed_fingerprint(self) -> None:
        _base, review = self.reviewed()
        text = (self.root / REVIEW).read_text(encoding="utf-8")
        line = re.search(rf"(?m)^{FIELD}([0-9a-f]{{64}})\n", text)
        self.assertIsNotNone(line, text)
        self.assertIn(line[0].strip(), run_git(self.root, "show", "-s", "--format=%B").stdout)
        field = "exactly one `Product fingerprint:` line"
        for name, new, amended, reason in (
            ("edited", f"{FIELD}{'0' * 64}\n", True, "does not have the `Product fingerprint:` line"),
            ("removed", "", True, "does not have the `Product fingerprint:` line"),
            ("removed later", "", False, "replaced or changed a recorded review"),
            ("no value", f"{FIELD}abc\n", True, "is not a value that the driver writes"),
            ("twice", line[0] * 2, True, field),
            ("in a comment", f"<!--\n{line[0]}-->\n", True, field),
        ):
            with self.subTest(name):
                self.go_back(review)
                self.edit(REVIEW, (line[0], new))
                run_git(self.root, "commit", "-qa", *(("--amend", "--no-edit") if amended else ("-m", "edit it")))
                refusal = self.assert_both_refuse(reason)
        self.follow(refusal)
        self.assert_completes([2])

    def test_state_that_the_branch_does_not_hold(self) -> None:
        # Without the line in the commit message, only the search for the state can answer.
        _base, review = self.reviewed()
        text = (self.root / REVIEW).read_text(encoding="utf-8")
        self.edit(REVIEW, (re.search(rf"{FIELD}(\S+)", text)[1], "0" * 64))
        run_git(self.root, "commit", "-qa", "--amend", "-m", "build: record wave 1 cycle 1 review")
        self.assert_both_refuse(OTHER)
        self.go_back(review)
        self.assertRaisesRegex(check_handoffs.HandoffError, "cannot read the product files",
                               check_handoffs.product_fingerprint, self.root, "0" * 40)

    def test_review_without_a_fingerprint(self) -> None:
        # A project that an older version reviewed goes on, and new code still stops it.
        self.fixture(self.root)
        self.land()
        self.pass_gate(self.write_review(1))
        self.commit("build: record wave 1 cycle 1 review")
        old = self.head(self.root)
        self.assert_completes([1])
        self.go_back(old)
        self.change(APP, "print('wrong')\n")
        self.follow(self.assert_both_refuse("is older than commit"))
        self.assertIn(FIELD, (self.root / REVIEW.replace("cycle1", "cycle2")).read_text(encoding="utf-8"))
        self.assert_completes([2])

    def test_fields_that_decide_stand_once(self) -> None:
        self.fixture(self.root)
        self.land()
        landed = self.head(self.root)
        heading = "# Review — wave 1, cycle 1"
        for name, old, new, reason in (
            ("two verdicts", "Wave verdict: pass", "Wave verdict: pass\nWave verdict: blocked", "`Wave verdict:`"),
            ("a pass in a comment", "Wave verdict: pass", "<!--\nWave verdict: pass\n-->\nWave verdict: blocked",
             "`Wave verdict:`"),
            ("only in a comment", "Wave verdict: pass", "<!-- Wave verdict: pass -->", "`Wave verdict:`"),
            ("after an open comment", "Wave verdict: pass", "<!-- open\nWave verdict: pass", "`Cycle:`"),
            ("indented", "Wave verdict: pass", "Wave verdict: pass\n  Wave verdict: blocked", "`Wave verdict:`"),
            ("two cycles", "\nCycle: 1", "\nCycle: 1\nCycle: 2", "`Cycle:`"),
            ("two waves", heading, f"{heading}\n# Review — wave 2, cycle 1", "`# Review — wave 1, cycle 1`"),
            ("wave in a comment", heading, f"<!--\n{heading}\n-->", "`# Review — wave 1, cycle 1`"),
        ):
            with self.subTest(name):
                self.go_back(landed)
                self.write_review(1)
                self.edit(REVIEW, (old, new))
                self.commit("build: record wave 1 cycle 1 review")
                refusal = self.assert_both_refuse(reason)
                self.assertIn("outside comments", refusal)
        self.follow(refusal)
        self.assert_completes([2])

    def test_archive_of_other_code(self) -> None:
        base, review = self.reviewed()
        receipt = self.driver(self.root, "complete")
        self.assertEqual(receipt["status"], "done", receipt)
        done = self.head(self.root)
        self.go_back(base)
        self.change(APP, "print('wrong')\n")
        changed = self.head(self.root)
        run_git(self.root, "reset", "-q", "--hard", done)
        run_git(self.root, "rebase", "-q", "--onto", changed, base)
        self.write_final_reviews()
        prepared = self.cli(ARCHIVE, "prepare", "--slug", "demo")
        self.assertNotEqual(prepared.returncode, 0, prepared.stdout)
        self.assertIn(OTHER, prepared.stderr)
        self.assertTrue((self.root / REVIEW).is_file())
        # Nothing moved, so the command of the refusal still works. The final reviews wait uncommitted.
        for name in ("FINAL.md", "final-gap-1.md"):
            (self.root / ".project/review" / name).unlink()
        command = re.search(r"`git (revert [^`]+)`", prepared.stderr)
        self.assertIsNotNone(command, prepared.stderr)
        run_git(self.root, *command[1].split())
        self.archive()
