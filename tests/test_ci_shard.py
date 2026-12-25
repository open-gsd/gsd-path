import io
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from tests import ci_shard


def load(unit):
    name, _, parts = unit
    return ci_shard.SECONDS.get(name, ci_shard.DEFAULT) / parts


class CiShardTests(unittest.TestCase):
    def test_shards_run_every_module_and_part_once(self):
        modules = {path.name for path in Path(__file__).parent.glob("test*.py")}
        for total in (1, 4, 7):
            shards = [ci_shard.units(index, total, node=True) for index in range(total)]
            work = [unit for shard in shards for unit in shard]
            self.assertEqual(len(work), len(set(work)))
            self.assertEqual({name for name, _, _ in work}, modules | {ci_shard.NODE})
            for name in modules:
                parts = {part: count for module, part, count in work if module == name}
                self.assertEqual(parts, dict.fromkeys(range(len(parts)), len(parts)), name)
        self.assertNotIn(ci_shard.NODE, {name for name, _, _ in ci_shard.units()})

    def test_measured_timings_balance_the_seven_windows_shards(self):
        loads = [sum(map(load, ci_shard.units(index, 7, node=True))) for index in range(7)]
        # The slowest shard sets CI wall time; keep it near the average load.
        self.assertLessEqual(max(loads), 1.1 * sum(loads) / len(loads))

    def test_parts_of_a_module_deal_out_each_test_once(self):
        whole = [test.id() for test in ci_shard.tests_of("test_ci_shard.py")]
        self.assertIn(self._testMethodName, {name.rpartition(".")[2] for name in whole})
        dealt = [test.id() for part in range(3) for test in ci_shard.tests_of("test_ci_shard.py", part, 3)]
        self.assertEqual(sorted(dealt), sorted(whole))

    def test_run_fails_when_any_unit_fails_and_reports_each_duration(self):
        with tempfile.TemporaryDirectory() as first:
            directory = Path(first)
            for name, body in (("ok", "pass"), ("bad", "self.fail('x')")):
                (directory / f"test_shard_probe_{name}.py").write_text(
                    f"import unittest\nclass T(unittest.TestCase):\n    def test_it(self): {body}\n", encoding="utf-8")
            (directory / "test_shard_probe_none.py").write_text("", encoding="utf-8")
            (directory / "test_shard_probe_dies.py").write_text("import os\nos._exit(3)\n", encoding="utf-8")
            with redirect_stdout(io.StringIO()):
                self.assertEqual(ci_shard.run([("test_shard_probe_ok.py", 1, 2)], directory), 0, "one test, two parts")
            for name, code in (("ok", 0), ("bad", 1), ("none", 1), ("dies", 1)):
                output = io.StringIO()
                with self.subTest(name), redirect_stdout(output):
                    work = [("test_shard_probe_ok.py", 0, 1), (f"test_shard_probe_{name}.py", 0, 1)]
                    self.assertEqual(ci_shard.run(work, directory, jobs=2), code)
                self.assertRegex(output.getvalue(), rf"\d+\.\ds  test_shard_probe_{name}\.py")
                self.assertEqual(f"FAILED  test_shard_probe_{name}.py 1/1" in output.getvalue(), code != 0)

    def test_rejects_an_index_outside_the_shard_count(self):
        for index, total in ((4, 4), (-1, 4)):
            with self.subTest(index=index), self.assertRaises(SystemExit):
                ci_shard.units(index, total)


if __name__ == "__main__":
    unittest.main()
