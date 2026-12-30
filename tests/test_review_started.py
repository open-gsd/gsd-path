"""The last started review cycle decides, also when its report was never accepted.

The driver commits a start record before it starts a reviewer. A newer review
that was refused, crashed or left no file must not let an older pass count, and
the same command must be the way out.
"""

import json
import os
import shutil
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

from tests.test_completion_dead_ends import ARCHIVE, PIPELINE, PROJECT_ROOT, CompletionCase, dispatch_driver, run_git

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

CANARY = "CANARY outside the project"

# Runs the stand-in reviewer and leaves something else than a good report at its path.
BAD_REPORTER = textwrap.dedent(
    """
    import os, re, shutil, subprocess, sys
    from pathlib import Path
    how, outside, brief = sys.argv[1], Path(sys.argv[2]), sys.stdin.buffer.read()
    subprocess.run([sys.executable, str(Path(__file__).with_name("fake_reviewer.py"))], input=brief, check=True)
    report = Path(re.search(r"(?m)^Write exactly this output file: (.+)$", brief.decode("utf-8")).group(1))
    text = report.read_bytes()
    inside = report.parent.parent / "other"
    if how == "normal":
        report.write_bytes(text.replace(b"Wave verdict: pass", b"Wave verdict: pass\\nWave verdict: pass"))
    elif how == "larger":
        report.write_bytes(text + b"x" * 1024 * 1024)
    elif how.startswith("linked-folder"):
        shutil.copytree(report.parent, inside)
        shutil.rmtree(report.parent)
        target = outside / "review" if how.endswith("outside") else inside
        report.parent.symlink_to(target, target_is_directory=True)
    else:
        report.unlink()
    if how == "link-outside":
        report.symlink_to(outside / "review" / report.name)
    elif how == "link-inside":
        inside.mkdir()
        (inside / report.name).write_bytes(text)
        report.symlink_to(inside / report.name)
    elif how == "folder":
        report.mkdir()
        (report / "file.txt").write_bytes(text)
    elif how == "pipe":
        os.mkfifo(report)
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

    def test_incomplete_deep_cycle_still_dispatches_both_lenses_with_opt_in(self):
        self.land_for_fix_review()
        self.assertIn("reviewer child exited 1", self.reason(self.odd_review("crash")))
        self.assertEqual(self.tracked(), ["wave-1.cycle1.started.json"])
        report = self.write_review(1)
        self.assertIn("requires contract and adversarial", self.gate(report).stderr)
        (self.root / report).unlink()
        self.assertIn("exactly one `Lens:` line", self.reason(self.odd_review("adversarial")))
        self.assertEqual((self.attempts(1, "_contract"), self.attempts(1, "_adversarial")), (2, 2))
        self.commit("record the surviving contract review")
        second = self.review(self.root, "--wait", "60", cycle=2, verdict="blocked")
        self.assertEqual((set(second["lenses"]), second["findings"]["depth"]), ({"contract", "adversarial"}, "deep"), second)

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

    def test_repairs_and_a_started_cycle(self) -> None:
        """Repair limits, a second recovery and an owner's ruling do not hide a started review."""
        cause = "build blocked: wave 1: bad graph"
        repair = ("plan", "active", "build plan repair requested")
        review = self.root / ".project/review"
        pair = {"wave-1.cycle1.md", "wave-1.cycle1.started.json", "wave-1.cycle2.started.json"}

        def block() -> str:
            self.move("build", "blocked", cause)
            self.commit("build: checkpoint blocked build")
            return self.head(self.root)

        def resume(change: tuple, restored: list) -> None:
            names = {path.name for path in review.iterdir()}
            backup = Path(self.pipeline("prepare-build-recovery")["path"])
            self.assertEqual({path.name for path in backup.iterdir()}, names)
            self.edit(".project/plan/PLAN.md", change)
            approved = self.pipeline("approve", "--kind", "plan", "--expected-head", self.head(self.root))
            self.assertEqual(approved["recovery_reviews"]["restored"], restored)
            self.assertEqual({path.name for path in review.iterdir()}, names if restored else set())
            self.move("build", "active", "build started")
            self.commit("build: start repaired milestone")

        self.missed_then_refused()
        block()
        # The computer with the local records of the refused review is lost.
        self.go_back(self.head(self.root))
        self.move(*repair)
        resume(("- max_review_cycles: 3", "- max_review_cycles: 4"), [1])
        self.assertEqual({path.name for path in review.iterdir()}, pair)
        self.assert_refused(NOT_ACCEPTED)

        # The second recovery has a review that was refused again after the first one.
        self.reason(self.odd_review("verdict", cycle=2, verdict="blocked"))
        block()
        moved = self.cli(PIPELINE, "transition", "--expect-phase", "build", "--expect-status", "blocked",
                         "--expect-branch", "gsd-path/M001", "--expect-archive", "null",
                         "--set-phase", "plan", "--set-status", "active", "--event", repair[2])
        self.assertIn("settle dispatch records before recovery", moved.stderr)
        # The same review command settles it, also while the build is blocked.
        self.assertEqual(self.review(self.root, "--wait", "60", cycle=2, verdict="blocked")["status"], "blocked")
        self.commit("build: record wave 1 cycle 2 review")
        self.move(*repair)
        resume(("- max_review_cycles: 4", "- max_review_cycles: 5"), [1])
        self.assertEqual({path.name for path in review.iterdir()}, pair | {"wave-1.cycle2.md"})
        self.assert_refused("wave 1 is still unfinished")

        # The commits of the reviews between the repairs do not reset or spend the count.
        head = block()
        self.assertIn("two repairs for the same fault", self.pipeline("route")["route"]["reason"])
        self.pipeline("renew-repair", "--expected-head", head, "--ruling", "Yes, try the graph once more.")
        resume(("- review_panel: off", "- review_panel: off\n- finding_skeptics: off"), [])
        self.follow(self.assert_refused("wave 1 has no review cycle"))
        self.assert_completes([1])


class RefusedReportTests(StartedCase):
    """A refused report is never copied; its reason stays and the same command starts the reviewer again."""

    def setUp(self) -> None:
        super().setUp()
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.outside = Path(temporary.name).resolve()
        (self.outside / "review").mkdir()
        self.secret = self.outside / "review/wave-1.cycle1.md"
        self.secret.write_text(CANARY, encoding="utf-8")
        try:
            (self.outside / "probe").symlink_to(self.secret)
            self.links = True
        except OSError:
            self.links = False

    def test_a_refused_report_is_never_copied(self) -> None:
        self.fixture(self.root)
        (self.root / "bad_reporter.py").write_bytes(BAD_REPORTER.encode("utf-8"))
        self.commit("a reviewer with bad files")
        self.land()
        landed = self.head(self.root)
        cases = {"normal": "exactly one `Wave verdict:` line", "larger": "report exceeds", "folder": "no review file",
                 "missing": "no review file"}
        if self.links:
            cases.update({"link outside": "not a real file", "link inside": "not a real file",
                          "linked folder outside": "symlink parent", "linked folder inside": "symlink parent"})
        if hasattr(os, "mkfifo"):
            cases["pipe"] = "no review file"
        for name, reason in cases.items():
            with self.subTest(name):
                self.go_back(landed)
                command = f"{sys.executable} {self.root / 'bad_reporter.py'} {name.replace(' ', '-')} {self.outside}"
                refused = self.review(self.root, "--wait", "60", "--child-command", command)
                self.passed()
                records = dispatch_driver.records_root(self.root) / "reviews"
                self.assertEqual(self.attempts(1), 2)
                self.assertEqual(list(records.rglob("refused.md")), [])
                texts = [path.read_text(encoding="utf-8", errors="replace")
                         for path in records.rglob("*") if path.is_file()]
                self.assertFalse([text for text in texts if CANARY in text or "# Review — wave 1, cycle 1" in text])
                self.assertIn(reason, next(records.rglob("attempt-2/brief.md")).read_text(encoding="utf-8"))
                self.assertEqual(self.secret.read_text(encoding="utf-8"), CANARY)
                self.assertIn(reason, self.reason(refused))

    def test_report_swapped_after_the_check(self) -> None:
        if not self.links:
            self.skipTest("this computer makes no links")
        check = dispatch_driver.isolation._real_file
        for name in ("file", "folder", "sidecar"):
            with self.subTest(name):
                sidecar = self.outside / f"sidecar-{name}"
                report = sidecar / REVIEW.format(1, 1, ".md")
                report.parent.mkdir(parents=True)
                report.write_bytes(b"real\n")
                self.assertEqual(dispatch_driver.read_report(sidecar, REVIEW.format(1, 1, ".md")), b"real\n")
                other = self.outside / f"other-{name}"
                shutil.copytree(sidecar, other)
                (other / REVIEW.format(1, 1, ".md")).write_text(CANARY, encoding="utf-8")
                path = {"file": report, "folder": report.parent, "sidecar": sidecar}[name]

                def swap(*arguments):
                    checked = check(*arguments)
                    if not path.is_symlink():
                        path.rename(self.outside / f"old-{name}")
                        path.symlink_to(other / path.relative_to(sidecar), target_is_directory=name != "file")
                    return checked

                with mock.patch.object(dispatch_driver.isolation, "_real_file", swap):
                    with self.assertRaises(dispatch_driver.STOP_ERRORS):
                        dispatch_driver.read_report(sidecar, REVIEW.format(1, 1, ".md"))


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
