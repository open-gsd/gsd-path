"""A review counts only for the product files that its reviewers saw.

Each test uses the real commands. A rebase, a cherry-pick and an amended commit
put a review on top of code that nobody reviewed; the honest twins bring no
change to a file that a task of the wave names. The start record of the cycle
names those product files.
"""

import json
import re

from scripts import check_handoffs
from tests.test_completion_dead_ends import ARCHIVE, CompletionCase, run_git

APP = "src/app.py"
REVIEW = ".project/review/wave-1.cycle1.md"
RECORD = ".project/review/wave-1.cycle1.started.json"
OTHER = "its reviewers saw other product files"


class ReviewFingerprintTests(CompletionCase):
    def reviewed(self) -> tuple:
        """A landed wave with a passing driver review: the commits (landing, review)."""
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
            run_git(self.root, "cherry-pick", f"{base}..{review}")
            return
        run_git(self.root, "reset", "-q", "--hard", review)
        run_git(self.root, "rebase", "-q", "--onto", changed, base)
        self.assertEqual(run_git(self.root, "rev-parse", "HEAD~2").stdout.strip(), changed)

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
        for limit in ("notes.txt", "generated.py"):
            self.replay(base, review, onto=limit)
            self.pass_gate(REVIEW)
        self.assert_completes([1])

    def test_edited_or_removed_record(self) -> None:
        _base, review = self.reviewed()
        record = json.loads((self.root / RECORD).read_text(encoding="utf-8"))
        self.assertEqual((record["wave"], record["cycle"]), (1, 1))
        self.assertEqual(record["fingerprint"], check_handoffs.product_fingerprint(self.root, "HEAD"))
        self.assertNotIn(record["fingerprint"], (self.root / REVIEW).read_text(encoding="utf-8"))
        faulty = "is not a start record that the driver writes"
        for name, text, reason in (
            ("another state", json.dumps(dict(record, fingerprint="0" * 64)), OTHER),
            ("another cycle", json.dumps(dict(record, cycle=2)), faulty),
            ("no value", json.dumps(dict(record, fingerprint="abc")), faulty),
            ("no field", json.dumps({"wave": 1, "cycle": 1}), faulty),
            ("a list", "[]", faulty),
            ("no JSON", "started\n", faulty),
        ):
            with self.subTest(name):
                self.go_back(review)
                (self.root / RECORD).write_text(text, encoding="utf-8")
                self.commit("edit the record")
                refusal = self.assert_both_refuse(reason)
        self.follow(refusal)
        self.assert_completes([2])
        # Without its record a review counts by its file alone, like one of an older version.
        self.go_back(review)
        (self.root / RECORD).unlink()
        self.commit("remove the record")
        self.assert_completes([1])

    def test_state_that_cannot_be_read(self) -> None:
        self.fixture(self.root)
        self.assertRaisesRegex(check_handoffs.HandoffError, "cannot read the product files",
                               check_handoffs.product_fingerprint, self.root, "0" * 40)

    def test_review_without_a_record(self) -> None:
        # A project that an older version reviewed goes on as before; its next review gets a record.
        self.fixture(self.root)
        self.land()
        self.pass_gate(self.write_review(1))
        self.commit("build: record wave 1 cycle 1 review")
        old = self.head(self.root)
        self.assert_completes([1])
        self.go_back(old)
        self.change(APP, "print('better')\n")
        self.pass_gate(REVIEW)
        self.assertEqual(self.review(self.root, "--wait", "60", cycle=2)["status"], "pass")
        self.change(APP, "print('wrong')\n")
        self.follow(self.assert_refused(OTHER))
        self.assert_completes([3])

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
