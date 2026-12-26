import io
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from tests import ci_shard

ONE_TEST = "import os, time, unittest\nclass T(unittest.TestCase):\n    def test_a(self): {}\n"


class CiShardTests(unittest.TestCase):
    def run_files(self, **files):
        with tempfile.TemporaryDirectory() as directory, redirect_stdout(io.StringIO()) as output:
            for name, text in files.items():
                Path(directory, f"{name}.py").write_text(text, encoding="utf-8")
            code = ci_shard.run([f"{name}.py" for name in files], Path(directory))
        return code, output.getvalue()

    def assert_red(self, text, reason):
        """The bad file fails the run, next to a good one, and its output is shown."""
        code, output = self.run_files(test_good=ONE_TEST.format("print('good')"), test_bad="print('bad')\n" + text)
        self.assertEqual(code, 1, output)
        self.assertIn(f"test_bad.py: FAILED ({reason}", output)
        self.assertIn("test_good.py: ok", output)
        self.assertIn("\nbad", output)

    def test_every_test_file_lands_in_exactly_one_shard(self):
        # Nested files count too: no shard would run a file below another directory.
        files = sorted(path.name for path in ci_shard.TESTS.rglob("test*.py"))
        self.assertIn("test_ci_shard.py", files)
        shards = [ci_shard.units(index, 7, node=True) for index in range(7)]
        self.assertEqual(sorted(name for shard in shards for name in shard), sorted([ci_shard.NODE, *files]))
        self.assertEqual(sorted(ci_shard.units()), files)
        # Balanced: without its last unit, no shard is slower than the fastest one.
        loads = [[ci_shard.SECONDS.get(name, ci_shard.DEFAULT) for name in shard] for shard in shards]
        self.assertLessEqual(max(sum(load[:-1]) for load in loads), min(map(sum, loads)) + 0.001)
        for index, total in ((7, 7), (-1, 7)):
            with self.assertRaises(SystemExit):
                ci_shard.units(index, total)

    def test_passing_and_skipped_files_are_green(self):
        code, output = self.run_files(
            test_good=ONE_TEST.format("print('good')"), test_skip="import unittest\nraise unittest.SkipTest('no')\n")
        self.assertEqual(code, 0, output)

    def test_a_silent_early_exit_is_red(self):
        reason = "exit code 0, but"
        self.assert_red("import os\nos._exit(0)\n", reason)
        self.assert_red(ONE_TEST.format("os._exit(0)"), reason)

    def test_a_file_without_tests_is_red(self):
        self.assert_red("", "")

    def test_a_failing_file_is_red(self):
        self.assert_red(ONE_TEST.format("self.fail('x')"), "exit code 1")

    def test_a_timeout_is_red(self):
        with mock.patch.object(ci_shard, "TIMEOUT", 1):
            code, output = self.run_files(test_slow=ONE_TEST.format("time.sleep(60)"))
        self.assertEqual(code, 1, output)
        self.assertIn("test_slow.py: FAILED (no result after 1 seconds)", output)


if __name__ == "__main__":
    unittest.main()
