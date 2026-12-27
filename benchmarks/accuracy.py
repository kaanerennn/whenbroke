"""How often does whenbroke name the right commit and the right line?

    python benchmarks/accuracy.py [--out FILE] [--timed N] [CASE ...]

Answers are computed in parallel. Times come from separate runs, one at a time,
for the first N answerable cases only.
"""

from __future__ import annotations

import argparse
import os
import platform
import statistics
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))

from corpus import CASES, build  # noqa: E402
from corpus.check import grade, run_whenbroke  # noqa: E402

MARK = {True: "yes", False: "**no**", None: "-"}


def cell(text: str) -> str:
    return " ".join(text.split()).replace("|", "\\|")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("cases", nargs="*", metavar="CASE")
    parser.add_argument("--out", metavar="FILE", help="also write the table to FILE")
    parser.add_argument("--timed", type=int, default=3, metavar="N")
    args = parser.parse_args()
    if unknown := set(args.cases) - {c.name for c in CASES}:
        parser.error(f"unknown case: {', '.join(sorted(unknown))}")
    cases = [c for c in CASES if not args.cases or c.name in args.cases]

    with tempfile.TemporaryDirectory(prefix="corpus-", ignore_cleanup_errors=True) as tmp:
        with ThreadPoolExecutor(os.cpu_count()) as pool:
            built = list(pool.map(lambda c: build(c, Path(tmp)), cases))
            results = list(pool.map(lambda b: run_whenbroke(b.path, b.case.test), built))
        timed = [b for b in built if b.case.status == "found"][: args.timed]
        seconds = {b.case.name: run_whenbroke(b.path, b.case.test).seconds for b in timed}

    grades = [grade(b, r) for b, r in zip(built, results)]
    lines = ["| Case | Status | Culprit | Exact line | Line or first visible effect | Commits | Time |",
             "|---|---|---|---|---|---|---|"]
    for b, g in zip(built, grades):
        time = f"{seconds[b.case.name]:.1f} s" if b.case.name in seconds else "-"
        lines.append(f"| {b.case.name} | {MARK[g.status]} | {MARK[g.culprit]} | {MARK[g.line]} "
                     f"| {MARK[g.line_or_observed]} | {len(b.shas)} | {time} |")

    def score(values) -> str:
        values = [v for v in values if v is not None]
        return f"{sum(values)}/{len(values)}"

    lines += [
        "",
        f"- Status: {score(g.status for g in grades)}",
        f"- Culprit commit: {score(g.culprit for g in grades)}",
        f"- Exact line of the bug: {score(g.line for g in grades)}",
        f"- Exact line, or the first line showing its effect: {score(g.line_or_observed for g in grades)}",
    ]
    if seconds:
        lines.append(f"- Median time: {statistics.median(seconds.values()):.1f} s "
                     f"({len(seconds)} cases, one at a time)")
    lines.append(f"- Python {platform.python_version()}, {platform.system()}")
    misses = [(b, g) for b, g in zip(built, grades) if g.problems]
    lines += ["", "Every answer that is not the exact line:" if misses else "No misses."]
    lines += [f"- {b.case.name}: {cell('; '.join(g.problems))}" for b, g in misses]

    text = "\n".join(lines) + "\n"
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    print(text, end="")
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
