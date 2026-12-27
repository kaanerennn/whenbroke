"""How much slower is a test while whenbroke records it?

    python benchmarks/overhead.py [--repeat N]

Runs everything one at a time and alternates between plain and recorded runs,
so that a slow moment of the machine affects both.
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

# The test times its own work, which leaves out starting pytest.
TEMPLATE = '''\
import os
import time
from pathlib import Path

{code}

def test_work():
    begin = time.perf_counter()
    work()
    Path(os.environ["ELAPSED"]).write_text(str(time.perf_counter() - begin))
'''

WORKLOADS = {
    "loop: 20,000 steps in one function": '''\
def work():
    total = 0
    for number in range(20_000):
        if number % 3:
            total += number
    return total
''',
    "calls: recursive fibonacci(18)": '''\
def fib(n):
    return n if n < 2 else fib(n - 1) + fib(n - 2)


def work():
    return fib(18)
''',
    "library: JSON and sorting, little own code": '''\
import json
from operator import itemgetter


def work():
    rows = [{"id": n, "name": str(n * 7919 % 1000)} for n in range(2000)]
    for _ in range(20):
        rows = json.loads(json.dumps(rows))
        rows.sort(key=itemgetter("name"))
    return rows
''',
}


def run(folder: Path, record: bool) -> tuple[float, float, dict | None]:
    """Return (test seconds, process seconds, trace)."""
    nodeid, trace, elapsed = "test_work.py::test_work", folder / "trace.json", folder / "elapsed"
    command = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"]
    if record:
        command += ["-p", "whenbroke.plugin", "--whenbroke-record", nodeid,
                    "--whenbroke-out", str(trace), "--whenbroke-root", str(folder)]
    begin = time.perf_counter()
    proc = subprocess.run([*command, nodeid], cwd=folder, env=os.environ | {"ELAPSED": str(elapsed)},
                          stdin=subprocess.DEVNULL, capture_output=True)
    total = time.perf_counter() - begin
    if proc.returncode:
        sys.exit(proc.stdout.decode("utf-8", "replace") + proc.stderr.decode("utf-8", "replace"))
    data = json.loads(trace.read_text(encoding="utf-8")) if record else None
    return float(elapsed.read_text()), total, data


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repeat", type=int, default=5)
    args = parser.parse_args()
    print("| Workload | Test: plain | recorded | slowdown | Whole process: plain | recorded | Events |")
    print("|---|---|---|---|---|---|---|")
    for name, code in WORKLOADS.items():
        with tempfile.TemporaryDirectory(prefix="overhead-") as tmp:
            folder = Path(tmp).resolve()
            (folder / "test_work.py").write_text(TEMPLATE.format(code=code), encoding="utf-8")
            run(folder, False)  # warm up the file cache
            plain, recorded = [], []
            for _ in range(args.repeat):
                plain.append(run(folder, False))
                recorded.append(run(folder, True))
        (test_a, all_a), (test_b, all_b) = (
            [statistics.median(r[i] for r in runs) for i in (0, 1)] for runs in (plain, recorded))
        trace = recorded[-1][2]
        events = f"{len(trace['events']):,}" + (" (limit reached)" if trace["truncated"] else "")
        print(f"| {name} | {test_a * 1000:.1f} ms | {test_b * 1000:.1f} ms | {test_b / test_a:.1f}x "
              f"| {all_a:.2f} s | {all_b:.2f} s | {events} |", flush=True)
    print(f"\nMedians of {args.repeat} runs, Python {sys.version.split()[0]}, {sys.platform}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
