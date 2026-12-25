"""Run one shard of the Python suite, several test processes at a time.

    python -m tests.ci_shard INDEX TOTAL [--node]

Every test runs in exactly one shard. The suite waits on child processes (git
and the helpers), so one test at a time leaves most of a CI machine idle. Each
module runs in its own process with its own temporary directory; a module
slower than PART_SECONDS is dealt out, test by test, over several processes.
Slowest work goes first, each to the lightest shard. A module is discovered as
`unittest discover -s tests` would, and its time is printed so
tests/windows_ci_seconds.json can be updated when shards drift. `--node` also
runs `npm test`, in the shard that has room for it.
"""
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

TESTS = Path(__file__).resolve().parent
# Windows Python 3.12 timings, one test at a time, from CI run 51811316185 (2026-12-25).
# ponytail: one measured run; refresh from shard output when workloads drift.
SECONDS = json.loads((TESTS / "windows_ci_seconds.json").read_text(encoding="utf-8"))
DEFAULT = 5
PART_SECONDS = 60
UNIT_TIMEOUT = 1200  # a hung test must fail with its output, not hold the job for hours
NODE = "npm test"


def units(index=0, total=1, node=False):
    """The (module, part, parts) of one shard, slowest first."""
    if not 0 <= index < total:
        raise SystemExit("usage: python -m tests.ci_shard INDEX TOTAL [--node] (0 <= INDEX < TOTAL)")
    work = []
    for name in sorted(path.name for path in TESTS.glob("test*.py")) + [NODE] * node:
        seconds = SECONDS.get(name, DEFAULT)
        parts = 1 if name == NODE else max(1, math.ceil(seconds / PART_SECONDS))
        work += [(seconds / parts, (name, part, parts)) for part in range(parts)]
    shards, loads = [[] for _ in range(total)], [0] * total
    for seconds, unit in sorted(work, key=lambda item: (-item[0], item[1])):
        lightest = loads.index(min(loads))
        shards[lightest].append(unit)
        loads[lightest] += seconds
    return shards[index]


def tests_of(name, part=0, parts=1, directory=TESTS):
    """Every parts-th test of a module, starting at part."""
    def flat(suite):
        for item in suite:
            yield from flat(item) if isinstance(item, unittest.TestSuite) else (item,)
    found = unittest.TestLoader().discover(str(directory), pattern=name)
    return list(flat(found))[part::parts]


def run_unit(unit, directory):
    name, part, parts = unit
    command = [sys.executable, "-m", "tests.ci_shard", "--unit", name, str(part), str(parts), str(directory)]
    if name == NODE:
        command = ["node", str(TESTS / "run-node-tests.mjs")]
    temporary = tempfile.mkdtemp(prefix="u")
    env = dict(os.environ, TMPDIR=temporary, TEMP=temporary, TMP=temporary)
    start = time.monotonic()
    # A file, not a pipe: a grandchild that outlives its test must not hold us.
    with tempfile.TemporaryFile() as output:
        try:
            code = subprocess.run(command, cwd=TESTS.parent, env=env, stdout=output,
                                  stderr=subprocess.STDOUT, timeout=UNIT_TIMEOUT).returncode
        except subprocess.TimeoutExpired:
            code = f"no result after {UNIT_TIMEOUT} seconds"
        output.seek(0)
        text = output.read().decode("utf-8", "replace")
    shutil.rmtree(temporary, ignore_errors=True)
    return code, time.monotonic() - start, text


def run(work, directory=TESTS, jobs=None):
    failed, timings = [], Counter()
    with ThreadPoolExecutor(jobs or os.cpu_count()) as pool:
        started = {pool.submit(run_unit, unit, directory): unit for unit in work}
        for future in as_completed(started):
            name, part, parts = started[future]
            code, seconds, text = future.result()
            label = f"{name} {part + 1}/{parts}"
            print(f"===== {label}: {'ok' if code == 0 else f'FAILED ({code})'}, {seconds:.1f}s\n{text}", flush=True)
            timings[name] += seconds
            if code != 0:
                failed.append(label)
    for name, seconds in timings.most_common():
        print(f"{seconds:8.1f}s  {name}")
    for label in sorted(failed):
        print(f"FAILED  {label}")
    return 1 if failed else 0


def main(argv=None):
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments[:1] == ["--unit"]:
        name, part, parts, directory = arguments[1:]
        tests = tests_of(name, int(part), int(parts), directory)
        # Part 0 holds the first test, so only a module that lost its tests fails;
        # a later part is empty when the module has fewer tests than parts.
        if not tests and part == "0":
            raise SystemExit(f"{name} has no tests")
        return 0 if unittest.TextTestRunner().run(unittest.TestSuite(tests)).wasSuccessful() else 1
    node = "--node" in arguments
    index, total = (int(value) for value in arguments if value != "--node")
    sys.stdout.reconfigure(errors="backslashreplace")
    return run(units(index, total, node))


if __name__ == "__main__":
    raise SystemExit(main())
