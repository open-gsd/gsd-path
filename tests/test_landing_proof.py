"""A pull-request milestone counts as landed only when Git finds its work on the default branch."""

import copy
import os
import re
import shutil
import subprocess
import tempfile
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

from scripts import _common, archive_milestone, integration, pipeline_git, pipeline_state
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


FIRST = "first\nold\nlast\n"
OTHER = "".join(f"other {number}\n" for number in range(1, 21))
MAIN = "".join(f"main {number}\n" for number in range(1, 21))
STATE = "---\nbranch: {}\nintegration: pull-request\n---\n"


class SmallRepository:
    """One repository with a shipped milestone, for the questions that only the proof answers."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.git("init", "-q", "-b", "main")
        for key, value in (("user.name", "t"), ("user.email", "t@example.invalid"),
                           ("core.autocrlf", "false"), ("core.fileMode", "false"), ("gc.auto", "0")):
            self.git("config", key, value)
        self.start = self.commit({
            ".project/STATE.md": STATE.format("gsd-path/M000"), "edited.py": text(), "short.py": FIRST,
            "gone.py": "old\n", "original.py": OTHER, "old.sh": "echo\n", "blob.bin": "\0one\n",
            "upstream.py": "one\n", "main.py": MAIN})
        self.git("switch", "-qc", "work")
        self.commit({".project/STATE.md": STATE.format(BOUND)})
        self.commit({"impl.py": "# header\n"})
        self.worked = self.commit({
            "impl.py": "# header\nimplementation\n", "edited.py": text(**SHIPPED),
            "short.py": "first\nfeature\nlast\n", "gone.py": None, "original.py": None, "moved.py": OTHER,
            "blob.bin": "\0two\n", "run.sh": "echo run\n"}, executable=("old.sh", "run.sh"))
        self.ship = self.commit({".project/archive/001-demo/MANIFEST.md": "shipped\n"},
                                message="ship\n\nArchive: .project/archive/001-demo")
        self.git("switch", "-q", "main")
        self.landing = self.squash()

    def git(self, *arguments: str) -> str:
        done = subprocess.run(["git", *arguments], cwd=self.root, capture_output=True, text=True, encoding="utf-8")
        assert done.returncode == 0, (arguments, done.stderr)
        return done.stdout.strip()

    def commit(self, files: dict, *, message: str = "work", executable=(), plain=()) -> str:
        for path, content in files.items():
            if content is None:
                self.git("rm", "-q", path)
                continue
            (self.root / path).parent.mkdir(parents=True, exist_ok=True)
            (self.root / path).write_bytes(content.encode())
        self.git("add", "-A")
        for flag, paths in (("+x", executable), ("-x", plain)):
            if paths:
                self.git("update-index", f"--chmod={flag}", *paths)
        self.git("commit", "-qm", message, "--allow-empty")
        return self.git("rev-parse", "HEAD")

    def squash(self) -> str:
        self.git("merge", "-q", "--squash", "work")
        self.git("commit", "-qm", "squash")
        return self.git("rev-parse", "HEAD")

    def accept(self, *paths: str, landing=None) -> list:
        return _common.landed_changes(self.root, self.ship, landing or self.landing, "main", paths)

    def problem(self, landing=None, tip="main"):
        return _common.landed_changes_problem(self.root, self.ship, landing or self.landing, tip)


class WorkInCommitTests(unittest.TestCase):
    """The proof alone: is the milestone's work in this commit?"""

    @classmethod
    def setUpClass(cls) -> None:
        shared = tempfile.TemporaryDirectory()
        cls.addClassCleanup(shared.cleanup)
        cls.template = SmallRepository(Path(shared.name).resolve())

    def small(self) -> SmallRepository:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        repository = copy.copy(self.template)
        repository.root = Path(directory.name).resolve() / "copy"
        shutil.copytree(self.template.root, repository.root, symlinks=True)
        return repository

    def names(self, problem: str) -> set:
        """The files that a refusal names, in either list."""
        self.assertIsNotNone(problem)
        return {name for listed in re.findall(r"(?:landing \w+|later): (.*?)\. (?=Changed|Put)", problem)
                for name in listed.split(", ")}

    def synced(self, before=lambda small: None, resolve=None, after=lambda small: None) -> SmallRepository:
        """A milestone that merged main once before its ship and then landed as one squash.

        `before` works on main; `resolve` changes files inside the merge; `after` works on the milestone.
        """
        small = self.small()
        small.git("reset", "-q", "--hard", small.start)
        before(small)
        small.git("switch", "-q", "work")
        small.git("reset", "-q", "--hard", small.worked)
        subprocess.run(["git", "merge", "-q", "--no-ff", "--no-commit", "main"], cwd=small.root, capture_output=True)
        small.commit(resolve or {}, message="sync")
        after(small)
        small.ship = small.commit({".project/archive/001-demo/MANIFEST.md": "shipped\n"},
                                  message="ship\n\nArchive: .project/archive/001-demo")
        small.git("switch", "-q", "main")
        small.landing = small.squash()
        self.assertIsNone(small.problem())
        return small

    def test_work_that_is_still_there_counts(self) -> None:
        small = self.small()
        self.assertIsNone(small.problem())
        for label, files in (
            ("later work on other lines", {"edited.py": text(**SHIPPED, l19="later\n")}),
            ("later work in the renamed file", {"moved.py": OTHER + "later\n"}),
            ("a later rename of the changed file", {"edited.py": None, "renamed.py": text(**SHIPPED)}),
            ("a move into a folder of the same name", {"edited.py": None, "edited.py/main": text(**SHIPPED)}),
            ("an unrelated binary file", {"other.bin": "\0later\n"}),
        ):
            with self.subTest(label):
                tip = small.commit(files)
                self.assertIsNone(small.problem())
                self.assertIsNone(small.problem(landing=tip))
            small.git("reset", "-q", "--hard", small.landing)

    def test_a_commit_without_all_of_the_work_is_refused_by_name(self) -> None:
        small = self.small()
        for number, (label, files, plain, named) in enumerate((
            ("header kept, implementation reverted", {"impl.py": "# header\n"}, (), "impl.py"),
            ("changed file removed", {"edited.py": None}, (), "edited.py"),
            ("new file removed", {"run.sh": None}, (), "run.sh"),
            ("mode of a new file dropped", {}, ("run.sh",), "run.sh"),
            ("mode of a changed file dropped", {}, ("old.sh",), "old.sh"),
            ("one of two parts taken back", {"edited.py": text(l3=SHIPPED["l3"])}, (), "edited.py"),
            ("a part taken back below later work",
             {"edited.py": text(l3=SHIPPED["l3"], l20="later\n")}, (), "edited.py"),
            ("taken back, then the next line edited", {"short.py": "different\nold\nlast\n"}, (), "short.py"),
            ("the same line rewritten", {"short.py": "first\nrewritten\nlast\n"}, (), "short.py"),
            ("deleted file returned", {"gone.py": "old\n"}, (), "gone.py"),
            ("rename taken back", {"moved.py": None, "original.py": OTHER}, (), "moved.py"),
            ("binary file taken back", {"blob.bin": "\0one\n"}, (), "blob.bin"),
            ("binary file changed again", {"blob.bin": "\0three\n"}, (), "blob.bin"),
        )):
            with self.subTest(label):
                tip = small.commit(files, plain=plain)
                problems = [small.problem() or "accepted as landed"]
                self.assertIn("Changed later: ", problems[0])
                if number < 4:  # the same question about the landing itself
                    problems.append(small.problem(landing=tip) or "accepted as landed")
                    self.assertIn(f"Not in the landing {tip}: ", problems[1])
                for problem in problems:
                    self.assertIn(named, self.names(problem))
                    self.assertLessEqual(self.names(problem), {named, "original.py", "moved.py"}
                                         if named == "moved.py" else {named})
            small.git("reset", "-q", "--hard", small.landing)

    def test_work_of_the_default_branch_in_the_milestone_is_not_the_milestones(self) -> None:
        def upstream(small):
            # A part of the milestone lands early, and upstream has work of its own.
            small.git("checkout", "-q", small.worked, "--", "run.sh")
            small.commit({"upstream.py": "two\n", "theirs.py": "theirs\n", "short.py": "first\nupstream\nlast\n",
                          "edited.py": text(l18="upstream\n")})

        small = self.synced(upstream, {"short.py": "first\nfeature\nlast\n"})
        small.commit({"upstream.py": "three\n"})
        self.assertIsNone(small.problem())
        small.commit({"upstream.py": "one\n", "theirs.py": None})
        self.assertIsNone(small.problem())
        # While a file of the milestone is gone, its work may stand anywhere: nothing is left out.
        small.commit({"run.sh": None})
        self.assertEqual(self.names(small.problem()), {"run.sh", "upstream.py", "theirs.py"})
        # In a file that both changed, upstream's part counts too: a person decides, and that leads on.
        small.git("checkout", "-q", small.ship, "--", "run.sh")
        tip = small.commit({"edited.py": text(**SHIPPED)})
        self.assertEqual(self.names(small.problem()), {"edited.py"})
        self.assertEqual(self.names(small.problem(landing=tip)), {"edited.py"})
        self.assertEqual(len(small.accept("edited.py")), 1)

    def test_a_part_that_landed_alone_and_left_main_again_is_missing(self) -> None:
        def upstream(small):
            small.git("merge", "-q", "--no-ff", "-m", "the product part", small.worked)
            small.commit({"run.sh": "echo run\necho more\n"})

        # Without the milestone's work in main, that sync is a modify/delete conflict.
        small = self.synced(upstream)
        tip = small.commit({"run.sh": None})
        self.assertIn("Changed later: run.sh. ", small.problem())
        self.assertIn(f"Not in the landing {tip}: run.sh. ", small.problem(landing=tip))

    def test_all_that_the_milestone_brought_in_is_its_own(self) -> None:
        def by_hand(small):
            small.commit({"upstream.py": "two\n"})

        def branch(small):
            small.git("switch", "-qc", "task", small.worked)
            small.commit({"task.py": "task\n"})
            small.git("switch", "-q", "work")
            small.git("merge", "-q", "--no-ff", "-m", "merge the task", "task")

        def renamed(small):
            small.git("checkout", "-q", small.worked, "--", "edited.py")
            small.commit({})
            small.commit({"edited.py": None, "renamed.py": text(**SHIPPED)})

        def rewritten(small):
            small.git("checkout", "-q", small.worked, "--", "edited.py")
            small.commit({})
            small.commit({"edited.py": None, "renamed.py": "nothing like it\n" * 5})

        def absorbed(small):
            small.git("checkout", "-q", small.worked, "--", "impl.py")
            small.commit({})
            small.commit({"impl.py": None, "upstream.py": "one\n# header\nimplementation\n"})

        for label, options, lost in (
            ("a change made inside the sync", {"before": by_hand, "resolve": {"upstream.py": "both\n"}}, "upstream.py"),
            ("a branch other than main", {"before": by_hand, "after": branch}, "task.py"),
            ("a file that the sync renamed", {"before": renamed}, "renamed.py"),
            ("a file whose new name is unsure", {"before": rewritten, "resolve": {"edited.py": None}}, "renamed.py"),
            ("a part that upstream moved into its own file", {"before": absorbed, "resolve": {"impl.py": None}},
             "upstream.py"),
        ):
            with self.subTest(label):
                small = self.synced(**options)
                small.commit({lost: "one\n" if lost == "upstream.py" else None})
                self.assertEqual(self.names(small.problem()), {lost})

    def test_a_file_that_is_gone_or_back_under_another_name_is_asked_about(self) -> None:
        def upstream(small):
            small.commit({"theirs.py": "theirs\n"})
            small.commit({"copy.py": text()})

        small = self.synced(upstream)
        for label, files, named in (
            ("moved into a folder of the same name", {"edited.py": None, "copy.py": None, "edited.py/main": text()},
             {"edited.py", "edited.py/main", "copy.py"}),
            ("a deleted file is back as another one", {"legacy.py": "old\n"}, {"legacy.py"}),
            ("renamed without the lines", {"edited.py": None, "copy.py": None, "renamed.py": text()},
             {"edited.py", "renamed.py", "copy.py"}),
            ("renamed onto a name of upstream", {"edited.py": None, "copy.py": None, "theirs.py": text()},
             {"edited.py", "theirs.py", "copy.py"}),
            ("copied before the sync, the original deleted now", {"edited.py": None}, {"edited.py", "copy.py"}),
        ):
            with self.subTest(label):
                small.commit({path: content for path, content in files.items() if content is None} or {"a": "a\n"})
                tip = small.commit({path: content for path, content in files.items() if content is not None})
                self.assertEqual(self.names(small.problem()), named)
                self.assertEqual(self.names(small.problem(landing=tip)), named)
                self.assertEqual(len(small.accept(*named)), len(named))
            small.git("reset", "-q", "--hard", small.landing)

    def test_upstream_may_rename_its_own_files_after_a_sync(self) -> None:
        small = self.synced(lambda small: small.commit(
            {"main.py": MAIN.replace("main 3\n", "sync\n"), "theirs.py": OTHER.replace("other", "theirs")}))
        small.commit({"main.py": None, "theirs.py": None, "upstream.py": None})
        small.commit({"main2.py": MAIN.replace("main 3\n", "sync\n"), "theirs2.py": OTHER.replace("other", "theirs"),
                      "upstream2.py": "one\n"})
        self.assertIsNone(small.problem())
        # Changed again on the lines from before the sync, only the new name asks.
        small.commit({"main2.py": MAIN.replace("main 3\n", "again\n")})
        self.assertEqual(self.names(small.problem()), {"main2.py"})
        self.assertEqual(len(small.accept("main2.py")), 1)

    def test_names_are_real_paths_and_each_can_be_accepted(self) -> None:
        small = self.small()
        partial = small.commit({"run.sh": None})
        small.commit({"impl.py": None, "edited.py": None, "renamed.py": text(l3=SHIPPED["l3"])})
        small.commit({"impl.py/part.py": "# header\nimplementation\n", "short.py": "first\nother\nlast\n"})
        problem = small.problem(landing=partial)
        self.assertIn(f"Not in the landing {partial}: run.sh. Changed later: edited.py, impl.py, renamed.py, "
                      "short.py. ", problem)
        for made_up in ("impl.py~theirs", "impl.py/part.py", "run.sh~theirs"):
            with self.assertRaisesRegex(ValueError, f"need no decision: {made_up}"):
                small.accept(made_up, landing=partial)
        with self.assertRaisesRegex(ValueError, "Changed later: impl.py. Put"):
            small.accept("run.sh", "edited.py", "renamed.py", "short.py", landing=partial)
        lines = small.accept("run.sh", "edited.py", "impl.py", "renamed.py", "short.py", landing=partial)
        self.assertEqual(lines[:3], [
            'Accepted: absent "run.sh"', 'Accepted: absent "edited.py"',
            f'Accepted: 040000 tree {small.git("rev-parse", "main:impl.py")} "impl.py"'])

    def test_milestone_work_pushed_straight_to_main_is_measured_from_the_start(self) -> None:
        # The default branch then shares the first milestone commits, so a plain
        # merge base would hide them from the comparison.
        small = self.small()
        small.git("reset", "-q", "--hard", small.start)
        small.git("merge", "-q", "--ff-only", "work")
        self.assertIsNone(small.problem(landing=small.ship))
        small.commit({"edited.py": text()})
        self.assertEqual(self.names(small.problem(landing=small.ship)), {"edited.py"})

    def test_settings_and_merge_drivers_do_not_change_the_answer(self) -> None:
        small = self.small()
        small.commit({"edited.py": text(**SHIPPED, l19="later\n"), "moved.py": OTHER + "later\n"})
        self.assertIsNone(small.problem())
        rules = "* merge=always\n*.sh merge=union\nmoved.py -merge\n"
        small.commit({".gitattributes": rules})
        (small.root / ".git/info").mkdir(exist_ok=True)
        (small.root / ".git/info/attributes").write_text(rules)
        for key, value in (("merge.always.driver", "true"), ("merge.default", "always"), ("merge.renames", "false"),
                           ("diff.renames", "false"), ("merge.directoryRenames", "true"), ("merge.renormalize", "true")):
            small.git("config", key, value)
        settings = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "merge.renames", "GIT_CONFIG_VALUE_0": "false"}
        with mock.patch.dict(os.environ, settings):
            before = small.git("count-objects")
            self.assertIsNone(small.problem())
            self.assertEqual(small.git("count-objects"), before)
            small.commit({"short.py": "different\nold\nlast\n", "impl.py": "# header\n"})
            self.assertEqual(self.names(small.problem()), {"short.py", "impl.py"})

    def test_many_changed_files_take_seconds(self) -> None:
        small = self.small()
        small.git("reset", "-q", "--hard", small.start)

        def files(count: int, **changed: str) -> str:
            return "".join(f"M 100644 inline lib/{n % 50}/{n}.py\ndata <<E\n" + text(l1=f"file {n}\n", **changed)
                           + "E\n" for n in range(count))

        def commit(mark: int, branch: str, parent: str, content: str) -> str:
            return (f"commit refs/heads/{branch}\nmark :{mark}\ncommitter t <t> {mark} +0000\n"
                    "data <<E\nwork\n\n"
                    f"Archive: .project/archive/001-demo\nE\nfrom {parent}\n{content}\n")

        shipped = ("M 100644 inline .project/STATE.md\ndata <<E\n" + STATE.format(BOUND) + "E\n"
                   + files(100, l5="milestone\n"))
        # Straight into the object store: a checkout of 5,000 files proves nothing.
        stream = (commit(1, "main", small.start, files(5000)) + commit(2, "work", ":1", shipped)
                  + commit(3, "main", ":1", shipped)
                  + commit(4, "later", ":3", files(100, l5="milestone\n", l15="later\n")))
        subprocess.run(["git", "fast-import", "--quiet", "--force"], cwd=small.root, input=stream.encode(), check=True)
        small.ship, small.landing = small.git("rev-parse", "work"), small.git("rev-parse", "main")
        real, calls, seconds = _common.run_git, [], []

        def count(repo, *arguments, **options):
            calls.append(arguments[0])
            return real(repo, *arguments, **options)

        with mock.patch.object(_common, "run_git", side_effect=count):
            while len(seconds) < 3 and min(seconds, default=5) >= 5:  # a busy machine may slow one attempt
                began = time.monotonic()
                self.assertIsNone(small.problem(tip="later"))
                seconds.append(time.monotonic() - began)
        self.assertLess(len(calls) / len(seconds), 16)
        self.assertLess(min(seconds), 5)

    def test_no_answer_from_git_is_a_refusal_with_the_reason(self) -> None:
        small = self.small()
        real = _common.run_git

        def old_git(repo, *arguments, **options):
            if arguments[0] == "merge-tree":
                return subprocess.CompletedProcess(arguments, 129, "", "usage: git merge-tree")
            return real(repo, *arguments, **options)

        with mock.patch.object(_common, "run_git", side_effect=old_git):
            problem = small.problem() or "accepted as landed"
        self.assertIn("needs Git 2.38 or later", problem)
        self.assertIn("usage: git merge-tree", problem)
        self.assertIn("first-parent", small.problem(landing=small.ship))
        # A blob that a partial clone does not have.
        blob = small.git("rev-parse", f"{small.ship}:short.py")
        small.commit({"short.py": "different\nold\nlast\n"})
        stored = small.root / ".git/objects" / blob[:2] / blob[2:]
        stored.chmod(0o600)
        stored.unlink()
        self.assertIn(blob, small.problem())
        small.git("switch", "-q", "--orphan", "elsewhere")
        tip = small.commit({".project/STATE.md": STATE.format("x")})
        self.assertIsNotNone(small.problem(landing=tip, tip="elsewhere"))


