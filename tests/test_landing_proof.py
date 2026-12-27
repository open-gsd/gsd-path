"""A pull-request milestone counts as landed only when Git finds its work on the default branch."""

import copy
import shutil
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

from scripts import integration, pipeline_git
from scripts.archive_milestone import ArchiveError
from tests import test_archive_milestone  # the module: its test class must not run here again

BOUND = "gsd-path/M001"
LINES = [f"line {number}\n" for number in range(1, 21)]


def text(**changed: str) -> str:
    """The twenty-line file, with lines such as l3="..." replaced."""
    rows = list(LINES)
    for key, value in changed.items():
        rows[int(key[1:]) - 1] = value
    return "".join(rows)


SHIPPED = {"l3": "milestone 3\n", "l12": "milestone 12\n"}
PRODUCT = ("src/added.py", "src/edited.py", "src/gone.py", "src/moved.py", "src/original.py", "src/tool.sh")


class Shipment:
    """A shipped milestone that added, edited, deleted, renamed and chmodded files."""

    def __init__(self, root: Path, default: str = "main") -> None:
        self.fixture = test_archive_milestone.ArchiveMilestoneTests()
        self.default = default
        self.repo, self.remote, self.other = root / "primary", root / "origin.git", root / "other"
        self.repo.mkdir()
        self.fixture.make_publishable_bound_repo(self.repo, self.remote, default)
        self.fixture.enable_pull_request_integration(self.repo)
        src = self.repo / "src"
        (src / "edited.py").write_bytes(text().encode())
        (src / "gone.py").write_bytes(b"old\n")
        (src / "original.py").write_bytes(b"one\ntwo\nthree\n")
        (src / "tool.sh").write_bytes(b"echo tool\n")
        self.run(self.repo, "add", "src")
        self.run(self.repo, "commit", "-qm", "product before the milestone")
        self.run(self.repo, "push", "-q", "origin", f"HEAD:{default}")
        self.run(self.repo, "branch", "-f", default)
        self.run(self.repo, "commit", "-qm", "start the milestone", ".project/STATE.md")
        (src / "edited.py").write_bytes(text(**SHIPPED).encode())
        (src / "added.py").write_bytes(b"new\n")
        (src / "gone.py").unlink()
        (src / "original.py").rename(src / "moved.py")
        self.run(self.repo, "add", "-A", "src")
        self.run(self.repo, "update-index", "--chmod=+x", "src/tool.sh")
        self.run(self.repo, "commit", "-qm", "T001: product work")
        self.run(self.repo, "config", "core.fileMode", "false")
        self.fixture.restamp_final_review(self.repo)
        self.archive, self.ship = self.fixture.ship_canonical_bound(self.repo)
        self.run(self.repo, "push", "-q", "origin", BOUND)
        self.run(root, "clone", "-q", str(self.remote), str(self.other))
        for key, value in (("user.name", "t"), ("user.email", "t@example.invalid"), ("core.fileMode", "false")):
            self.run(self.other, "config", key, value)
        self.pull = {**self.fixture.merged_pull_request(self.ship, ""),
                     "base": {"ref": default}, "merged_at": None, "merge_commit_sha": None}

    def copy_to(self, root: Path) -> "Shipment":
        """The same shipment in a new directory; building one takes far longer than a copy."""
        ship = copy.deepcopy(self)
        for name in ("repo", "remote", "other"):
            source = getattr(self, name)
            setattr(ship, name, root / source.name)
            shutil.copytree(source, root / source.name, symlinks=True)
        for clone in (ship.repo, ship.other):
            ship.run(clone, "config", "remote.origin.url", str(ship.remote))
        return ship

    def run(self, repo: Path, *arguments: str) -> str:
        done = self.fixture.git(repo, *arguments)
        assert done.returncode == 0, (arguments, done.stderr)
        return done.stdout.strip()

    def push(self) -> str:
        self.run(self.other, "push", "-q", "origin", f"HEAD:{self.default}")
        return self.run(self.other, "rev-parse", "HEAD")

    def land(self, *paths: str) -> str:
        """Put these paths on the default branch as the ship commit has them."""
        for path in paths:
            self.run(self.other, "rm", "-rq", "--ignore-unmatch", path)
            if self.fixture.git(self.other, "cat-file", "-e", f"{self.ship}:{path}").returncode == 0:
                self.run(self.other, "checkout", self.ship, "--", path)
        self.run(self.other, "commit", "-qm", "landed: " + ", ".join(paths))
        return self.push()

    def write(self, path: str, content: str) -> str:
        """Later work on the default branch."""
        (self.other / path).write_bytes(content.encode())
        self.run(self.other, "add", path)
        self.run(self.other, "commit", "-qm", f"later work: {path}")
        return self.push()

    def back(self, *paths: str) -> str:
        """Take these paths back to what they were before the milestone."""
        base = self.run(self.repo, "rev-parse", f"{self.ship}~2")
        for path in paths:
            if self.fixture.git(self.other, "cat-file", "-e", f"{base}:{path}").returncode:
                self.run(self.other, "rm", "-q", path)
            else:
                self.run(self.other, "checkout", base, "--", path)
        self.run(self.other, "commit", "-qm", "revert")
        return self.push()

    def update_branch(self) -> str:
        """What the forge's "Update branch" button does to the pull request."""
        self.run(self.other, "switch", "-q", "-C", BOUND, f"origin/{BOUND}")
        self.run(self.other, "merge", "-q", "--no-ff", "-m", "Update branch", f"origin/{self.default}")
        head = self.run(self.other, "rev-parse", "HEAD")
        self.run(self.other, "push", "-q", "origin", BOUND)
        self.run(self.other, "switch", "-q", self.default)
        return head

    def merge(self, head: str) -> str:
        self.run(self.other, "merge", "-q", "--no-ff", "-m", "merge the pull request", head)
        landing = self.push()
        self.pull.update(state="closed", merged_at="2026-08-29T12:00:00Z", merge_commit_sha=landing)
        self.pull["head"]["sha"] = head
        return landing

    @contextmanager
    def forge(self):
        with mock.patch.object(integration, "github_repository", return_value="open-gsd/demo"), \
                mock.patch.object(integration, "run_command", side_effect=self.fixture.github_api([self.pull])):
            yield

    def integrate(self, adopt=None) -> dict:
        with self.forge():
            return integration.integrate(self.repo, "demo", adopt_landed=adopt)

    def validate(self) -> dict:
        with self.forge():
            return integration.validate_integrated(self.repo, "demo")

    def bind(self, landing: str, **options) -> dict:
        self.run(self.repo, "fetch", "-q", "origin")
        base = self.run(self.repo, "rev-parse", f"origin/{self.default}")
        return pipeline_git.bind_next_milestone_branch(
            self.repo, "gsd-path/M002", BOUND, self.ship, f"origin/{self.default}", base, landing, **options)

    def tags(self) -> str:
        return self.run(self.remote, "tag", "--list")

    def published(self) -> str:
        return self.run(self.remote, "for-each-ref", "--format=%(objectname)", f"refs/heads/{BOUND}")


