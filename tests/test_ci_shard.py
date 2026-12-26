import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from collections import Counter
from pathlib import Path

from tests import ci_shard

ROOT = Path(__file__).resolve().parents[1]
# Plan the shard for another tests directory with these timings, then run it.
HARNESS = """
import json, sys
from pathlib import Path
from tests import ci_shard
root, directory = ci_shard.TESTS, Path(sys.argv[1])
ci_shard.SECONDS, ci_shard.TESTS = json.loads(sys.argv[2]), directory
work = ci_shard.units()
ci_shard.TESTS = root
raise SystemExit(ci_shard.run(work, directory, jobs=1))
"""
ONE_TEST = """
import unittest
class T(unittest.TestCase):
    def test_a(self): {}
"""


class CiShardPlanTests(unittest.TestCase):
    def test_shards_run_every_discovered_test_once_and_no_class_is_divided(self):
        found = [test.id() for _, _, suite in ci_shard.discover(ci_shard.TESTS) for test in ci_shard.tests_in(suite)]
        shards = [ci_shard.units(index, 7, node=True) for index in range(7)]
        work = [unit for shard in shards for unit in shard]
        self.assertEqual(Counter(test for unit in work for test in unit.ids), Counter(found))
        self.assertEqual([unit.module for unit in work if not unit.ids], [ci_shard.NODE])
        owners = {}
        for unit in work:
            for test in unit.ids:
                owners.setdefault(test.rpartition(".")[0], set()).add(ci_shard.label(unit))
        self.assertEqual({len(units) for case, units in owners.items() if not case.startswith("unittest.")}, {1})
        # The slowest shard sets CI wall time. A class that is too slow for one shard must be cut in the test file.
        loads = [sum(unit.seconds for unit in shard) for shard in shards]
        self.assertLessEqual(max(loads), 1.1 * sum(loads) / 7, ci_shard.label(max(work, key=lambda unit: unit.seconds)))

    def test_a_plan_that_differs_from_discovery_names_the_tests(self):
        with self.assertRaises(SystemExit) as caught:
            ci_shard.difference("discovery", ["a", "b"], "the plan", ["b", "b"])
        self.assertEqual(str(caught.exception), "the plan differs from discovery\n  missing: a\n  extra: b")

    def test_rejects_an_index_outside_the_shard_count(self):
        for index, total in ((4, 4), (-1, 4)):
            with self.subTest(index=index), self.assertRaises(SystemExit):
                ci_shard.units(index, total)