class Shipment:
    """A shipped milestone that added, edited, deleted, renamed and chmodded files."""

    def __init__(self, root: Path, default: str = "main", syncs: int = 0) -> None:
        self.fixture = test_archive_milestone.ArchiveMilestoneTests()
        self.default = default
        self.validated: dict = {}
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
        self.sync(syncs)
        self.fixture.restamp_final_review(self.repo)
        self.archive, self.ship = self.fixture.ship_canonical_bound(self.repo)
        self.run(self.repo, "push", "-q", "origin", BOUND)
        self.run(root, "clone", "-q", str(self.remote), str(self.other))
        for key, value in (("user.name", "t"), ("user.email", "t@example.invalid"), ("core.fileMode", "false")):
            self.run(self.other, "config", key, value)
        self.pull = {**self.fixture.merged_pull_request(self.ship, ""),
                     "base": {"ref": default}, "merged_at": None, "merge_commit_sha": None}

    def sync(self, syncs: int) -> None:
        """Merge main into the milestone before the ship, last after the product commit landed there alone.

        With two syncs the last one has two merge bases.
        """
        product = self.run(self.repo, "rev-parse", "HEAD")
        for left in range(syncs, 0, -1):
            self.run(self.repo, "switch", "-q", self.default)
            if left == 1:
                self.run(self.repo, "merge", "-q", "--no-ff", "-m", "the product part", product)
            path = self.repo / ("src/added.py" if left == 1 else "other.txt")
            path.write_bytes((path.read_bytes() if path.exists() else b"") + b"work on main\n")
            self.run(self.repo, "add", str(path))
            self.run(self.repo, "commit", "-qm", "work on main")
            self.run(self.repo, "push", "-q", "origin", self.default)
            self.run(self.repo, "switch", "-q", BOUND)
            if left == 1:
                bases = self.run(self.repo, "merge-base", "--all", BOUND, self.default).split()
                assert len(bases) == syncs, bases
            self.run(self.repo, "merge", "-q", "--no-ff", "-m", "sync main", self.default)

    def copy_to(self, root: Path) -> "Shipment":
        """The same shipment in a new directory; building one takes far longer than a copy."""
        ship = copy.deepcopy(self)
        ship.validated = self.validated  # shared: every copy has the same archive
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
        return self.write_on(self.default, path, content)

    def write_on(self, branch: str, path: str, content: str) -> str:
        (self.other / path).write_bytes(content.encode())
        self.run(self.other, "add", path)
        self.run(self.other, "commit", "-qm", f"later work: {path}")
        self.run(self.other, "push", "-q", "origin", f"HEAD:{branch}")
        return self.run(self.other, "rev-parse", "HEAD")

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

    def archive_validation(self, real):
        """The shipped archive never changes and is not the question here: validate each state of it once."""
        def validate(repo, *, historical=False):
            state = (self.ship, self.run(repo, "rev-parse", "HEAD"))
            if historical or state not in self.validated:
                result = real(repo, historical=historical)
                if historical:
                    return result
                self.validated[state] = result
            return copy.deepcopy(self.validated[state])
        return validate

    @contextmanager
    def forge(self):
        validation = self.archive_validation(archive_milestone.validate)
        with mock.patch.object(integration, "github_repository", return_value="open-gsd/demo"), \
                mock.patch.object(archive_milestone, "validate", side_effect=validation), \
                mock.patch.object(integration, "run_command", side_effect=self.fixture.github_api([self.pull])):
            yield

    def integrate(self, adopt=None, accept=()) -> dict:
        options = {"accept_later": accept} if accept else {}
        with self.forge():
            return integration.integrate(self.repo, "demo", adopt_landed=adopt, **options)

    def validate(self) -> dict:
        with self.forge():
            return integration.validate_integrated(self.repo, "demo")

    def bind(self, landing: str, **options) -> dict:
        self.run(self.repo, "fetch", "-q", "origin")
        base = self.run(self.repo, "rev-parse", f"origin/{self.default}")
        return pipeline_git.bind_next_milestone_branch(
            self.repo, "gsd-path/M002", BOUND, self.ship, f"origin/{self.default}", base, landing, **options)

    def tag_objects(self) -> tuple:
        """The milestone tag on origin and in the local repository."""
        return tuple(self.run(repo, "for-each-ref", "--format=%(objectname)", "refs/tags/milestone")
                     for repo in (self.remote, self.repo))

    def tags(self) -> str:
        return self.run(self.remote, "tag", "--list")

    def published(self) -> str:
        return self.run(self.remote, "for-each-ref", "--format=%(objectname)", f"refs/heads/{BOUND}")