class LandingProofTests(unittest.TestCase):
    built: dict = {}

    def shipment(self, default: str = "main") -> Shipment:
        if default not in self.built:
            shared = tempfile.TemporaryDirectory()
            self.addClassCleanup(shared.cleanup)
            self.addClassCleanup(self.built.clear)
            self.built[default] = Shipment(Path(shared.name).resolve(), default)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        return self.built[default].copy_to(Path(directory.name).resolve())

    def refuses(self, action, *names: str) -> str:
        with self.assertRaises((ArchiveError, pipeline_git.PipelineGitError)) as caught:
            action()
        for name in names:
            self.assertIn(name, str(caught.exception))
        return str(caught.exception)

    # A split landing, complete, also when the default branch is not main.
    def test_a_split_squash_that_landed_completely_counts(self) -> None:
        for default in ("main", "trunk"):
            with self.subTest(default=default):
                ship = self.shipment(default)
                ship.land(*PRODUCT[:3])
                ship.write("other.txt", "unrelated work\n")
                landing = ship.land(*PRODUCT[3:], ".project")
                self.refuses(ship.integrate, "closed without merging", "--adopt-landed")
                self.assertEqual(ship.integrate(landing)["landing"], landing)
                self.assertEqual(ship.integrate()["landing"], landing)
                self.assertEqual(ship.validate()["landing"], landing)
                self.assertEqual(ship.bind(landing)["status"], "bound")
                self.assertEqual(ship.published(), ship.ship)

    def test_each_kind_of_missing_change_is_named(self) -> None:
        ship = self.shipment()
        ship.land(".project")
        remaining = list(PRODUCT)
        message = self.refuses(lambda: ship.integrate(ship.run(ship.other, "rev-parse", "HEAD")), *PRODUCT)
        self.assertIn("integrate --adopt-landed", message)
        # One path at a time: an addition, an edit, a deletion, both halves of a rename, a mode.
        while remaining:
            tip = ship.land(remaining.pop(0))
            if remaining:
                message = self.refuses(lambda: ship.integrate(tip), *remaining)
                self.assertNotIn(set(PRODUCT).difference(remaining).pop(), message)
        self.assertEqual(ship.tags(), "")
        self.assertEqual(ship.integrate(tip)["landing"], tip)

    def test_an_equal_project_directory_alone_is_no_landing(self) -> None:
        ship = self.shipment()
        landing = ship.land(".project")
        self.refuses(lambda: ship.integrate(landing), "has not landed", *PRODUCT)
        # A tag that claims the landing proves nothing, at validation or at the handoff.
        ship.run(ship.repo, "fetch", "-q", "origin")
        ship.run(ship.repo, "tag", "--no-sign", "-a", "-m",
                 integration.adopted_landing_tag_message(ship.archive, ship.ship, landing),
                 f"milestone/{ship.archive}", landing)
        ship.run(ship.repo, "push", "-q", "origin", f"milestone/{ship.archive}")
        self.refuses(ship.integrate, *PRODUCT)
        self.refuses(ship.validate, *PRODUCT)
        self.refuses(lambda: ship.bind(landing), *PRODUCT)
        self.assertEqual(ship.run(ship.repo, "branch", "--show-current"), BOUND)

    def test_a_reverted_file_is_not_landed(self) -> None:
        ship = self.shipment()
        landing = ship.land(*PRODUCT, ".project")
        reverted = ship.back("src/added.py", "src/gone.py", "src/tool.sh")
        self.refuses(lambda: ship.integrate(reverted), "src/added.py", "src/gone.py", "src/tool.sh")
        self.refuses(lambda: ship.integrate(landing), "took", "src/added.py", "src/gone.py", "src/tool.sh")
        self.assertEqual(ship.tags(), "")
        landing = ship.land("src/added.py", "src/gone.py", "src/tool.sh")
        ship.integrate(landing)
        # A revert after the adoption counts at each later use, also of one part of a file
        # and below other work. Putting the work back is the way on.
        for content in (text(), text(l3=SHIPPED["l3"]), text(l3=SHIPPED["l3"], l20="later\n")):
            ship.write("src/edited.py", content)
            self.refuses(ship.validate, "took", "src/edited.py")
            self.refuses(ship.integrate, "src/edited.py")
            self.refuses(lambda: ship.bind(landing), "src/edited.py")
        ship.write("src/edited.py", text(**SHIPPED, l20="later\n"))
        self.assertEqual(ship.validate()["landing"], landing)
        self.assertEqual(ship.bind(landing)["status"], "bound")

    def test_later_work_on_a_landed_file_keeps_the_landing(self) -> None:
        ship = self.shipment()
        landing = ship.land(*PRODUCT, ".project")
        # Other lines, and more lines in a new file: the tip itself still proves the change.
        ship.write("src/added.py", "new\nmore\n")
        tip = ship.write("src/edited.py", text(**SHIPPED, l19="later\n"))
        self.assertIsNone(self.problem(ship, tip))
        # The milestone's own lines, rewritten: the tip proves nothing, so it does not count
        # by itself. The earlier commit that held everything does, and stays valid.
        tip = ship.write("src/edited.py", text(l3="rewritten\n", l12=SHIPPED["l12"]))
        self.refuses(lambda: ship.integrate(tip), "src/edited.py", "earlier commit")
        self.assertEqual(ship.integrate(landing)["landing"], landing)
        self.assertEqual(ship.validate()["landing"], landing)
        self.assertEqual(ship.bind(landing)["status"], "bound")

    def problem(self, ship: Shipment, landing: str):
        ship.run(ship.repo, "fetch", "-q", "origin")
        return integration._common.landed_changes_problem(
            ship.repo, ship.ship, landing, f"origin/{ship.default}")

    def test_work_pushed_straight_to_main_and_taken_back_is_still_missing(self) -> None:
        # The default branch then shares the first milestone commits, so a plain
        # merge base would hide them from the comparison.
        ship = self.shipment()
        ship.run(ship.other, "merge", "-q", "--ff-only", ship.ship)
        landing = ship.push()
        self.assertIsNone(self.problem(ship, landing))
        tip = ship.back("src/edited.py")
        self.assertIn("src/edited.py", self.problem(ship, tip))
        self.assertIn("src/edited.py", self.problem(ship, landing))

    def test_a_squash_merged_milestone_pull_request_can_be_adopted(self) -> None:
        ship = self.shipment()
        ship.run(ship.other, "merge", "-q", "--squash", f"origin/{BOUND}")
        ship.run(ship.other, "commit", "-qm", pipeline_git.ship_subject(ship.archive))
        landing = ship.push()
        ship.pull.update(merged_at="2026-08-29T12:00:00Z", merge_commit_sha=landing)
        ship.write("later.txt", "later\n")
        self.refuses(ship.integrate, "two-parent merge")
        self.assertEqual(ship.integrate(landing)["landing"], landing)
        ship.bind(landing)
        with ship.forge():
            proof = integration.validate_integrated(ship.repo, "demo", historical=True)
        self.assertEqual(proof["commit"], ship.ship)

    def test_a_pull_request_updated_with_the_default_branch_lands(self) -> None:
        for default in ("main", "trunk"):
            with self.subTest(default=default):
                ship = self.shipment(default)
                ship.write("other.txt", "one\n")
                ship.update_branch()
                ship.write("other.txt", "two\n")
                head = ship.update_branch()
                ship.pull.update(state="open")
                ship.pull["head"]["sha"] = head
                self.assertEqual(ship.integrate()["status"], "awaiting-merge")
                self.assertEqual(ship.published(), head)
                landing = ship.merge(head)
                self.refuses(lambda: ship.integrate(landing), "without --adopt-landed")
                self.assertEqual(ship.integrate()["landing"], landing)
                self.assertEqual(ship.validate()["landing"], landing)
                self.assertEqual(ship.bind(landing)["status"], "bound")
                self.assertEqual(ship.published(), "")

    def test_a_merge_with_an_extra_edit_is_no_clean_update(self) -> None:
        ship = self.shipment()
        ship.write("other.txt", "one\n")
        ship.update_branch()
        ship.run(ship.other, "switch", "-q", BOUND)
        (ship.other / "src/added.py").write_bytes(b"slipped in\n")
        ship.run(ship.other, "commit", "-qa", "--amend", "--no-edit")
        ship.run(ship.other, "push", "-qf", "origin", BOUND)
        head = ship.run(ship.other, "rev-parse", "HEAD")
        ship.run(ship.other, "switch", "-q", "main")
        ship.merge(head)
        self.refuses(ship.integrate, "not the clean merge")
        self.assertEqual(ship.tags(), "")

    def test_product_commits_after_the_ship_need_the_owner(self) -> None:
        ship = self.shipment()
        ship.run(ship.other, "switch", "-q", BOUND)
        (ship.other / "extra.py").write_bytes(b"not reviewed\n")
        ship.run(ship.other, "add", "extra.py")
        ship.run(ship.other, "commit", "-qm", "fix after the ship")
        ship.run(ship.other, "push", "-q", "origin", BOUND)
        head = ship.run(ship.other, "rev-parse", "HEAD")
        ship.run(ship.other, "switch", "-q", "main")
        ship.pull.update(state="open")
        ship.pull["head"]["sha"] = head
        self.refuses(ship.integrate, "extra.py", "another branch")
        self.assertEqual(ship.published(), head)
        landing = ship.merge(head)
        self.refuses(ship.integrate, "extra.py", "--adopt-landed")
        self.refuses(lambda: ship.integrate(landing), "delete that branch")
        ship.run(ship.remote, "update-ref", "-d", f"refs/heads/{BOUND}")
        self.assertEqual(ship.integrate(landing)["landing"], landing)
        self.assertEqual(ship.bind(landing, allow_remote_absent=True)["status"], "bound")

    def test_a_closed_pull_request_without_a_landing_stays_open_work(self) -> None:
        ship = self.shipment()
        tip = ship.write("other.txt", "unrelated\n")
        self.refuses(ship.integrate, "closed without merging", "Reopen it")
        self.refuses(lambda: ship.integrate(tip), "has not landed")
        self.refuses(ship.validate, "missing milestone tag")
        self.assertEqual(ship.tags(), "")

    def test_an_adoption_never_recreates_the_ship_branch(self) -> None:
        ship = self.shipment()
        landing = ship.land(*PRODUCT, ".project")
        ship.run(ship.remote, "update-ref", "-d", f"refs/heads/{BOUND}")
        self.refuses(lambda: ship.integrate(landing), f"git push origin {ship.ship}:refs/heads/{BOUND}")
        self.assertEqual((ship.published(), ship.tags()), ("", ""))
        ship.run(ship.repo, "push", "-q", "origin", f"{ship.ship}:refs/heads/{BOUND}")
        self.assertEqual(ship.integrate(landing)["landing"], landing)

    def test_an_interrupted_adoption_runs_again(self) -> None:
        ship = self.shipment()
        landing = ship.land(*PRODUCT, ".project")
        real = integration.run_git

        def stop(command: str, after: bool):
            def run(project, *arguments, **options):
                hit = arguments[0] == command and any("tags/milestone" in part or part.startswith("milestone/")
                                                      for part in arguments)
                if hit and not after:
                    raise KeyboardInterrupt
                done = real(project, *arguments, **options)
                if hit:
                    raise KeyboardInterrupt
                return done
            return mock.patch.object(integration, "run_git", side_effect=run)

        for command, after in (("tag", False), ("tag", True), ("push", False), ("push", True)):
            with self.subTest(command=command, after=after), stop(command, after):
                with self.assertRaises(KeyboardInterrupt):
                    ship.integrate(landing)
            if not after:
                self.assertEqual(ship.tags(), "")
            if (command, after) in (("tag", True), ("push", False)):
                # The local tag alone is no approval, and nobody publishes it.
                self.refuses(ship.integrate, f"--adopt-landed {landing}")
                self.assertEqual(ship.tags(), "")
        ship.write("other.txt", "the remote moved meanwhile\n")
        self.assertEqual(ship.integrate(landing)["landing"], landing)

        for step in ("_write_bind_next_journal", "_retire_members"):
            with mock.patch.object(pipeline_git, step, side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt):
                    ship.bind(landing)
        self.assertIn(ship.bind(landing)["status"], ("bound", "already-bound"))
        self.assertEqual(ship.published(), ship.ship)

    def test_a_revert_that_races_the_adoption_is_found(self) -> None:
        ship = self.shipment()
        landing = ship.land(*PRODUCT, ".project")
        real = integration.run_git

        def run(project, *arguments, **options):
            if arguments[0] == "push":
                ship.back("src/added.py")
            return real(project, *arguments, **options)

        with mock.patch.object(integration, "run_git", side_effect=run):
            self.refuses(lambda: ship.integrate(landing), "src/added.py")
        self.refuses(ship.validate, "src/added.py")
        self.refuses(lambda: ship.bind(landing), "src/added.py")

    def test_a_leftover_local_tag_does_not_block_another_landing(self) -> None:
        ship = self.shipment()
        first = ship.land(*PRODUCT, ".project")
        ship.run(ship.repo, "fetch", "-q", "origin")
        ship.run(ship.repo, "tag", "--no-sign", "-a", "-m",
                 integration.adopted_landing_tag_message(ship.archive, ship.ship, first),
                 f"milestone/{ship.archive}", first)
        second = ship.write("other.txt", "later\n")
        self.assertEqual(ship.integrate(second)["landing"], second)


if __name__ == "__main__":
    unittest.main()
