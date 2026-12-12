"""Two real Path drivers with offline child commands and one private Git origin."""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from scripts import isolation, pipeline_git, pipeline_state
from tests import test_full_cycle as cycle
from tests.test_build_state import run_git as git
from tests.test_pipeline_state import state_text
from tests.test_program import entry


# The two child processes must both reach the barrier before either can land.
CODER = r"""
from pathlib import Path
import re, sys, time

brief = sys.stdin.buffer.read().decode("utf-8")
root = Path(re.search(r"^Work only in this worktree root: (.+)$", brief, re.M)[1])
task = Path(re.search(r"^Task file: (.+)$", brief, re.M)[1])
slug = sys.argv[1]
barrier = Path(__file__).parent
(barrier / (slug + ".ready")).touch()
deadline = time.monotonic() + 60
while len(list(barrier.glob("*.ready"))) != 2:
    if time.monotonic() > deadline:
        sys.exit("other milestone never started")
    time.sleep(0.05)
(root / "src" / (slug + ".py")).write_text(
    "def render(name):\n    return '" + slug + ", ' + name\n")
with task.open("a", encoding="utf-8") as log:
    log.write("- Implemented " + slug + " greeting.\n")
print("RESULT: T001 ready")
"""

REVIEWER = r"""
from pathlib import Path
import re, sys

brief = sys.stdin.buffer.read().decode("utf-8")
output = Path(re.search(r"^Write exactly this output file: (.+)$", brief, re.M)[1])
name = re.search(r"logical task name (\S+)\.", brief)[1]
task = Path(re.search(r"^- T001: (.+) — base ", brief, re.M)[1])
log = task.read_text(encoding="utf-8")
if not re.search(r"orchestrator Verify .*: pass, exit 0", log) or f"src/{sys.argv[1]}.py" not in log:
    sys.exit("missing isolated Verify evidence for this milestone")
output.parent.mkdir(parents=True, exist_ok=True)
output.write_text(REVIEW, encoding="utf-8")
print(f"RESULT: {name} pass")
"""