class LandingProofTests(unittest.TestCase):
    built: dict = {}

    def shipment(self, default: str = "main", syncs: int = 0) -> Shipment:
        if (default, syncs) not in self.built:
            shared = tempfile.TemporaryDirectory()
            self.addClassCleanup(shared.cleanup)
            self.addClassCleanup(self.built.clear)
            self.built[default, syncs] = Shipment(Path(shared.name).resolve(), default, syncs)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        return self.built[default, syncs].copy_to(Path(directory.name).resolve())

    def refuses(self, action, *names: str) -> str:
        with self.assertRaises((ArchiveError, pipeline_git.PipelineGitError)) as caught:
            action()
        for name in names:
            self.assertIn(name, str(caught.exception))
        return str(caught.exception)

    # A split landing, complete, also when the default branch is not main.
    def test_a_split_squash_that_landed_completely_counts(self) -> None:
        ship = self.shipment()
        first = ship.land(*PRODUCT[:3])
        self.refuses(lambda: ship.integrate(first), "as shipped")
        landing = ship.land(*PRODUCT[3:], ".project")
        self.refuses(ship.integrate, "closed without merging", "--adopt-landed")
        self.assertEqual(ship.integrate(landing)["landing"], landing)
        self.assertEqual(ship.integrate()["landing"], landing)
        self.assertEqual(ship.bind(landing)["status"], "bound")
        self.assertEqual(ship.published(), ship.ship)

    def test_a_split_landing_on_another_default_branch(self) -> None:
        ship = self.shipment("trunk")
        ship.land(*PRODUCT[:3])
        landing = ship.land(*PRODUCT[3:], ".project")
        self.assertEqual(ship.integrate(landing)["landing"], landing)
        self.assertEqual(ship.bind(landing)["status"], "bound")

    def test_an_equal_project_directory_alone_is_no_landing(self) -> None:
        ship = self.shipment()
        landing = ship.land(".project")
        self.refuses(lambda: ship.integrate(landing), "not proven", *PRODUCT)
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

    def test_a_split_landing_whose_product_part_is_taken_back_is_not_landed(self) -> None:
        ship = self.shipment()
        landing = ship.land(*PRODUCT, ".project")
        ship.back(*PRODUCT[:3])
        self.refuses(lambda: ship.integrate(landing), "Changed later: " + ", ".join(PRODUCT[:3]))
        self.assertEqual(ship.tags(), "")
        ship.land(*PRODUCT[:3])
        ship.integrate(landing)
        ship.back("src/tool.sh")
        self.refuses(ship.validate, "src/tool.sh")
        self.refuses(lambda: ship.bind(landing), "src/tool.sh")
        self.assertEqual(ship.run(ship.repo, "branch", "--show-current"), BOUND)
        # Putting the work back is a way on.
        ship.land("src/tool.sh")
        self.assertEqual(ship.bind(landing)["status"], "bound")

    def test_a_person_accepts_one_content_of_a_later_change(self) -> None:
        ship = self.shipment()
        ship.land(".project", *PRODUCT[1:])
        partial = ship.run(ship.other, "rev-parse", "HEAD")
        self.refuses(lambda: ship.integrate(partial), f"Not in the landing {partial}: src/added.py. ")
        landing = ship.land("src/added.py")
        ship.write("src/edited.py", text(l3="rewritten\n", l12=SHIPPED["l12"]))
        ship.back("src/added.py")
        self.refuses(lambda: ship.integrate(landing), "src/added.py, src/edited.py", "--accept-later", "a person")
        self.refuses(lambda: ship.integrate(landing, ["src/added.py"]), ": src/edited.py.")
        self.refuses(lambda: ship.integrate(landing, ["src/added.py", "src/edited.py", "src/tool.sh"]),
                     "need no decision: src/tool.sh")
        self.assertEqual(ship.tags(), "")
        ship.integrate(landing, ["src/added.py", "src/edited.py"])
        self.assertEqual(ship.validate()["landing"], landing)
        record = ship.run(ship.remote, "for-each-ref", "--format=%(contents)", "refs/tags/milestone")
        self.assertIn(f"Landing: {landing}\n", record)
        self.assertIn('Accepted: absent "src/added.py"', record)
        # Another change of the file asks again; the published record then takes the new content.
        ship.write("src/edited.py", text(l3="rewritten again\n", l12=SHIPPED["l12"]))
        self.refuses(ship.validate, ": src/edited.py.")
        self.refuses(lambda: ship.bind(landing), ": src/edited.py.")
        with mock.patch.object(integration, "run_git", side_effect=self.stop_at_tag_push(integration.run_git)):
            with self.assertRaises(KeyboardInterrupt):
                ship.integrate(accept=["src/edited.py"])
        # The local record alone is no decision.
        self.refuses(ship.integrate, ": src/edited.py.")
        self.assertEqual(ship.integrate(accept=["src/edited.py"])["landing"], landing)
        self.assertEqual(ship.bind(landing)["status"], "bound")

    def stop_at_tag_push(self, real):
        def run(project, *arguments, **options):
            if arguments[0] == "push":
                raise KeyboardInterrupt
            return real(project, *arguments, **options)
        return run

    def test_accept_later_reaches_integrate_from_the_command_line(self) -> None:
        with mock.patch.object(integration, "integrate", return_value={}) as called:
            code = archive_milestone.main([
                "integrate", "--repo", ".", "--slug", "demo", "--adopt-landed", "a" * 40,
                "--accept-later", "one.py", "--accept-later", "two words.py"])
        self.assertEqual(code, 0)
        self.assertEqual(called.call_args.args[3:], ("a" * 40, ["one.py", "two words.py"]))

    def test_a_squash_merged_milestone_pull_request_can_be_adopted(self) -> None:
        ship = self.shipment()
        ship.run(ship.other, "merge", "-q", "--squash", f"origin/{BOUND}")
        ship.run(ship.other, "commit", "-qm", pipeline_git.ship_subject(ship.archive))
        landing = ship.push()
        ship.pull.update(merged_at="2026-08-29T12:00:00Z", merge_commit_sha=landing)
        ship.write("later.txt", "later\n")
        self.refuses(ship.integrate, "two-parent merge", f"integrate --adopt-landed {landing}")
        self.assertEqual(ship.integrate(landing)["landing"], landing)
        ship.bind(landing)
        with ship.forge():
            proof = integration.validate_integrated(ship.repo, "demo", historical=True)
        self.assertEqual(proof["commit"], ship.ship)

    def test_a_pull_request_updated_with_the_default_branch_lands(self) -> None:
        ship = self.shipment()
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
        self.assertEqual(ship.bind(landing)["status"], "bound")
        self.assertEqual(ship.published(), "")

    def test_an_updated_pull_request_on_another_default_branch_lands(self) -> None:
        ship = self.shipment("trunk")
        ship.write("other.txt", "one\n")
        landing = ship.merge(ship.update_branch())
        self.assertEqual(ship.integrate()["landing"], landing)
        self.assertEqual(ship.bind(landing)["status"], "bound")

    def test_a_file_taken_out_after_an_updated_pull_request_is_missing(self) -> None:
        ship = self.shipment()
        ship.write("other.txt", "one\n")
        landing = ship.merge(ship.update_branch())
        ship.back("src/tool.sh", "src/added.py")
        self.refuses(ship.integrate, "Changed later: src/added.py, src/tool.sh. ")
        self.assertEqual(ship.tags(), "")
        ship.land("src/tool.sh", "src/added.py")
        ship.integrate()
        ship.back("src/added.py")
        self.refuses(ship.validate, "src/added.py")
        self.refuses(lambda: ship.bind(landing), "src/added.py")
        # An earlier version could start this handoff; the recovery asks the same question.
        with mock.patch.object(_common, "landed_changes_problem", return_value=None), \
                mock.patch.object(pipeline_git, "retire_previous_branch", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                ship.bind(landing)
            self.assertEqual(pipeline_state.status_state(ship.repo)["route"]["action"], "resume-next-handoff")
        with self.assertRaisesRegex(pipeline_state.PipelineStateError, "not proven.*src/added.py"):
            pipeline_state.status_state(ship.repo)
        ship.run(ship.repo, "switch", "-q", BOUND)
        ship.run(ship.repo, "branch", "-D", "gsd-path/M002")
        pipeline_git.bind_next_journal_path(ship.repo, "gsd-path/M002").unlink()
        # Also when the bound branch on origin is back at the ship commit.
        ship.run(ship.remote, "update-ref", f"refs/heads/{BOUND}", ship.ship)
        self.refuses(lambda: ship.bind(landing), "src/added.py")
        self.assertEqual(ship.integrate(accept=["src/added.py"])["landing"], landing)
        self.assertEqual(ship.bind(landing)["status"], "bound")

    def test_a_file_taken_out_before_the_update_is_missing_at_the_landing(self) -> None:
        ship = self.shipment()
        # The product part lands as its own merge and loses a file; the update keeps it lost.
        ship.run(ship.other, "merge", "-q", "--no-ff", "-m", "product part", f"{ship.ship}~1")
        ship.back("src/added.py")
        head = ship.update_branch()
        landing = ship.merge(head)
        self.refuses(ship.integrate, f"Not in the landing {landing}: src/added.py. ", "--adopt-landed")
        self.assertEqual(ship.tags(), "")
        self.refuses(lambda: ship.bind(landing), "integration proof")
        # The way on: land the file, and name the commit that holds everything.
        complete = ship.land("src/added.py")
        self.refuses(lambda: ship.integrate(complete), "holds all its commits", "delete that branch")
        ship.run(ship.remote, "update-ref", "-d", f"refs/heads/{BOUND}")
        self.assertEqual(ship.integrate(complete)["landing"], complete)

    def test_a_moved_branch_is_deleted_only_when_its_commits_are_kept(self) -> None:
        ship = self.shipment()
        ship.merge(ship.ship)
        ship.run(ship.repo, "fetch", "-q", "origin")
        ship.run(ship.other, "switch", "-qC", BOUND, ship.ship)
        ship.write_on(BOUND, "newer.txt", "not on main\n")
        live = ship.published()
        ship.run(ship.repo, "fetch", "-q", "origin")
        keep = lambda: integration.require_ship_kept(ship.repo, BOUND, ship.ship, "origin/main", live)
        message = self.refuses(keep, f"git push origin {live}:refs/heads/kept-M001")
        self.assertLess(message.index("git push"), message.index("delete that branch"))
        ship.run(ship.remote, "update-ref", "refs/heads/main", live)
        ship.run(ship.repo, "fetch", "-q", "origin")
        self.assertNotIn("git push", self.refuses(keep, "delete that branch"))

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
        self.refuses(lambda: ship.integrate(tip), "as shipped")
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
                hit = arguments[0] == command
                if hit and not after:
                    raise KeyboardInterrupt
                done = real(project, *arguments, **options)
                if hit:
                    raise KeyboardInterrupt
                return done
            return mock.patch.object(integration, "run_git", side_effect=run)

        for command, after in (("mktag", True), ("push", False), ("push", True), ("update-ref", False)):
            with self.subTest(command=command, after=after):
                with stop(command, after), self.assertRaises(KeyboardInterrupt):
                    ship.integrate(landing)
                published, local = ship.tag_objects()
                self.assertIn(local, ("", published))  # a fetch brings a published tag along
                if (command, after) in (("mktag", True), ("push", False)):
                    self.assertEqual(published, "")
                    self.refuses(ship.integrate, "closed without merging")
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

    def test_a_part_that_landed_early_and_was_taken_out_is_missing(self) -> None:
        for syncs in (1, 2):
            with self.subTest("adopted", syncs=syncs):
                ship = self.shipment(syncs=syncs)
                ship.run(ship.other, "merge", "-q", "--squash", f"origin/{BOUND}")
                ship.run(ship.other, "commit", "-qm", "the rest of the milestone")
                squash = ship.push()
                ship.run(ship.other, "rm", "-q", "src/added.py")
                ship.run(ship.other, "commit", "-qm", "take the file out")
                gone = ship.push()
                self.refuses(lambda: ship.integrate(gone), f"Not in the landing {gone}: src/added.py. ")
                self.refuses(lambda: ship.integrate(squash), "Changed later: src/added.py. ")
                self.assertEqual(ship.tag_objects(), ("", ""))
                self.refuses(lambda: ship.bind(gone))
                self.assertEqual(ship.integrate(gone, ["src/added.py"])["landing"], gone)
                self.assertEqual(ship.bind(gone)["status"], "bound")
            with self.subTest("updated pull request", syncs=syncs):
                ship = self.shipment(syncs=syncs)
                ship.run(ship.other, "rm", "-q", "src/added.py")
                ship.run(ship.other, "commit", "-qm", "take the file out")
                ship.push()
                landing = ship.merge(ship.update_branch())
                self.refuses(ship.integrate, f"Not in the landing {landing}: src/added.py. ")
                self.assertEqual(ship.tag_objects(), ("", ""))
                self.refuses(lambda: ship.bind(landing))
                self.assertEqual(ship.integrate(accept=["src/added.py"])["landing"], landing)
                self.assertEqual(ship.bind(landing)["status"], "bound")

    def test_work_that_main_moved_away_is_not_landed(self) -> None:
        for label, gone, new, content, named in (
            ("into a folder of the same name", "src/edited.py", "src/edited.py/main", text(),
             ["src/edited.py", "src/edited.py/main"]),
            ("a deleted file is back as another one", None, "src/legacy.py", "old\n", ["src/legacy.py"]),
        ):
            for updated in (False, True):
                with self.subTest(label, updated=updated):
                    ship = self.shipment()
                    ship.run(ship.other, "merge", "-q", "--no-ff", "-m", "product part", f"{ship.ship}~1")
                    if gone:
                        ship.run(ship.other, "rm", "-q", gone)
                    (ship.other / new).parent.mkdir(exist_ok=True)
                    landing = ship.write(new, content)
                    if updated:
                        landing, adopt = ship.merge(ship.update_branch()), None
                    else:
                        landing = adopt = ship.land(".project")
                    self.refuses(lambda: ship.integrate(adopt), f"Not in the landing {landing}: {', '.join(named)}. ")
                    self.assertEqual(ship.tag_objects(), ("", ""))
                    self.refuses(lambda: ship.bind(landing))
                    self.assertEqual(ship.integrate(adopt, named)["landing"], landing)

    def test_only_the_tag_that_was_looked_at_is_replaced(self) -> None:
        ship = self.shipment()
        landing = ship.land(*PRODUCT, ".project")
        ship.integrate(landing)
        ship.write("src/edited.py", text(l3="rewritten\n", l12=SHIPPED["l12"]))
        before = ship.tag_objects()
        self.assertEqual(before[0], before[1])
        accept = lambda: ship.integrate(accept=["src/edited.py"])

        def hook(repository: Path, name: str) -> Path:
            path = repository / "hooks" / name
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(b"#!/bin/sh\ncat | grep -q refs/tags/ && { echo tags are protected >&2; exit 1; }\nexit 0\n")
            path.chmod(0o755)
            return path

        for repository, name in ((ship.remote, "pre-receive"), (ship.repo / ".git", "pre-push")):
            with self.subTest(name):
                refusing = hook(repository, name)
                try:
                    self.refuses(accept, "no local tag changed", "tags are protected")
                finally:
                    refusing.unlink()
                self.assertEqual(ship.tag_objects(), before)

        # A colleague moves the tag after the fetch and the proof.
        ship.run(ship.other, "tag", "--no-sign", "-f", "-a", "-m", "a colleague's", f"milestone/{ship.archive}")
        ship.run(ship.other, "push", "-q", "origin", "HEAD:refs/heads/kept")
        theirs = ship.run(ship.other, "rev-parse", f"refs/tags/milestone/{ship.archive}")
        real = integration.publish_landing_tag

        def publish(*arguments, **options):
            ship.run(ship.other, "push", "-qf", "origin", f"refs/tags/milestone/{ship.archive}")
            return real(*arguments, **options)

        with mock.patch.object(integration, "publish_landing_tag", side_effect=publish):
            self.refuses(accept, "no local tag changed")
        self.assertEqual(ship.tag_objects(), (theirs, before[1]))
        ship.run(ship.remote, "update-ref", f"refs/tags/milestone/{ship.archive}", before[0])
        self.assertEqual(accept()["landing"], landing)
        after = ship.tag_objects()
        self.assertEqual(after[0], after[1])
        self.assertNotEqual(after, before)
        # The same decision again changes nothing.
        self.assertEqual(accept()["landing"], landing)
        self.assertEqual(ship.tag_objects(), after)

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
