"""Run whenbroke on a built case and grade the report."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

from .build import Built


def corpus_env(state: Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("GIT_", "PYTEST_", "COV_"))}
    env.pop("PYTHONPATH", None)
    env["CORPUS_STATE"] = str(state)  # used by the flaky cases
    return env


@dataclass
class Result:
    exit_code: int
    output: str
    seconds: float
    report: dict | None  # dataclasses.asdict(Report)
    leftovers: list[str]  # files it left in the temp directory


def run_whenbroke(repo: Path, nodeid: str, *options: str) -> Result:
    with tempfile.TemporaryDirectory(prefix="corpus-") as tmp:
        out = Path(tmp) / "report.json"
        scratch = Path(tmp) / "temp"
        scratch.mkdir()
        env = corpus_env(Path(tmp) / "state")
        env |= dict.fromkeys(("TMPDIR", "TEMP", "TMP"), str(scratch))
        begin = time.perf_counter()
        proc = subprocess.run(
            [sys.executable, "-m", "whenbroke.cli", nodeid, "--json", str(out), *options],
            cwd=repo, env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=300,
        )
        seconds = time.perf_counter() - begin
        report = json.loads(out.read_text(encoding="utf-8")) if out.exists() else None
        leftovers = sorted(p.name for p in scratch.iterdir())
    return Result(proc.returncode, proc.stdout.decode("utf-8", "replace"), seconds, report, leftovers)


@dataclass
class Grade:
    """None means the question does not apply to the case."""

    status: bool
    culprit: bool | None = None
    line: bool | None = None  # names the changed line itself
    line_or_observed: bool | None = None  # ... or the first line showing its effect
    problems: list[str] = field(default_factory=list)


def grade(built: Built, result: Result) -> Grade:
    case, report = built.case, result.report
    if report is None:
        return Grade(False, *([False] * 3 if case.status == "found" else [None] * 3),
                     [f"no report, exit code {result.exit_code}: {result.output[-600:]}"])
    problems = []
    if report["status"] != case.status:
        problems.append(f"status {report['status']}, expected {case.status}")
    status = not problems
    if case.status != "found":
        if report["bad"]:
            problems.append(f"blames {report['bad']['subject']!r}, but no commit is at fault")
        return Grade(status, problems=problems)

    want = built.shas[built.culprit]
    got = report["bad"] or {}
    culprit = got.get("sha") == want
    if not culprit:
        problems.append(f"culprit {got.get('subject')!r}, "
                        f"expected {case.commits[built.culprit].subject!r}")

    first = (report["comparison"] or {}).get("first") or {}
    actual = {side: (first.get(f"{side}_file"), first.get(f"{side}_line")) for side in ("good", "bad")}
    if case.removed:
        side, tree, target = "good", built.trees[built.good], case.removed
    else:
        side, tree, target = "bad", built.trees[built.culprit], case.cause
    line = culprit and actual[side] == (target.file, target.number(tree))
    observed = line
    if case.observed and not line:
        place = (case.observed.file, case.observed.number(built.trees[built.culprit]))
        observed = culprit and actual["bad"] == place
    if not line:
        file, number = actual[side]
        text = ""
        if file in tree and number:
            text = f" `{tree[file].splitlines()[number - 1].strip()}`"
        problems.append(f"{side} line {file}:{number}{text}, "
                        f"expected {target.file}:{target.number(tree)} `{target.text}`"
                        + (" (first visible effect: accepted)" if observed else ""))
    return Grade(status, culprit, line, observed, problems)
