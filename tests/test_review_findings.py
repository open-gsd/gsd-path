"""review_findings.py computes the build step 7 finding sets from disk."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests.test_pipeline_state import run_git

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "review_findings.py"
sys.path.insert(0, str(ROOT / "scripts"))

import review_findings  # noqa: E402

PLAN = """# Plan — demo

Project verify: `python3 -m unittest`

## Config

- max_review_cycles: {cycles}
- wave_budget: none
- review_panel: off
- finding_skeptics: {skeptics}

## Wave 1 — risk burn-down

Goal: prove the parser
Review depth: {depth}
"""

TASK = """---
id: {id}
title: {title}
wave: 1
deps: []
status: done
agent: null
base: null
worktree: null
task_branch: null
files:
{files}
---

# {id} — {title}

## Interface contract

- {interface}

## Intent coverage

- {owned}

## Acceptance criteria

1. {ac1}
2. {ac2}

## Verify

```bash
python3 -m unittest tests.test_demo
```

## Log

- 2026-09-01 — created by planner
"""

LENS = """# Review — wave 1, cycle {cycle}

Wave verdict: {verdict}
Cycle: {cycle}
Depth: {depth}
{lens_line}Tasks reviewed: 2

## T001 — Parse input: {t001}

{t001_body}
Warnings (non-blocking):
- none

Contract violations (blocking):
{t001_violations}

## T002 — Render output: pass

- ✅ Renders a table — verified render.py:10

## Intent coverage

### SC1 — Parser accepts CSV: {sc1}
{sc1_body}
"""

SKEPTIC = """# Skeptic — wave 1, cycle {cycle}

- Criterion: Parses CSV rows
- Criterion locator: {locator}
- Lenses: contract

## Observations

{observations}
## Observation verdicts

{observation_verdicts}
## Verdict

{verdict}

## Evidence

