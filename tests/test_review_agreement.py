"""The wave gate and completion give the same answer for random review histories."""

import random
import shutil

from scripts import archive_milestone, check_handoffs, discussion_validate
from tests.test_completion_dead_ends import RULING, SC1, CompletionCase, run_git

SEEDS = (584, 603, 614, 620)
CASES = 6  # per seed; the count keeps this file under 30 seconds
FAULTS = (
    ("heading", "# Review — wave", "# Wave review —"),
    ("claim", f"- ✅ {SC1}", "- ✅ observation with no claim"),
    ("evidence", "- ✅ ", "- "),
    ("placeholder evidence", "recorded Verify output", "<observed result>"),
    ("inline token", "recorded Verify output", "printed `<v>.<n>` and Result<T>"),
    ("spaces after the coverage heading", "## Intent coverage", "## Intent coverage  "),
    ("spaces after the review heading", "\n\nWave verdict", "  \n\nWave verdict"),
    ("lens field", "Depth: full", "Depth: full\nLens: contract"),
    ("depth", "Depth: full", "Depth: deep"),
    ("count", "Tasks reviewed: ", "Tasks reviewed: 1"),
    ("criterion", "### SC1 — ", "### SC1 — paraphrased "),
    ("missing criterion", "### SC2 — ", "### SC3 — "),
)


class ReviewAgreementTests(CompletionCase):
    def fixture(self, root, **options) -> str:
        """The driver fixture with T003, which the owner withdrew before it landed."""
        super().fixture(root, **options)
        text = (root / ".project/tasks/T002-demo.md").read_text(encoding="utf-8").replace("T002", "T003")
        text = text.replace("status: pending", "status: withdrawn").replace("- SC2", "- None")
        text = text.replace("tests/test_app.py", "src/dropped.py")
        (root / ".project/tasks/T003-demo.md").write_bytes((text.rstrip("\n") + "\n" + RULING).encode("utf-8"))
        self.edit(".project/plan/PLAN.md", ("| T002 | Demo task T002 | — | tests/test_app.py |\n",
                                            "| T002 | Demo task T002 | — | tests/test_app.py |\n"
                                            "| T003 | Demo task T003 | — | src/dropped.py |\n"))
        self.own_both_criteria()
        self.edit(".project/tasks/T002-demo.md", ("- SC2", "- None"))
        self.commit("fixture with a withdrawn task")
        return self.head(root)

    def random_case(self, rng: random.Random, stress: bool) -> list:
        """Change the project by chance; return what was done."""
        done = []
        if rng.random() < 0.15:
            self.edit(".project/tasks/T003-demo.md", ("title: Demo task T003", "title: <imperative, specific>"))
            done.append("placeholder title of a withdrawn task")
        if rng.random() < 0.2:
            self.withdraw(ruling=rng.choice((RULING, RULING, "- Withdrawn — 2026-12-11: <owner ruling verbatim>\n")))
            done.append("T002 withdrawn")
        if rng.random() < 0.3:
            self.commit("before the reviews")
        last = rng.randint(1, 3)
        for cycle in range(1, last + 1):
            if last > 1 and rng.random() < 0.12:
                done.append(f"no cycle {cycle}")
                continue
            tasks = rng.choice((("T001", "T002"),) * 6 + (("T002", "T001"), ("T001",), ("T001", "T002", "T002")))
            verdict = "pass" if rng.random() < (0.85 if cycle == last else 0.5) else "blocked"
            relative = self.write_review(cycle, tasks, verdict=verdict)
            done.append(f"cycle {cycle} {verdict} {'/'.join(tasks)}")
            for name, old, new in rng.sample(FAULTS, rng.randint(0, 2)) if stress else ():
                path = self.root / relative
                path.write_bytes(path.read_text(encoding="utf-8").replace(old, new, 1).encode("utf-8"))
                done.append(name)
            if stress and rng.random() < 0.1:
                shutil.copy(self.root / relative, (self.root / relative).with_suffix(".contract.md"))
                done.append("unexpected lens")
            if rng.random() < 0.5:
                self.commit(f"record cycle {cycle}")
        self.commit_all("record the reviews")
        if rng.random() < 0.15:
            (self.root / "src/app.py").write_bytes(b"print('wrong')\n")
            self.commit_all("change the code")
            done.append("code changed")
        return done

    def commit_all(self, subject: str) -> None:
        run_git(self.root, "add", "-A")
        run_git(self.root, "commit", "--allow-empty", "-qm", subject)

    commit = commit_all

    def gate_answer(self) -> str:
        """Every active review passes the gate, and the last cycle passes."""
        verdicts = {}
        try:
            for item in archive_milestone.canonical_wave_files(self.root / ".project/review"):
                result = check_handoffs.validate_wave(self.root, review=f".project/review/{item.path.name}")
                verdicts[item.cycle] = result["verdict"]
        except (check_handoffs.HandoffError, archive_milestone.ArchiveError) as error:
            return str(error)
        if not verdicts or verdicts[max(verdicts)] != "pass":
            return "the last review did not pass"
        return "accepted"

    def completion_answer(self) -> str:
        try:
            discussion_validate.review_cycle_counts(self.root / ".project")
        except archive_milestone.ArchiveError as error:
            return str(error)
        return "accepted"

    def test_random_histories(self) -> None:
        self.repair()
        repaired = self.head(self.root)
        landed = run_git(self.root, "log", "--format=%H", "--grep=record wave 1 cycle 1").stdout.split()[0] + "^"
        accepted = {False: 0, True: 0}
        for seed in SEEDS:
            rng = random.Random(seed)
            for number in range(CASES):
                stress = number % 2 == 1
                self.go_back(repaired if rng.random() < 0.4 else landed)
                done = self.random_case(rng, stress)
                gate, completion = self.gate_answer(), self.completion_answer()
                accepted[stress] += gate == "accepted"
                self.assertEqual(gate == "accepted", completion == "accepted",
                                 f"seed {seed} case {number}: {done}\ngate: {gate}\ncompletion: {completion}")
        self.assertTrue(0 < sum(accepted.values()) < len(SEEDS) * CASES, accepted)
