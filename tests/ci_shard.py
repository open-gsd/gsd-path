"""Run one shard of the test suite, several test files at a time.

    python -m tests.ci_shard INDEX TOTAL [--node]

The tests wait on child processes (git and the helpers), so one file at a time
leaves most of a CI machine idle. Each test file runs whole, in its own process
with its own temporary directory, as `unittest discover -s tests` would run it.

The plan comes from the file names and tests/windows_ci_seconds.json only. It
imports no test, so every machine makes the same plan and no test can change it.
Slowest file first, each to the lightest shard. The time of each file is printed
so the timings can be updated when shards drift. `--node` adds the Node tests as
one more unit.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

TESTS = Path(__file__).resolve().parent
# Windows Python 3.12 timings, one test at a time, from CI run 51811316185 (2026-12-25).
# ponytail: one measured run; refresh from shard output when workloads drift.
SECONDS = json.loads((TESTS / "windows_ci_seconds.json").read_text(encoding="utf-8"))
DEFAULT = 5
TIMEOUT = 1800  # a hung test must fail with its output, not hold the job for hours
NODE = "npm test"
# The last lines of unittest. A process that leaves early can exit with 0, but does not print them.
PASSED = re.compile(r"^Ran [1-9]\d* tests? in \S+\s+OK( \(.*\))?\s*\Z", re.MULTILINE)


def units(index=0, total=1, node=False):
    if not 0 <= index < total:
        raise SystemExit("usage: python -m tests.ci_shard INDEX TOTAL [--node] (0 <= INDEX < TOTAL)")
    names = [path.name for path in TESTS.glob("test*.py")] + [NODE] * node
    shards, loads = [[] for _ in range(total)], [0] * total
    for name in sorted(names, key=lambda item: (-SECONDS.get(item, DEFAULT), item)):
        lightest = loads.index(min(loads))
        shards[lightest].append(name)
        loads[lightest] += SECONDS.get(name, DEFAULT)
    return shards[index]


def run_unit(name, directory):
    """The problem of one unit (None when it passed), its seconds and its output."""
    command = [sys.executable, "-u", "-m", "unittest", "discover", "-s", str(directory), "-p", name]
    if name == NODE:
        command = ["node", str(TESTS / "run-node-tests.mjs")]
    temporary = tempfile.mkdtemp(prefix="u")
    env = dict(os.environ, TMPDIR=temporary, TEMP=temporary, TMP=temporary)
    start = time.monotonic()
    # A file, not a pipe: a grandchild that outlives its test must not hold us.
    with tempfile.TemporaryFile() as output:
        try:
            code = subprocess.run(command, cwd=TESTS.parent, env=env, stdout=output,
                                  stderr=subprocess.STDOUT, timeout=TIMEOUT).returncode
            problem = f"exit code {code}" if code else None
        except subprocess.TimeoutExpired:
            problem = f"no result after {TIMEOUT} seconds"
        output.seek(0)
        text = output.read().decode("utf-8", "replace")
    shutil.rmtree(temporary, ignore_errors=True)
    if not problem and name != NODE and not PASSED.search(text):
        problem = "exit code 0, but unittest did not end with tests that passed"
    return problem, time.monotonic() - start, text


def run(names, directory=TESTS):
    failed, timings = [], []
    with ThreadPoolExecutor(os.cpu_count()) as pool:
        started = {pool.submit(run_unit, name, directory): name for name in names}
        for future in as_completed(started):
            name, (problem, seconds, text) = started[future], future.result()
            print(f"===== {name}: {f'FAILED ({problem})' if problem else 'ok'}\n{text}", flush=True)
            timings.append((seconds, name))
            failed += [name] if problem else []
    for seconds, name in sorted(timings, reverse=True):
        print(f"{seconds:8.1f}s  {name}")
    for name in sorted(failed):
        print(f"FAILED  {name}")
    return 1 if failed else 0


def main():
    arguments = sys.argv[1:]
    node = "--node" in arguments
    index, total = (int(value) for value in arguments if value != "--node")
    sys.stdout.reconfigure(errors="backslashreplace")
    return run(units(index, total, node))


if __name__ == "__main__":
    raise SystemExit(main())
