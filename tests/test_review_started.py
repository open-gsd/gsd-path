"""The last started review cycle decides, also when its report was never accepted.

The driver commits a start record before it starts a reviewer. A newer review
that was refused, crashed or left no file must not let an older pass count, and
the same command must be the way out.
"""

import json
import shutil
import sys
import textwrap
import unittest
from pathlib import Path

from tests.test_completion_dead_ends import ARCHIVE, PROJECT_ROOT, CompletionCase, dispatch_driver, run_git

REVIEW = ".project/review/wave-{}.cycle{}{}"
NOT_ACCEPTED = "wave 1 cycle 2 was started and has no accepted review"
OTHER = "its reviewers saw other product files"

# Runs the stand-in reviewer and spoils its report, or ends without one.
ODD_REVIEWER = textwrap.dedent(
    """
    import re, subprocess, sys
    from pathlib import Path
    how, brief = sys.argv[1], sys.stdin.buffer.read()
    if how == "crash":
        sys.exit(1)
    if how == "silent":
        sys.exit(0)
    subprocess.run([sys.executable, str(Path(__file__).with_name("fake_reviewer.py"))], input=brief, check=True)
    staged = Path(re.search(r"(?m)^Write exactly this output file: (.+)$", brief.decode("utf-8")).group(1))
    text = staged.read_bytes().decode("utf-8")
    label = {"verdict": "Wave verdict:", "cycle": "Cycle:", "adversarial": "Lens: adversarial"}[how]
    staged.write_bytes(re.sub(rf"(?m)^({label}.*)$", r"\\1\\n\\1", text).encode("utf-8"))
    """
)


class StartedCase(CompletionCase):
    def fixture(self, root: Path, **options) -> str:
        super().fixture(root, **options)
        (root / "odd_reviewer.py").write_bytes(ODD_REVIEWER.encode("utf-8"))
        self.commit("a reviewer with faults")
        return self.head(root)

    def odd_review(self, how: str, *, cycle: int = 1, verdict: str = "pass", wait: tuple = ("--wait", "60")) -> dict:
        return self.review(self.root, *wait, "--child-command", f"{sys.executable} {self.root / 'odd_reviewer.py'} {how}",
                           cycle=cycle, verdict=verdict)

    def passed(self, wave: int = 1, cycle: int = 1) -> None:
        receipt = self.review(self.root, "--wait", "60", wave=wave, cycle=cycle)
        self.assertEqual(receipt["status"], "pass", receipt)

    def reason(self, receipt: dict) -> str:
        self.assertEqual(receipt["status"], "blocked", receipt)
        return receipt["blocked"][-1]["reason"]

    def attempts(self, cycle: int, lens: str = "") -> int:
        folder = dispatch_driver.records_root(self.root) / "reviews" / f"review_wave_1_cycle_{cycle}{lens}"
        return len(list(folder.glob("attempt-*")))

    def tracked(self) -> list:
        return [Path(path).name for path in run_git(self.root, "ls-files", ".project/review").stdout.split()]

    def record(self, wave: int = 1, cycle: int = 1) -> dict:
        return json.loads((self.root / REVIEW.format(wave, cycle, ".started.json")).read_text(encoding="utf-8"))

    def note(self, text: str) -> str:
        (self.root / "notes.txt").write_bytes(f"{text}\n".encode("utf-8"))
        run_git(self.root, "add", "notes.txt")
        run_git(self.root, "commit", "-qm", "notes")
        return self.head(self.root)

    def missed_then_refused(self) -> str:
        """Wrong code, a pass that missed it, and a newer review that found it and was refused for its form.

        Returns the commit that landed the wrong code.
        """
        self.fixture(self.root)
        self.edit("fake_coder.py", ("print('hello')", "print('wrong')"))
        self.commit("the coder is wrong")
        self.land()
        landed = self.head(self.root)
        self.passed()
        self.assertEqual(self.tracked(), ["wave-1.cycle1.md", "wave-1.cycle1.started.json"])
        self.note("bookkeeping")
        self.assertIn("run a new cycle", self.reason(self.review(self.root, "--wait", "60")))
        self.assertIn("exactly one `Wave verdict:` line", self.reason(self.odd_review("verdict", cycle=2, verdict="blocked")))
        self.assertIn("wave-1.cycle2.started.json", self.tracked())
        self.assertNotIn("wave-1.cycle2.md", self.tracked())
        return landed