class ParallelCycleTests(unittest.TestCase):
    def test_two_builds_ship_to_one_origin(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        with patch.dict(os.environ, {"GSD_PATH_WORKTREE_ROOT": str(root / "worktrees"),
                                    "HOME": str(root), "USERPROFILE": str(root)}):
            primary, child = root / "first", root / "second"
            primary.mkdir()
            git(root, "init", "--bare", "-b", "main", "origin.git")
            git(primary, "init", "-b", "main")
            git(primary, "config", "user.name", "Test")
            git(primary, "config", "user.email", "test@example.org")
            git(primary, "remote", "add", "origin", str(root / "origin.git"))
            fixture = cycle.FullCycleTests()
            fixture.repo = primary
            fixture.write(".gitignore", "__pycache__/\n")
            for slug in ("first", "second"):
                fixture.write(f"src/{slug}.py", "def render(name):\n    return name\n")
                fixture.write(f"tests/test_{slug}.py",
                              "import sys\nsys.path.insert(0, '.')\n"
                              f"from src.{slug} import render\nassert render('x') == '{slug}, x'\n")
            fixture.install_hooks()
            fixture.commit("fixture: two independent features")
            git(primary, "push", "-u", "origin", "main")
            git(primary, "remote", "set-head", "origin", "--auto")
            git(primary, "switch", "-c", "gsd-path/M001")
            fixture.write(".project/STATE.md", state_text(milestone="first", phase="plan",
                                                         status="active", branch="gsd-path/M001"))
            fixture.write(".project/CHARTER.md", "Two greeting renderers")
            fixture.write(".project/SYNTHESIS.md", cycle.SYNTHESIS)
            board = entry(1, "first", status="active") + entry(2, "second")
            fixture.write(".project/ROADMAP.md", "# Roadmap\n\n## Milestones\n\n" +
                          board.replace("Status:", "Surfaces: none\nStatus:"))
            fixture.commit("fixture: approved program")
            self.program(primary, "open", "--checkout", str(child), "--milestone", "second")
            subprocess.run(["node", str(cycle.SCRIPTS / "install.mjs"), "--hooks-refresh-full",
                            "--claude", "--project", str(child), "--no-color"],
                           cwd=child, check=True, stdout=subprocess.DEVNULL)
            (root / "coder.py").write_text(CODER, encoding="utf-8")
            (root / "reviewer.py").write_text("REVIEW = " + repr(cycle.WAVE_REVIEW) + "\n" + REVIEWER,
                                              encoding="utf-8")
            with ThreadPoolExecutor(max_workers=2) as pool:
                list(pool.map(self.build, (primary, child)))
            self.assertEqual(self.program(child, "list")["ship_turn"], "first")
            self.assertEqual(git(primary, "rev-parse", "origin/main"), git(child, "rev-parse", "origin/main"))
            blocked = cycle.script("pipeline_state.py", "program", "sync", "--repo", str(child))
            self.assertNotEqual(blocked.returncode, 0)
            self.assertIn("waiting for first", blocked.stderr)
            first = self.ship(primary)
            self.assertEqual(self.program(child, "list")["ship_turn"], "second")
            second = self.ship(child)
            self.assertIsNone(self.program(child, "list")["ship_turn"])
            checkout = root / "landed"
            git(root, "clone", "origin.git", str(checkout))
            self.assertEqual(git(checkout, "rev-parse", "HEAD"), second)
            git(checkout, "merge-base", "--is-ancestor", first, second)
            for number, (slug, landing) in enumerate((("first", first), ("second", second)), 1):
                archive = f".project/archive/{number:03d}-{slug}"
                self.assertTrue((checkout / archive / "MANIFEST.md").is_file())
                self.assertEqual(git(checkout, "rev-parse", f"{landing}:{archive}"),
                                 git(checkout, "rev-parse", f"HEAD:{archive}"))
                subprocess.run([sys.executable, f"tests/test_{slug}.py"], cwd=checkout, check=True)
            roadmap = (checkout / ".project/ROADMAP.md").read_text(encoding="utf-8")
            self.assertEqual(roadmap.count("Status: shipped"), 2)
            self.assertIn(f"Integrated: {first}", roadmap)

            # A new machine has the shipped log but no local program queue.
            ship = git(checkout, "rev-parse", f"{second}^2")
            git(checkout, "switch", "-c", "gsd-path/M002", ship)
            pipeline_git.bind_next_milestone_branch(
                checkout, "gsd-path/M003", "gsd-path/M002", ship, "origin/main", second, second)
            self.assertEqual(git(checkout, "branch", "--show-current"), "gsd-path/M003")
            self.assertEqual(git(checkout, "rev-parse", "HEAD"), second)

    def program(self, repo, action, *args):
        return cycle.FullCycleTests().gate("pipeline_state.py", "program", action, "--repo", str(repo), *args)

    def build(self, repo):
        slug = repo.name
        fixture = cycle.FullCycleTests()
        fixture.repo = repo
        # Seed the milestone-specific approved definition and research at the plan boundary.
        state = repo / ".project/STATE.md"
        state.write_text(state.read_text(encoding="utf-8").replace("phase: inspect", "phase: plan"), encoding="utf-8")
        for name, text in (("intent/INTENT.md", cycle.INTENT), ("research/SYNTHESIS.md", cycle.SYNTHESIS),
                           ("plan/PLAN.md", cycle.PLAN), ("tasks/T001-demo.md", cycle.TASK.format(today=cycle.TODAY))):
            fixture.write(".project/" + name, text.replace("app.py", slug + ".py").replace("Hello,", slug + ","))
        fixture.gate("workflow_run.py", "approve-plan", "--repo", str(repo),
                     "--expected-head", git(repo, "rev-parse", "HEAD"))
        for action, worker, expected in (("round", "coder", "done"), ("review", "reviewer", "pass")):
            command = shlex.join([sys.executable, str(repo.parent / (worker + ".py")), slug])
            receipt = fixture.gate("dispatch_driver.py", action, "--repo", str(repo), "--wave", "1",
                                   "--child-command", command, "--wait", "120",
                                   *(("--cycle", "1") if action == "review" else ()))
            self.assertEqual(receipt["status"], expected, receipt)
        current = pipeline_state.load_state(repo)[0]
        pipeline_state.transition_state(repo, current.json(), {"phase": "ship"}, "build done; final review pending")
        isolation.checkpoint(repo, git(repo, "rev-parse", "HEAD"), "build: final review",
                             "Why: build done; final review pending", [".project"])

    def ship(self, repo):
        fixture = cycle.FullCycleTests()
        fixture.repo = repo
        self.program(repo, "sync")
        head = git(repo, "rev-parse", "HEAD")
        fixture.gate("workflow_run.py", "prepare-final", "--repo", str(repo), "--expected-head", head)
        fixture.write(".project/review/FINAL.md", cycle.FINAL.format(head=head).replace("app.py", repo.name + ".py"))
        fixture.gate("check_handoffs.py", "final", "--repo", str(repo))

        def archive(action, *args):
            return fixture.gate("archive_milestone.py", action, "--repo", str(repo), *args)

        slug = ("--slug", repo.name)
        path = archive("prepare", *slug)["archive"]
        archive("render-manifest")
        archive("preflight")
        pipeline_state.record_shipment(repo, path, "archive preflight passed; shipment recorded")
        git(repo, "add", ".project")
        git(repo, "commit", "-m", pipeline_git.ship_subject(Path(path).name), "-m",
            pipeline_git.ship_commit_body(path, head))
        archive("validate")
        result = archive("integrate", *slug)
        archive("validate-integrated", *slug)
        self.program(repo, "finish")
        return result["integrate"]
