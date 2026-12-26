"""Run one shard of the Python suite, several test processes at a time.

    python -m tests.ci_shard INDEX TOTAL [--node]

The suite waits on child processes (git and the helpers), so one test at a time
leaves most of a CI machine idle. Each module runs in its own process with its
own temporary directory; a module slower than SPLIT_SECONDS runs one process
per test class. A class is never divided: its tests share fixtures and order.

`unittest discover -s tests` decides which tests exist. The plan must hold
exactly its test IDs, each process must load exactly its planned IDs, and each
process writes down every ID it finished and that its run passed. Anything
missing fails the shard, whatever the exit code says.

Slowest work goes first, each to the lightest shard. The time of each module is
printed so tests/windows_ci_seconds.json can be updated when shards drift.
`--node` also runs the Node tests, in the shard that has room for them.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from collections import Counter, namedtuple
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

TESTS = Path(__file__).resolve().parent
# Windows Python 3.12 timings, one test at a time, from CI run 51811316185 (2026-12-25).
# ponytail: one measured run; refresh from shard output when workloads drift.
SECONDS = json.loads((TESTS / "windows_ci_seconds.json").read_text(encoding="utf-8"))
DEFAULT = 5
SPLIT_SECONDS = 60
UNIT_TIMEOUT = 3000  # a hung test must fail with its output, not hold the job for hours
NODE = "npm test"
PASSED = "the whole run passed"
ENVIRONMENT = dict(os.environ)  # as it was before discovery imported any test module

# The tests of one process: a module, or one class of it. NODE has no IDs.
Unit = namedtuple("Unit", "seconds module case ids")


def label(unit):
    return " ".join(filter(None, (unit.module, unit.case)))


def discover(directory, pattern="test*.py"):
    """The (module file, class, suite) of every test class, as `unittest discover` loads them."""
    loader = unittest.TestLoader()
    found = loader.discover(str(directory), pattern=pattern)
    if loader.errors:
        raise SystemExit("discovery failed, no test ran\n" + "\n".join(loader.errors))
    files = {path.stem for path in Path(directory).glob("test*.py")}
    for name, module in list(sys.modules.items()):
        # Discovery also asks every package below the directory for load_tests.
        origin = getattr(module, "__file__", None)
        if origin and hasattr(module, "load_tests") and Path(directory).resolve() in Path(origin).resolve().parents:
            raise SystemExit(f"{name} has load_tests, which tests.ci_shard does not support")
    classes = []
    for suite in plain(found):
        for case in plain(suite):
            if isinstance(case, unittest.TestCase):  # a module that raised SkipTest
                module, name, cases = case._testMethodName, type(case).__name__, [case]
            else:
                cases = plain(case)
                if not cases:
                    continue
                module, name = type(cases[0]).__module__, type(cases[0]).__qualname__
            for test in cases:
                if not isinstance(test, unittest.TestCase):
                    raise SystemExit(f"{test} is an own suite, which tests.ci_shard does not support")
            if module not in files:
                raise SystemExit(f"{cases[0].id()} is not in a test*.py directly in {directory}, "
                                 "which tests.ci_shard does not support")
            classes.append((f"{module}.py", name, case))
    return classes


def plain(suite):
    if type(suite) is not unittest.TestSuite:
        raise SystemExit(f"{suite} is an own suite, which tests.ci_shard does not support")
    return list(suite)
DEFAULT = 5
PART_SECONDS = 60
UNIT_TIMEOUT = 1200  # a hung test must fail with its output, not hold the job for hours
NODE = "npm test"
PASSED = "the whole run passed"


def plan(directory):
    """Every unit of the suite: together they hold exactly the discovered IDs."""
    classes = discover(directory)
    modules = {}
    for module, case, suite in classes:
        modules.setdefault(module, {}).setdefault(case, []).extend(test.id() for test in tests_in(suite))
    work = []
    for module, cases in modules.items():
        seconds, count = SECONDS.get(module, DEFAULT), sum(map(len, cases.values()))
        loaded = sys.modules.get(module[:-len(".py")])
        shared = hasattr(loaded, "setUpModule") or hasattr(loaded, "tearDownModule")
        if seconds > SPLIT_SECONDS and len(cases) > 1 and not shared:
            work += [Unit(seconds * len(ids) / count, module, case, tuple(ids)) for case, ids in cases.items()]
        else:
            work.append(Unit(seconds, module, None, tuple(test for ids in cases.values() for test in ids)))
    difference("discovery", [test.id() for _, _, suite in classes for test in tests_in(suite)],
               "the plan", [test for unit in work for test in unit.ids])
    empty = {path.name for path in Path(directory).glob("test*.py")} - set(modules)
    if empty:
        raise SystemExit("no test ran: these files hold no tests: " + ", ".join(sorted(empty)))
    return work


def tests_in(suite):
    return [suite] if isinstance(suite, unittest.TestCase) else list(suite)


def difference(expected_name, expected, actual_name, actual):
    expected, actual = Counter(expected), Counter(actual)
    if expected != actual:
        raise SystemExit("\n".join(
            [f"{actual_name} differs from {expected_name}"] +
            [f"  missing: {test}" for test in sorted((expected - actual).elements())] +
            [f"  extra: {test}" for test in sorted((actual - expected).elements())]))


def units(index=0, total=1, node=False):
    """The units of one shard, slowest first."""
    if not 0 <= index < total:
        raise SystemExit("usage: python -m tests.ci_shard INDEX TOTAL [--node] (0 <= INDEX < TOTAL)")
    work = plan(TESTS) + [Unit(SECONDS.get(NODE, DEFAULT), NODE, None, ())] * node
    shards, loads = [[] for _ in range(total)], [0] * total
    for unit in sorted(work, key=lambda unit: (-unit.seconds, label(unit))):
        lightest = loads.index(min(loads))
        shards[lightest].append(unit)
        loads[lightest] += unit.seconds
    return shards[index]


class RecordingResult(unittest.TextTestResult):
    record = None

    def stopTest(self, test):
        super().stopTest(test)
        write(self.record, test.id())


def write(record, line):
    with open(record, "a", encoding="utf-8") as output:
        output.write(json.dumps(line) + "\n")


def work_on(unit, directory, record):
    """Run one unit in this process and record each finished test, then the end."""
    suites = [suite for _, case, suite in discover(directory, unit.module) if unit.case in (None, case)]
    difference("the plan", unit.ids, "this process", [test.id() for suite in suites for test in tests_in(suite)])
    result = unittest.TextTestRunner(
        resultclass=type("Result", (RecordingResult,), {"record": record})).run(unittest.TestSuite(suites))
    if result.wasSuccessful():
        write(record, PASSED)
    return 0 if result.wasSuccessful() else 1


def run_unit(unit, directory):
    """The problem of one unit (None when it passed), its seconds and its output."""
    temporary = tempfile.mkdtemp(prefix="u")
    records = tempfile.mkdtemp(prefix="r")  # not in the directory that the tests may clean
    planned, record = Path(records, "unit.json"), Path(records, "record")
    planned.write_text(json.dumps(unit), encoding="utf-8")
    record.touch()
    command = [sys.executable, "-m", "tests.ci_shard", "--unit", str(planned), str(directory), str(record)]
    if unit.module == NODE:
        command = ["node", str(TESTS / "run-node-tests.mjs")]
    env = dict(ENVIRONMENT, TMPDIR=temporary, TEMP=temporary, TMP=temporary)
    start = time.monotonic()
    # A file, not a pipe: a grandchild that outlives its test must not hold us.
    with tempfile.TemporaryFile() as output:
        try:
            code = subprocess.run(command, cwd=TESTS.parent, env=env, stdout=output,
                                  stderr=subprocess.STDOUT, timeout=UNIT_TIMEOUT).returncode
            problem = f"exit code {code}" if code else None
        except subprocess.TimeoutExpired:
            problem = f"no result after {UNIT_TIMEOUT} seconds"
        output.seek(0)
        text = output.read().decode("utf-8", "replace")
    if unit.module != NODE:
        lines = [json.loads(line) for line in record.read_text(encoding="utf-8").splitlines()]
        missing = Counter([*unit.ids, PASSED]) - Counter(lines)
        text += "".join(f"not finished: {test}\n" for test in sorted(missing.elements()) if test != PASSED)
        if missing and not problem:
            problem = f"exit code 0 without a complete record, {len(missing)} missing"
    shutil.rmtree(temporary, ignore_errors=True)
    shutil.rmtree(records, ignore_errors=True)
    return problem, time.monotonic() - start, text


def run(work, directory=TESTS, jobs=None):
    failed, timings = [], Counter()
    with ThreadPoolExecutor(jobs or os.cpu_count()) as pool:
        started = {pool.submit(run_unit, unit, directory): unit for unit in work}
        for future in as_completed(started):
            unit = started[future]
            problem, seconds, text = future.result()
            print(f"===== {label(unit)}: {f'FAILED ({problem})' if problem else 'ok'}, {seconds:.1f}s\n{text}", flush=True)
            timings[unit.module] += seconds
            if problem:
                failed.append(label(unit))
    for name, seconds in timings.most_common():
        print(f"{seconds:8.1f}s  {name}")
    for name in sorted(failed):
        print(f"FAILED  {name}")
    return 1 if failed else 0


def main(argv=None):
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments[:1] == ["--unit"]:
        planned, directory, record = arguments[1:]
        return work_on(Unit(*json.loads(Path(planned).read_text(encoding="utf-8"))), directory, record)
    node = "--node" in arguments
    index, total = (int(value) for value in arguments if value != "--node")
    sys.stdout.reconfigure(errors="backslashreplace")
    return run(units(index, total, node))


if __name__ == "__main__":
    raise SystemExit(main())