class StartedReviewTests(StartedCase):
    def test_refused_review_after_a_pass(self) -> None:
        self.missed_then_refused()
        gate = self.gate(REVIEW.format(1, 1, ".md"))
        self.assertIs(json.loads(gate.stdout)["superseded"], True)
        self.assertIn("--cycle 2 ", self.assert_refused(NOT_ACCEPTED))
        head = self.head(self.root)
        self.assertIn("--cycle 2 ", self.reason(self.review(self.root, "--wait", "60", cycle=3)))
        self.assertEqual(self.head(self.root), head)
        receipt = self.review(self.root, "--wait", "60", cycle=2, verdict="blocked")
        self.assertEqual((receipt["status"], self.attempts(2)), ("blocked", 2), receipt)
        findings = json.dumps(receipt["findings"])
        self.assertTrue("T001" in findings and "sc1" in findings, findings)
        brief = next((dispatch_driver.records_root(self.root) / "reviews").glob("*cycle_2/attempt-2/brief.md"))
        self.assertIn("was not accepted: wave-1.cycle2.md must have exactly one", brief.read_text(encoding="utf-8"))
        kept = brief.parent.with_name("attempt-1") / "refused.md"
        self.assertEqual(kept.read_text(encoding="utf-8").count("Wave verdict: blocked"), 2)
        self.commit("build: record wave 1 cycle 2 review")
        self.assert_refused("wave 1 is still unfinished")
        self.move("ship", "active", "build done; final review pending")
        self.write_final_reviews()
        prepared = self.cli(ARCHIVE, "prepare", "--slug", "demo")
        self.assertIn("last review cycle for wave 1 did not pass", prepared.stderr)
        self.assertTrue((self.root / REVIEW.format(1, 1, ".md")).is_file())

    def test_the_same_command_is_the_way_out(self) -> None:
        self.fixture(self.root)
        self.land()
        self.assertIn("exactly one `Wave verdict:` line", self.reason(self.odd_review("verdict")))
        started = self.head(self.root)
        self.follow(self.assert_refused("wave 1 cycle 1 was started and has no accepted review"))
        # The second attempt got the same product files, so only the review is a new commit.
        self.assertEqual((self.attempts(1), run_git(self.root, "rev-parse", "HEAD^").stdout.strip()), (2, started))
        passed = self.head(self.root)
        self.assert_completes([1])
        for how, reason in (("cycle", "exactly one `Cycle:` line"), ("crash", "reviewer child exited 1"),
                            ("silent", "reviewer wrote no review file")):
            with self.subTest(how):
                self.go_back(passed)
                self.assertIn(reason, self.reason(self.odd_review(how, cycle=2, verdict="blocked")))
                refusal = self.assert_refused(NOT_ACCEPTED)
        self.follow(refusal)
        self.assert_completes([2])

    def test_another_wave_lands_during_the_review(self) -> None:
        self.fixture(self.root, wave_t002=2)
        self.land()
        self.passed()
        self.assertEqual(self.review(self.root, cycle=2)["status"], "in-flight")
        before = self.record(cycle=2)
        self.land(2)
        self.reason(self.review(self.root, "--wait", "60", cycle=2))
        self.passed(wave=2)
        self.follow(self.assert_refused(NOT_ACCEPTED))
        self.assertNotEqual(self.record(cycle=2), before)
        self.assertEqual(self.attempts(2), 2)
        self.assert_completes([2, 1])

    def test_clone_and_rebase_keep_the_answer(self) -> None:
        landed = self.missed_then_refused()
        refused = self.head(self.root)
        self.go_back(landed)
        other = self.note("another branch")
        run_git(self.root, "reset", "-q", "--hard", refused)
        clone = self.root.with_name("clone")
        run_git(self.root.parent, "clone", "-q", str(self.root), str(clone))
        # notes.txt differs on both sides, so the rebase takes the version of the build.
        run_git(self.root, "rebase", "-q", "-X", "theirs", "--onto", other, landed)
        self.assert_refused(NOT_ACCEPTED)
        self.root = clone
        for name, value in (("user.name", "Test"), ("user.email", "test@example.test"), ("gc.autoDetach", "false")):
            run_git(clone, "config", name, value)
        self.assert_refused(NOT_ACCEPTED)
        self.review(self.root, "--wait", "60", cycle=2, verdict="blocked")
        self.assertEqual(self.attempts(2), 1)

    def test_deep_cycle_with_one_refused_lens(self) -> None:
        self.fixture(self.root)
        self.edit(".project/plan/PLAN.md", ("Review depth: full", "Review depth: deep"))
        self.commit("plan: deep review")
        self.land()
        landed = self.head(self.root)
        for name, contract in (("same HEAD", 1), ("HEAD moved", 2)):
            with self.subTest(name):
                self.go_back(landed)
                self.assertIn("exactly one `Lens:` line", self.reason(self.odd_review("adversarial")))
                if name == "HEAD moved":
                    self.note("between two attempts")
                self.passed()
                self.assertEqual((self.attempts(1, "_contract"), self.attempts(1, "_adversarial")), (contract, 2))
                self.assertIn(OTHER, self.wrong_code())
        self.go_back(landed)
        self.odd_review("adversarial")
        review = REVIEW.format(1, 1, ".contract.md")
        self.commit("record one lens by hand")
        self.assertIn("--cycle 2 ", self.reason(self.review(self.root, "--wait", "60")))
        self.assertTrue((self.root / review).is_file())
        self.passed(cycle=2)
        self.assert_completes([2])

    def wrong_code(self) -> str:
        (self.root / "src/app.py").write_bytes(b"print('wrong')\n")
        self.commit("change the code")
        return self.assert_refused(OTHER)

    def test_unaccepted_cycle_in_an_archive(self) -> None:
        self.fixture(self.root)
        self.land()
        self.passed()
        done = self.driver(self.root, "complete")
        self.assertEqual(done["status"], "done", done)
        self.write_final_reviews()
        record = self.root / REVIEW.format(1, 2, ".started.json")
        record.write_text(json.dumps(dict(self.record(), cycle=2)), encoding="utf-8")
        prepared = self.cli(ARCHIVE, "prepare", "--slug", "demo")
        self.assertIn(NOT_ACCEPTED, prepared.stderr)
        self.assertTrue(record.is_file())
        text = record.read_bytes()
        record.unlink()
        self.archive()
        archive = next((self.root / ".project/archive").iterdir())
        (archive / "review" / record.name).write_bytes(text)
        self.assertIn(NOT_ACCEPTED, self.cli(ARCHIVE, "render-manifest").stderr)

    def test_a_refused_start_leaves_no_record(self) -> None:
        self.fixture(self.root)
        self.land()
        self.passed()
        self.assertEqual(self.driver(self.root, "complete")["status"], "done")
        self.assertIn("STATE is ship/active", self.reason(self.review(self.root, "--wait", "60", cycle=2)))
        self.assertEqual(run_git(self.root, "status", "--porcelain").stdout, "")
        self.archive()

    def test_recovery_sets_the_record_aside_with_the_review(self) -> None:
        self.fixture(self.root)
        self.land()
        self.passed()
        self.move("build", "blocked", "plan defect requires repair")
        self.commit("build: checkpoint blocked build")
        base = self.head(self.root)
        self.move("plan", "active", "build plan repair requested")
        backup = Path(self.pipeline("prepare-build-recovery")["path"])
        names = {"wave-1.cycle1.md", "wave-1.cycle1.started.json"}
        self.assertEqual({path.name for path in backup.iterdir()}, names)
        self.assertEqual(list((self.root / ".project/review").iterdir()), [])
        # Another cap changes nothing that the review judged, so approval brings both files back.
        self.edit(".project/plan/PLAN.md", ("- max_review_cycles: 3", "- max_review_cycles: 4"))
        approved = self.pipeline("approve", "--kind", "plan", "--expected-head", base)
        self.assertEqual(approved["recovery_reviews"]["restored"], [1])
        self.assertEqual({path.name for path in (self.root / ".project/review").iterdir()}, names)
        self.move("build", "active", "build started")
        self.commit("build: start repaired milestone")
        self.assert_completes([1])