Re-ran the verify in the sidecar.
"""


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


def lens_text(cycle=1, depth="deep", lens="contract", verdict="blocked", t001_fails=None,
              violations=("none",), sc1_fails=None):
    t001_fails = list(t001_fails or [])
    sc1_fails = list(sc1_fails or [])
    t001_body = "\n".join(
        [f"- ❌ {item}\n  fix: correct it" for item in t001_fails]
        or ["- ✅ Parses CSV rows — verified parser.py:5"]
    )
    sc1_body = "\n".join([f"- ❌ {item}" for item in sc1_fails] or ["- ✅ verified parser.py:5"])
    return LENS.format(
        cycle=cycle,
        verdict=verdict,
        depth=depth,
        lens_line=f"Lens: {lens}\n" if depth == "deep" else "",
        t001="fail" if t001_fails or violations != ("none",) else "pass",
        t001_body=t001_body,
        t001_violations="\n".join(f"- ❌ {item}" if item != "none" else "- none" for item in violations),
        sc1="fail" if sc1_fails else "pass",
        sc1_body=sc1_body,
    )


def skeptic_text(locator, cycle, verdict, observations):
    blocks = "\n".join(
        f"### Observation {n} — contract\n\n{text}\n" for n, text in enumerate(observations, 1)
    )
    verdicts = "\n".join(
        f"### Observation {n}: {verdict}\n\nchecked\n" for n in range(1, len(observations) + 1)
    )
    return SKEPTIC.format(
        cycle=cycle, locator=locator, verdict=verdict, observations=blocks,
        observation_verdicts=verdicts,
    )


class Fixture:
    def __init__(self, test, cycles=3, skeptics="on", depth="deep"):
        self.dir = tempfile.TemporaryDirectory()
        test.addCleanup(self.dir.cleanup)
        self.root = Path(self.dir.name)
        self.project = self.root / ".project"
        write(self.project / "plan" / "PLAN.md", PLAN.format(cycles=cycles, skeptics=skeptics, depth=depth))
        write(
            self.project / "tasks" / "T001-parse-input.md",
            TASK.format(id="T001", title="Parse input", files="  - src/parser.py", interface="None",
                        owned="SC1", ac1="Parses CSV rows", ac2="Rejects malformed rows"),
        )
        write(
            self.project / "tasks" / "T002-render-output.md",
            TASK.format(id="T002", title="Render output", files="  - src/render.py", interface="None",
                        owned="None", ac1="Renders a table", ac2="Handles empty input"),
        )

    def lens(self, lens, cycle=1, **kwargs):
        name = f"wave-1.cycle{cycle}.{lens}.md" if lens in {"contract", "adversarial"} else f"wave-1.cycle{cycle}.md"
        write(self.project / "review" / name, lens_text(cycle=cycle, lens=lens, **kwargs))

    def skeptic(self, locator, cycle, verdict, observations):
        write(
            self.project / "review" / f"wave-1.cycle{cycle}.skeptic-{locator}.md",
            skeptic_text(locator, cycle, verdict, observations),
        )

    def run(self, cycle=1, extra=()):
        result = subprocess.run(
            [sys.executable, str(SCRIPT), "collect", "--repo", str(self.root),
             "--wave", "1", "--cycle", str(cycle), *extra],
            capture_output=True, encoding="utf-8", errors="replace", check=False,
        )
        return result.returncode, json.loads(result.stdout)


class GroupingTest(unittest.TestCase):
    def test_groups_by_locator_and_keeps_distinct_observations(self):
        fixture = Fixture(self)
        fixture.lens("contract", t001_fails=["Rejects malformed rows — found: accepts them, parser.py:9"],
                     sc1_fails=["Parser accepts CSV — found: TSV only, parser.py:3"])
        fixture.lens("adversarial", t001_fails=["Rejects malformed rows — found: crashes on quotes, parser.py:12"],
                     violations=["task changed path outside its files list — src/render.py edited"])
        code, result = fixture.run()
        self.assertEqual(code, 0, result)
        by_locator = {group["locator"]: group for group in result["groups"]}
        self.assertEqual(sorted(by_locator), ["sc1", "t001_ac2", "t001_files"])
        ac2 = by_locator["t001_ac2"]
        self.assertEqual(ac2["lenses"], ["contract", "adversarial"])
        self.assertEqual(len(ac2["observations"]), 2)
        self.assertEqual(ac2["criterion"], "Rejects malformed rows")
        self.assertEqual(by_locator["sc1"]["tasks"], ["T001"])
        self.assertEqual(result["skeptic_groups"], ["sc1", "t001_ac2", "t001_files"])
        self.assertTrue(result["blocked"])
        self.assertFalse(result["cap_reached"])

    def test_true_duplicates_collapse(self):
        fixture = Fixture(self)
        same = "Rejects malformed rows — found: accepts them, parser.py:9"
        fixture.lens("contract", t001_fails=[same])
        fixture.lens("adversarial", t001_fails=[same])
        _, result = fixture.run()
        (group,) = result["groups"]
        self.assertEqual(len(group["observations"]), 1)
        self.assertEqual(group["lenses"], ["contract", "adversarial"])

    def test_unlocatable_finding_is_structural(self):
        fixture = Fixture(self)
        fixture.lens("contract", t001_fails=["Some paraphrase — found: nothing, x.py:1"])
        fixture.lens("adversarial", verdict="pass")
        _, result = fixture.run()
        self.assertEqual(result["groups"], [])
        self.assertEqual(result["structural_blockers"][0]["kind"], "invalid-artifact")
        self.assertIn("names no task criterion", result["structural_blockers"][0]["detail"])

    def test_sub_bullet_criterion_quoted_without_list_markers_keeps_its_locator(self):
        # Issue #392: a wrapped criterion is stored with the `- ` markers of its
        # sub-bullets. A quote without them is the same criterion, not a
        # structural blocker.
        fixture = Fixture(self, skeptics="off")
        write(
            fixture.project / "tasks" / "T001-parse-input.md",
            TASK.format(id="T001", title="Parse input", files="  - src/parser.py",
                        interface="None", owned="SC1", ac1="Parses CSV rows",
                        ac2="Rejects malformed rows:\n   - reports the row number\n   - keeps the earlier rows"),
        )
        stored = "Rejects malformed rows: - reports the row number - keeps the earlier rows"
        for quote in (stored, "Rejects malformed rows: reports the row number keeps the earlier rows"):
            with self.subTest(quote=quote):
                fixture.lens("contract", t001_fails=[f"{quote} — found: drops them, parser.py:9"])
                fixture.lens("adversarial", verdict="pass")
                _, result = fixture.run()
                self.assertEqual(result["structural_blockers"], [])
                (group,) = result["groups"]
                self.assertEqual((group["locator"], group["criterion"]), ("t001_ac2", stored))
                self.assertEqual(result["fix_groups"], ["t001_ac2"])
        for quote in (
            "Rejects malformed rows: reports the row number keeps the later rows",  # changed word
            "Rejects malformed rows:",  # sub-bullets dropped
            "Rejects malformed rows: keeps the earlier rows reports the row number",  # reordered
            "Rejects malformed rows- reports the row number keeps the earlier rows",  # changed punctuation
        ):
            with self.subTest(quote=quote):
                fixture.lens("contract", t001_fails=[f"{quote} — found: drops them, parser.py:9"])
                _, result = fixture.run()
                self.assertEqual(result["groups"], [])
                self.assertIn("names no task criterion", result["structural_blockers"][0]["detail"])

    def test_quote_of_a_criterion_that_contains_an_em_dash(self):
        # The wave gate tries each ` — ` as the end of the quote; this reader
        # must find the same criterion.
        fixture = Fixture(self, skeptics="off")
        stored = "Rejects malformed rows — and keeps the earlier rows"
        write(
            fixture.project / "tasks" / "T001-parse-input.md",
            TASK.format(id="T001", title="Parse input", files="  - src/parser.py",
                        interface="None", owned="SC1", ac1="Parses CSV rows", ac2=stored),
        )
        fixture.lens("contract", t001_fails=[f"{stored} — found: drops them, parser.py:9"])
        fixture.lens("adversarial", verdict="pass")
        _, result = fixture.run()
        self.assertEqual(result["structural_blockers"], [])
        (group,) = result["groups"]
        self.assertEqual((group["locator"], group["criterion"]), ("t001_ac2", stored))

        fixture.lens(
            "contract",
            t001_fails=["Rejects malformed rows — and keeps the later rows — found: drops them, parser.py:9"],
        )
        _, result = fixture.run()
        self.assertEqual(result["groups"], [])
        self.assertIn("names no task criterion", result["structural_blockers"][0]["detail"])

    def test_exact_quote_wins_over_a_marker_free_reading_of_an_earlier_criterion(self):
        fixture = Fixture(self, skeptics="off")
        fixture.lens("adversarial", verdict="pass")
        for ac1, ac2, quote in (
            ("Returns\n   - 5 items", "Returns 5 items", "Returns 5 items"),
            ("Prints hello", "Prints hello — and exits 0", "Prints hello — and exits 0"),
        ):
            with self.subTest(quote=quote):
                write(
                    fixture.project / "tasks" / "T001-parse-input.md",
                    TASK.format(id="T001", title="Parse input", files="  - src/parser.py",
                                interface="None", owned="SC1", ac1=ac1, ac2=ac2),
                )
                fixture.lens("contract", t001_fails=[f"{quote} — found: 4, parser.py:9"])
                _, result = fixture.run()
                self.assertEqual(result["structural_blockers"], [])
                (group,) = result["groups"]
                self.assertEqual((group["locator"], group["criterion"]), ("t001_ac2", ac2))

    def test_sub_bullets_join_at_any_indentation(self):
        # The wave gate joins any indented line to its criterion; this reader
        # must store the same criterion.
        fixture = Fixture(self, skeptics="off")
        fixture.lens("adversarial", verdict="pass")
        stored = "Prints all of: - alpha - beta"
        for indent in ("  ", "\t", "   "):
            for quote in (stored, "Prints all of: alpha beta"):
                with self.subTest(indent=indent, quote=quote):
                    write(
                        fixture.project / "tasks" / "T001-parse-input.md",
                        TASK.format(id="T001", title="Parse input", files="  - src/parser.py",
                                    interface="None", owned="SC1", ac1="Parses CSV rows",
                                    ac2=f"Prints all of:\n{indent}- alpha\n{indent}- beta"),
                    )
                    fixture.lens("contract", t001_fails=[f"{quote} — found: only alpha, parser.py:9"])
                    _, result = fixture.run()
                    self.assertEqual(result["structural_blockers"], [])
                    (group,) = result["groups"]
                    self.assertEqual((group["locator"], group["criterion"]), ("t001_ac2", stored))

    def test_hyphen_inside_a_criterion_line_is_compared(self):
        # Only the `- ` markers of sub-bullet lines are optional. Two criteria
        # that differ by a minus sign are different criteria.
        fixture = Fixture(self, skeptics="off")
        write(
            fixture.project / "tasks" / "T001-parse-input.md",
            TASK.format(id="T001", title="Parse input", files="  - src/parser.py",
                        interface="None", owned="SC1", ac1="Render `a b`", ac2="Render `a - b`"),
        )
        for quote, locator in (("Render `a - b`", "t001_ac2"), ("Render `a b`", "t001_ac1")):
            with self.subTest(quote=quote):
                fixture.lens("contract", t001_fails=[f"{quote} — found: wrong output, parser.py:9"])
                fixture.lens("adversarial", verdict="pass")
                _, result = fixture.run()
                self.assertEqual(result["structural_blockers"], [])
                (group,) = result["groups"]
                self.assertEqual((group["locator"], group["criterion"]), (locator, quote))
        write(
            fixture.project / "tasks" / "T001-parse-input.md",
            TASK.format(id="T001", title="Parse input", files="  - src/parser.py",
                        interface="None", owned="SC1", ac1="Parses CSV rows",
                        ac2="Returns a - b:\n   - for integers\n   - for floats"),
        )
        fixture.lens("contract", t001_fails=["Returns a b: for integers for floats — found: a + b, parser.py:9"])
        _, result = fixture.run()
        self.assertEqual(result["groups"], [])
        self.assertIn("names no task criterion", result["structural_blockers"][0]["detail"])
        fixture.lens("contract", t001_fails=["Returns a - b: for integers for floats — found: a + b, parser.py:9"])
        _, result = fixture.run()
        self.assertEqual(result["structural_blockers"], [])
        self.assertEqual(result["groups"][0]["locator"], "t001_ac2")


class FixBatchTest(unittest.TestCase):
    def test_a_declared_directory_and_a_path_below_it_share_a_fix_batch(self):
        # Fix batches become same-wave repair tasks, so they follow the plan overlap rule.
        groups = [{"locator": f"t00{n}_ac1", "tasks": [f"T00{n}"]} for n in (1, 2, 3)]
        tasks = {
            "T001": {"files": ["fixtures/set"]},
            "T002": {"files": ["fixtures/set/a.json"]},
            "T003": {"files": ["fixtures/setx.json"]},
        }
        self.assertEqual(
            review_findings._fix_batches(groups, tasks),
            [
                {"locators": ["t001_ac1", "t002_ac1"],
                 "files": ["fixtures/set", "fixtures/set/a.json"]},
                {"locators": ["t003_ac1"], "files": ["fixtures/setx.json"]},
            ],
        )


class SkepticSelectionTest(unittest.TestCase):
    def test_skeptics_off_sends_groups_to_fix(self):
        fixture = Fixture(self, skeptics="off")
        fixture.lens("contract", t001_fails=["Parses CSV rows — found: no, parser.py:1"])
        fixture.lens("adversarial", verdict="pass")
        _, result = fixture.run()
        self.assertFalse(result["skeptics_active"])
        self.assertEqual(result["skeptic_groups"], [])
        self.assertEqual(result["fix_groups"], ["t001_ac1"])
        self.assertEqual(result["fix_batches"], [{"locators": ["t001_ac1"], "files": ["src/parser.py"]}])

    def test_skeptics_on_but_full_depth_stays_off(self):
        fixture = Fixture(self, depth="full")
        fixture.lens("canonical", depth="full", t001_fails=["Parses CSV rows — found: no, parser.py:1"])
        _, result = fixture.run()
        self.assertFalse(result["skeptics_active"])
        self.assertEqual(result["fix_groups"], ["t001_ac1"])

    def test_current_cycle_skeptic_verdicts(self):
        fixture = Fixture(self)
        obs_a = "Parses CSV rows — found: no, parser.py:1 fix: correct it"
        obs_b = "Rejects malformed rows — found: accepts them, parser.py:9 fix: correct it"
        fixture.lens("contract", t001_fails=[obs_a.replace(" fix: correct it", ""),
                                              obs_b.replace(" fix: correct it", "")])
        fixture.lens("adversarial", verdict="pass")
        fixture.skeptic("t001_ac1", 1, "refuted", [obs_a])
        fixture.skeptic("t001_ac2", 1, "stands", [obs_b])
        _, result = fixture.run()
        self.assertEqual(result["refuted_groups"], ["t001_ac1"])
        self.assertEqual(result["fix_groups"], ["t001_ac2"])
        self.assertEqual(result["skeptic_groups"], [])
        self.assertFalse(result["all_refuted"])

    def test_partial_refutation_cannot_hide_an_unexamined_observation(self):
        fixture = Fixture(self)
        first = "Parses CSV rows — found: no, parser.py:1 fix: correct it"
        second = "Parses CSV rows — found: drops rows, parser.py:9 fix: correct it"
        fixture.lens("contract", t001_fails=[first.replace(" fix: correct it", "")])
        fixture.lens("adversarial", t001_fails=[second.replace(" fix: correct it", "")])
        fixture.skeptic("t001_ac1", 1, "refuted", [first])
        _, result = fixture.run()
        self.assertEqual(result["refuted_groups"], [])
        self.assertEqual(result["skeptic_groups"], ["t001_ac1"])
        self.assertFalse(result["all_refuted"])
        self.assertEqual(result["structural_blockers"][0]["kind"], "invalid-skeptic")
        fixture.skeptic("t001_ac1", 1, "refuted", [first, second])
        _, result = fixture.run()
        self.assertTrue(result["all_refuted"], result)

    def test_invalid_observation_numbers_cannot_refute_a_group(self):
        fixture = Fixture(self)
        first = "Parses CSV rows — found: no, parser.py:1 fix: correct it"
        second = "Parses CSV rows — found: drops rows, parser.py:9 fix: correct it"
        fixture.lens("contract", t001_fails=[first.replace(" fix: correct it", "")])
        fixture.lens("adversarial", t001_fails=[second.replace(" fix: correct it", "")])
        path = fixture.project / "review/wave-1.cycle1.skeptic-t001_ac1.md"
        valid = skeptic_text("t001_ac1", 1, "refuted", [first, second])
        for label, old, new in (
            ("duplicate observation", "Observation 2 —", "Observation 1 —"),
            ("duplicate verdict", "Observation 2: refuted", "Observation 1: refuted"),
            ("unknown verdict", "Observation 2: refuted", "Observation 3: refuted"),
            ("missing verdict", "### Observation 2: refuted", ""),
            ("aliased observation", "Observation 2 —", "Observation 01 —"),
            ("aliased verdict", "Observation 2: refuted", "Observation 01: refuted"),
        ):
            with self.subTest(label=label):
                write(path, valid.replace(old, new))
                with self.assertRaises(review_findings.ReviewFindingsError):
                    review_findings.parse_skeptic(path, 1)
                _, result = fixture.run()
                self.assertEqual(result["refuted_groups"], [])
                self.assertEqual(result["skeptic_groups"], ["t001_ac1"])
                self.assertFalse(result["all_refuted"])
                self.assertEqual(result["structural_blockers"][0]["kind"], "invalid-skeptic")

    def test_verdicts_match_observation_numbers_independent_of_order(self):
        fixture = Fixture(self)
        path = fixture.project / "review/wave-1.cycle1.skeptic-t001_ac1.md"
        text = skeptic_text("t001_ac1", 1, "refuted", ["first observation", "second observation"])
        text = text.replace("Observation 1: refuted", "Observation 02: refuted")
        text = text.replace("Observation 2: refuted", "Observation 1: refuted")
        write(path, text)
        parsed = review_findings.parse_skeptic(path, 1)
        self.assertEqual(parsed["verdict"], "refuted")
        self.assertEqual(parsed["observations"], ["first observation", "second observation"])

    def test_all_refuted_branch(self):
        fixture = Fixture(self)
        obs = "Parses CSV rows — found: no, parser.py:1 fix: correct it"
        fixture.lens("contract", t001_fails=[obs.replace(" fix: correct it", "")])
        fixture.lens("adversarial", verdict="pass")
        fixture.skeptic("t001_ac1", 1, "refuted", [obs])
        _, result = fixture.run()
        self.assertTrue(result["all_refuted"])


class CapCycleTest(unittest.TestCase):
    def test_cap_marks_criterion_blocked_since_cycle_one(self):
        # build-native cap escalation recommends define on first_seen_cycle 1 at a cap cycle > 1.
        fixture = Fixture(self, cycles=2, skeptics="off")
        fixture.lens("contract", cycle=1, t001_fails=["Parses CSV rows — found: no, parser.py:1"])
        fixture.lens("adversarial", cycle=1, verdict="pass")
        fixture.lens("contract", cycle=2, t001_fails=[
            "Parses CSV rows — found: still no, parser.py:2",
            "Rejects malformed rows — found: accepts them, parser.py:9",
        ])
        fixture.lens("adversarial", cycle=2, verdict="pass")
        _, result = fixture.run(cycle=2)
        self.assertTrue(result["cap_reached"])
        groups = {group["locator"]: group for group in result["groups"]}
        self.assertEqual((groups["t001_ac1"]["first_seen_cycle"], groups["t001_ac1"]["repeat"]), (1, True))
        self.assertEqual((groups["t001_ac2"]["first_seen_cycle"], groups["t001_ac2"]["repeat"]), (2, False))


class CarryForwardTest(unittest.TestCase):
    def test_earlier_refutation_with_unchanged_evidence_is_carried(self):
        fixture = Fixture(self)
        obs = "Parses CSV rows — found: no, parser.py:1 fix: correct it"
        fixture.lens("contract", cycle=1, t001_fails=[obs.replace(" fix: correct it", "")])
        fixture.lens("adversarial", cycle=1, verdict="pass")
        fixture.skeptic("t001_ac1", 1, "refuted", [obs])
        fixture.lens("contract", cycle=2, t001_fails=[obs.replace(" fix: correct it", "")])
        fixture.lens("adversarial", cycle=2, verdict="pass")
        _, result = fixture.run(cycle=2)
        (group,) = result["groups"]
        self.assertEqual(group["disposition"], "refuted-earlier")
        self.assertEqual(group["skeptic"]["cycle"], 1)
        self.assertTrue(group["repeat"])
        self.assertEqual(result["refuted_groups"], ["t001_ac1"])
        self.assertEqual(result["skeptic_groups"], [])
        self.assertEqual(result["carried_refutations"][0]["locator"], "t001_ac1")

    def test_earlier_refutation_with_new_evidence_goes_to_fix_without_skeptic(self):
        fixture = Fixture(self)
        old = "Parses CSV rows — found: no, parser.py:1 fix: correct it"
        fixture.lens("contract", cycle=1, t001_fails=[old.replace(" fix: correct it", "")])
        fixture.lens("adversarial", cycle=1, verdict="pass")
        fixture.skeptic("t001_ac1", 1, "refuted", [old])
        fixture.lens("contract", cycle=2, t001_fails=["Parses CSV rows — found: drops header, parser.py:4"])
        fixture.lens("adversarial", cycle=2, verdict="pass")
        _, result = fixture.run(cycle=2)
        (group,) = result["groups"]
        self.assertEqual(group["disposition"], "fix")
        self.assertEqual(len(group["new_evidence"]), 1)
        self.assertEqual(result["skeptic_groups"], [])
        self.assertEqual(result["fix_groups"], ["t001_ac1"])


class StructuralTest(unittest.TestCase):
    def test_missing_lens_and_helper_failure_bypass_skeptics(self):
        fixture = Fixture(self)
        fixture.lens("contract", t001_fails=["Parses CSV rows — found: no, parser.py:1"])
        _, result = fixture.run(extra=["--helper-failure", "check_handoffs.py wave exit 2: Depth mismatch"])
        kinds = sorted(item["kind"] for item in result["structural_blockers"])
        self.assertEqual(kinds, ["helper-failure", "missing-artifact"])
        self.assertTrue(result["blocked"])
        self.assertFalse(result["all_refuted"])
        self.assertEqual(result["skeptic_groups"], ["t001_ac1"])

    def test_invalid_skeptic_file_is_structural_not_refuted(self):
        fixture = Fixture(self)
        fixture.lens("contract", t001_fails=["Parses CSV rows — found: no, parser.py:1"])
        fixture.lens("adversarial", verdict="pass")
        write(fixture.project / "review" / "wave-1.cycle1.skeptic-t001_ac1.md",
              "# Skeptic\n\n- Criterion locator: t001_ac1\n\n## Verdict\n\nmaybe\n")
        _, result = fixture.run()
        self.assertEqual(result["structural_blockers"][0]["kind"], "invalid-skeptic")
        self.assertEqual(result["skeptic_groups"], ["t001_ac1"])
        self.assertEqual(result["refuted_groups"], [])


class FixReviewDepthTest(unittest.TestCase):
    def history(self, setting="full", depth="deep", suffix="1-cycle-1"):
        fixture = Fixture(self, depth=depth)
        write(fixture.project / "STATE.md", "## Log\n")
        plan = fixture.project / "plan/PLAN.md"
        if setting:
            write(plan, plan.read_text(encoding="utf-8").replace("## Config", f"## Config\n- fix_review_depth: {setting}"))
        fixture.lens("contract", verdict="pass")
        fixture.lens("adversarial", t001_fails=["Parses CSV rows — found: wrong, parser.py:1"])
        write(fixture.project / f"tasks/T003-fix-wave-{suffix}.md", "---\nwave: 2\n---\n## Review findings\n")
        return fixture

    def retained_repair(self):
        fixture = self.history()
        run_git(fixture.root, "init", "-b", "main")
        run_git(fixture.root, "add", ".")
        run_git(fixture.root, "-c", "user.name=Test", "-c", "user.email=test@example.test",
                "commit", "-qm", "record both lenses and T003")
        base = run_git(fixture.root, "rev-parse", "HEAD").stdout.strip()
        return fixture, {"base": base, "branch": "main", "kind": "plan"}

    def test_spaced_recovery_keeps_review_deep(self):
        fixture, record = self.retained_repair()
        for space in ("", " ", "\t"):
            write(fixture.project / "STATE.md", f"## Log\n- today — plan — {space}build recovery: {json.dumps(record)}\n")
            self.assertEqual(fixture.run(2)[1]["depth"], "deep", repr(space))

    def test_lighter_review_requires_two_valid_lenses_and_a_block(self):
        fixture = self.history()
        path = fixture.project / "review/wave-1.cycle1.adversarial.md"
        valid = path.read_text(encoding="utf-8")
        cases = {
            "empty": "",
            "wave": valid.replace("wave 1", "wave 2"),
            "lens": valid.replace("Lens: adversarial", "Lens: contract"),
            "cycle": valid.replace("Cycle: 1", "Cycle: 2"),
            "heading": valid.replace("cycle 1", "cycle 2"),
            "depth": valid.replace("Depth: deep", "Depth: full"),
            "duplicate verdict": valid + "\nWave verdict: pass\n",
            "unknown criterion": valid.replace("Parses CSV rows", "Something else"),
            "no findings": lens_text(lens="adversarial"),
            "two passes": lens_text(lens="adversarial", verdict="pass"),
        }
        for name, report in cases.items():
            with self.subTest(name=name):
                write(path, report)
                self.assertEqual(review_findings.compute(fixture.root, ".project", 1, 2)["depth"], "deep")

    def test_lighter_review_requires_a_matching_repair(self):
        fixture = self.history()
        path = fixture.project / "tasks/T003-fix-wave-1-cycle-1.md"
        fix = "---\nwave: 3\nstatus: done\ndeps: [T001]\n---\n# Fix wave 1 cycle 1\n## Review findings\n"
        cases = {
            "normal task": fix.replace("## Review findings", "## Log"),
            "source wave": fix.replace("wave: 3", "wave: 1"),
            "renamed": fix.replace("wave 1", "wave 2"),
            "wrong cycle": fix.replace("cycle 1", "cycle 2"),
            "dependencies": fix.replace("T001", "T004"),
            "withdrawn": fix.replace("done", "withdrawn"),
            "double quoted": fix.replace("done", '"withdrawn"'),
            "single quoted": fix.replace("done", "'withdrawn'"),
            "commented heading": fix.replace("## Review findings", "<!--\n## Review findings\n-->"),
        }
        for name, evidence in cases.items():
            with self.subTest(name=name):
                write(path, evidence)
                self.assertEqual(review_findings.compute(fixture.root, ".project", 1, 2)["depth"], "deep")

    def test_planned_task_with_repair_name_stays_in_its_wave(self):
        fixture = self.history()
        tasks = fixture.project / "tasks"
        (tasks / "T001-parse-input.md").rename(tasks / "T001-fix-wave-1-cycle-1.md")
        result = review_findings.compute(fixture.root, ".project", 1, 1)
        self.assertEqual(result["structural_blockers"], [])
        self.assertEqual(result["groups"][0]["tasks"], ["T001"])

    def test_empty_or_unreadable_repair_is_a_task_error(self):
        fixture = self.history()
        path = fixture.project / "tasks/T003-fix-wave-1-cycle-1.md"
        for problem, content in (("empty", b""), ("invalid UTF-8", b"\xff"), ("directory", None)):
            if content is None:
                path.unlink()
                path.mkdir()
            else:
                path.write_bytes(content)
            with self.subTest(problem=problem):
                with self.assertRaisesRegex(review_findings.ReviewFindingsError, "T003"):
                    review_findings.compute(fixture.root, ".project", 1, 2)
                code, result = fixture.run(2)
                self.assertEqual((code, result["status"]), (2, "error"))
                self.assertIn("T003", result["error"])

    def test_recovery_marker_variants_cannot_hide_a_retained_repair(self):
        fixture, record = self.retained_repair()
        state = fixture.project / "STATE.md"
        marker = "build recovery: " + json.dumps(record)
        write(state, f"## Log\n- today — plan —\t{marker}\n")
        with self.subTest(line="tab"):
            self.assertEqual(fixture.run(2)[1]["depth"], "deep")
        for line in (f"- today - plan - {marker}", marker, f"- today — plan — note: {marker}",
                     "- today — plan — Build Recovery: {}", "- today — plan — build  recovery: {}",
                     "- today — plan — build recovery"):
            with self.subTest(line=line), self.assertRaises(review_findings.ReviewFindingsError):
                write(state, f"## Log\n{line}\n")
                review_findings.compute(fixture.root, ".project", 1, 2)

    def test_uncommitted_log_deletion_keeps_repair_stale(self):
        fixture, record = self.retained_repair()
        state = fixture.project / "STATE.md"
        write(state, f"## Log\n- today — plan — build recovery: {json.dumps(record)}\n")
        run_git(fixture.root, "-c", "user.name=Test", "-c", "user.email=test@example.test",
                "commit", "-qam", "record recovery")
        write(state, "## Log\n")
        self.assertEqual(fixture.run(2)[1]["depth"], "deep")

    def test_spaced_recovery_rejects_broken_json(self):
        fixture = self.history()
        write(fixture.project / "STATE.md", "## Log\n- today — plan —  build recovery: {\n")
        with self.assertRaisesRegex(review_findings.ReviewFindingsError, "build recovery"):
            review_findings.compute(fixture.root, ".project", 1, 2)

    def test_recovery_requires_nonempty_string_branch(self):
        fixture, record = self.retained_repair()
        for branch in ([], "", "  ", None, 1):
            record["branch"] = branch
            write(fixture.project / "STATE.md", f"## Log\n- today — plan — build recovery: {json.dumps(record)}\n")
            with self.assertRaisesRegex(review_findings.ReviewFindingsError, "build recovery"):
                review_findings.compute(fixture.root, ".project", 1, 2)

    def test_no_opt_in_ignores_damaged_recovery_log(self):
        fixture = self.history(setting=None)
        before = fixture.run(2)
        write(fixture.project / "STATE.md", "## Log\n- today — plan —  build recovery: {\n")
        self.assertEqual(fixture.run(2), before)

    def test_unreadable_recovery_log(self):
        fixture = self.history()
        write(fixture.project / "STATE.md", "## Log\n- today — plan — build recovery:\n")
        with self.assertRaisesRegex(review_findings.ReviewFindingsError, "build recovery"):
            review_findings.compute(fixture.root, ".project", 1, 2)

    def test_history_uses_each_cycles_depth(self):
        fixture = self.history()
        first = fixture.run()[1]
        self.assertEqual((first["depth"], first["skeptics_active"]), ("deep", True))
        for cycle in (2, 3):
            fixture.lens("canonical", cycle=cycle, depth="full", t001_fails=[
                "Parses CSV rows — found: wrong, parser.py:1", "Rejects malformed rows — found: wrong, parser.py:2"])
        code, result = fixture.run(3)
        self.assertEqual((code, result["depth"], result["skeptics_active"], result["cap_reached"]), (0, "full", False, True))
        self.assertEqual([group["first_seen_cycle"] for group in result["groups"]], [1, 2])

    def test_defaults_other_depths_and_unrelated_repairs(self):
        cases = [(None, "deep", "1-cycle-1"), ("deep", "deep", "1-cycle-1"), ("full", "full", "1-cycle-1"),
                 ("full", "verify-only", "1-cycle-1"), ("full", "deep", "2-cycle-1"), ("full", "deep", "1-cycle-2")]
        for setting, depth, suffix in cases:
            result = self.history(setting, depth, suffix).run(2)[1]
            self.assertEqual((result["depth"], result["config"].get("fix_review_depth")), (depth, setting), suffix)


class CapAndConfigTest(unittest.TestCase):
    def test_cap_reached_at_max_review_cycles(self):
        fixture = Fixture(self, cycles=2)
        fixture.lens("contract", cycle=2, t001_fails=["Parses CSV rows — found: no, parser.py:1"])
        fixture.lens("adversarial", cycle=2, verdict="pass")
        _, result = fixture.run(cycle=2)
        self.assertTrue(result["cap_reached"])
        self.assertEqual(result["config"]["max_review_cycles"], 2)
        _, earlier = Fixture(self, cycles=2).run(cycle=1)
        self.assertFalse(earlier["cap_reached"])

    def test_config_typo_is_rejected_by_key(self):
        fixture = Fixture(self)
        plan = fixture.project / "plan" / "PLAN.md"
        plan.write_bytes(plan.read_text(encoding="utf-8").replace("finding_skeptics: on", "finding_sceptics: on").encode("utf-8"))
        code, result = fixture.run()
        self.assertEqual(code, 2)
        self.assertIn("finding_sceptics", result["error"])

    def test_config_bad_values_name_the_key(self):
        for key, bad in (("max_review_cycles", "three"), ("finding_skeptics", "yes"), ("wave_budget", "")):
            with self.subTest(key=key):
                text = PLAN.format(cycles=3, skeptics="on", depth="deep")
                text = text.replace(
                    {"max_review_cycles": "max_review_cycles: 3", "finding_skeptics": "finding_skeptics: on",
                     "wave_budget": "wave_budget: none"}[key],
                    f"{key}: {bad}",
                )
                with self.assertRaises(review_findings.ReviewFindingsError) as raised:
                    review_findings.parse_config(text)
                self.assertIn(key, str(raised.exception))

    def test_config_defaults_when_keys_absent(self):
        config = review_findings.parse_config("## Config\n\n- review_panel: off\n\n## Wave 1 — x\n")
        self.assertEqual(config, {"max_review_cycles": 3, "finding_skeptics": "off", "wave_budget": "none"})


class FixBatchRepoTest(unittest.TestCase):
    """SC1 fails for its owners T001 and T002, and T001 also fails its own criterion."""

    def batches(self, t001_repo, t002_repo, t002_files):
        fixture = Fixture(self, skeptics="off")
        for name, task_id, files, repo in (("T001-parse-input.md", "T001", "src/parser.py", t001_repo),
                                           ("T002-render-output.md", "T002", t002_files, t002_repo)):
            text = TASK.format(id=task_id, title="Task", files=f"  - {files}", interface="None", owned="SC1",
                               ac1="Parses CSV rows", ac2="Rejects malformed rows")
            write(fixture.project / "tasks" / name,
                  text.replace("files:\n", f"repo: {repo}\nfiles:\n", 1) if repo else text)
        fixture.lens("contract", t001_fails=["Parses CSV rows — found: no, parser.py:1"],
                     sc1_fails=["Parser accepts CSV — found: TSV only, parser.py:3"])
        fixture.lens("adversarial", verdict="pass")
        code, result = fixture.run()
        self.assertEqual(code, 0, result)
        self.assertEqual({group["locator"]: group["tasks"] for group in result["groups"]},
                         {"sc1": ["T001", "T002"], "t001_ac1": ["T001"]})
        return result["fix_batches"]

    def test_same_relative_path_in_two_repos_gives_one_batch_per_repo(self):
        self.assertEqual(self.batches(None, "web", "src/parser.py"), [
            {"locators": ["sc1"], "files": ["src/parser.py"], "repo": "web"},
            {"locators": ["sc1", "t001_ac1"], "files": ["src/parser.py"]},
        ])

    def test_file_overlap_merges_batches_inside_a_member(self):
        self.assertEqual(self.batches("web", '"web"', "src/render.py"), [
            {"locators": ["sc1", "t001_ac1"], "files": ["src/parser.py", "src/render.py"], "repo": "web"},
        ])

    def test_coordinator_batches_keep_their_shape(self):
        self.assertEqual(self.batches(None, None, "src/render.py"), [
            {"locators": ["sc1", "t001_ac1"], "files": ["src/parser.py", "src/render.py"]},
        ])


if __name__ == "__main__":
    unittest.main()