class CiShardRunTests(unittest.TestCase):
    """Whole runs over small test directories, as CI starts them."""

    def suite(self, files, seconds=None):
        with tempfile.TemporaryDirectory() as directory:
            for name, text in files.items():
                path = Path(directory, name)
                path.parent.mkdir(exist_ok=True)
                path.write_text(textwrap.dedent(text), encoding="utf-8")
            result = subprocess.run(
                [sys.executable, "-B", "-c", HARNESS, directory, json.dumps(seconds or {})], cwd=ROOT,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8", errors="replace",
                env=dict(os.environ, PROBE=str(Path(directory, "probe"))))
        return result.returncode, result.stdout

    def assert_red(self, text, files, seconds=None):
        code, output = self.suite(files, seconds)
        self.assertEqual(code, 1, output)
        self.assertIn(text, output)
        return output

    def test_a_passing_suite_is_green_and_reports_each_duration(self):
        code, output = self.suite({"test_ok.py": ONE_TEST.format("pass"), "test_skip.py": """
            import unittest
            raise unittest.SkipTest("not here")
            """})
        self.assertEqual(code, 0, output)
        self.assertRegex(output, r"\d+\.\ds  test_ok\.py")
        self.assertRegex(output, r"\d+\.\ds  test_skip\.py")

    def test_a_failing_test_is_red(self):
        output = self.assert_red("FAILED  test_bad.py", {
            "test_ok.py": ONE_TEST.format("pass"), "test_bad.py": ONE_TEST.format("self.fail('x')")})
        self.assertNotIn("FAILED  test_ok.py", output)

    def test_a_failing_test_in_a_nested_package_is_red(self):
        self.assert_red("pkg.test_bad.T.test_a", {
            "test_ok.py": ONE_TEST.format("pass"), "pkg/__init__.py": "",
            "pkg/test_bad.py": ONE_TEST.format("self.fail('x')")})

    def test_load_tests_is_refused(self):
        hook = "\ndef load_tests(loader, tests, pattern):\n    return tests if pattern == 'test*.py' else type(tests)()\n"
        self.assert_red("load_tests", {"test_hook.py": ONE_TEST.format("self.fail('x')") + hook})
        self.assert_red("load_tests", {
            "test_ok.py": ONE_TEST.format("pass"),
            "pkg/__init__.py": ONE_TEST.format("self.fail('x')") +
            "\ndef load_tests(loader, tests, pattern):\n    return loader.loadTestsFromTestCase(T)\n"})

    def test_an_own_suite_is_refused(self):
        self.assert_red("own suite", {"test_own.py": """
            import unittest
            class T(unittest.TestCase):
                def test_a(self): pass
            class Suite(unittest.TestSuite):
                def run(self, result, debug=False):
                    raise SystemExit("the suite failed")
            unittest.TestLoader.loadTestsFromTestCase = lambda loader, case: Suite([case("test_a")])
            """})

    def test_an_import_error_stops_before_any_test_runs(self):
        output = self.assert_red("ImportError", {
            "test_bad.py": "raise ImportError('broken')\n",
            "test_ok.py": ONE_TEST.format("print('a test ran')")})
        self.assertNotIn("a test ran", output)

    def test_an_import_error_only_in_the_second_part_is_red(self):
        self.assert_red("FAILED  test_flaky.py B", {"test_flaky.py": """
            import os, unittest
            # Loaded by the plan, then by the process of A, then by the process of B.
            with open(os.environ["PROBE"], "a+") as probe:
                probe.write("x")
                probe.seek(0)
                if len(probe.read()) == 3:
                    raise ImportError("broken in the second part")
            class A(unittest.TestCase):
                def test_a(self): pass
            class B(unittest.TestCase):
                def test_b(self): pass
            """}, {"test_flaky.py": 100})

    def test_a_process_that_leaves_early_with_code_0_is_red(self):
        output = self.assert_red("FAILED  test_leaves.py", {"test_leaves.py": """
            import os, unittest
            class T(unittest.TestCase):
                def test_a(self): pass
                def test_b(self): os._exit(0)
                def test_c(self): self.fail("never reached")
            """})
        for name in ("test_b", "test_c"):
            self.assertIn(f"not finished: test_leaves.T.{name}", output)
        self.assertNotIn("not finished: test_leaves.T.test_a", output)

    def test_a_process_that_leaves_after_its_last_test_is_red(self):
        self.assert_red("FAILED  test_late.py", {"test_late.py": """
            import os, unittest
            class T(unittest.TestCase):
                @classmethod
                def tearDownClass(cls): os._exit(0)
                def test_a(self): self.fail("hidden by the exit code")
            """})

    def test_a_shared_fixture_fails_with_every_timing(self):
        shared = {"test_shared.py": """
            import unittest
            class T(unittest.TestCase):
                @classmethod
                def setUpClass(cls): cls.seen = []
                def test_a(self): self.seen.append(1)
                def test_b(self): self.assertEqual(self.seen, [])
            """}
        for seconds in (5, 61):
            with self.subTest(seconds=seconds):
                self.assert_red("FAILED  test_shared.py", shared, {"test_shared.py": seconds})

    def test_a_module_with_module_fixtures_stays_whole(self):
        code, output = self.suite({"test_module.py": """
            import unittest
            seen = []
            def setUpModule(): seen.append(1)
            class A(unittest.TestCase):
                def test_a(self): seen.append(2)
            class B(unittest.TestCase):
                def test_b(self): self.assertEqual(seen, [1, 2])
            """}, {"test_module.py": 61})
        self.assertEqual(code, 0, output)