class PinnedGateTests(StartedCase):
    def test_older_gate_gets_no_record(self) -> None:
        # Like 1.7.1: no start_review, and the name of a record is not a wave artifact.
        runtime = self.root / "older"
        shutil.copytree(PROJECT_ROOT / "scripts", runtime, ignore=shutil.ignore_patterns("__pycache__", "dev"))
        for name, old, new in (
            ("check_handoffs.py", "def start_review(", "def _not_in_this_version("),
            ("archive_milestone.py", "            and WAVE_START_PATTERN.fullmatch(path.name) is None\n", ""),
        ):
            source = (runtime / name).read_text(encoding="utf-8")
            self.assertEqual(source.count(old), 1)
            (runtime / name).write_bytes(source.replace(old, new).encode("utf-8"))
        self.root = self.root / "project"
        self.root.mkdir()
        self.fixture(self.root)
        self.land()
        (self.root / ".gsd-path").mkdir()
        (self.root / ".gsd-path/runtime.json").write_text("{}", encoding="utf-8")
        (self.root / ".gsd-path/status_runtime.py").write_text(f"print({str(runtime)!r})\n", encoding="utf-8")
        run_git(self.root, "add", "-f", ".gsd-path")
        run_git(self.root, "commit", "-qm", "pin an older runtime")
        self.reason(self.odd_review("verdict"))
        self.passed()
        self.assertEqual(self.tracked(), ["wave-1.cycle1.md"])
        self.reason(self.odd_review("verdict", cycle=2))
        self.assertEqual(self.driver(self.root, "complete")["status"], "done")


if __name__ == "__main__":
    unittest.main()
