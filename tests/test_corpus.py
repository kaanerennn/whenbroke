"""Checks the corpus itself. Does not use whenbroke.

Set CORPUS_FULL=1 to run the test at every commit of the main history.
"""

from __future__ import annotations

import io
import os
import subprocess
import sys
import tarfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from corpus import CASES, build  # noqa: E402
from corpus.build import git  # noqa: E402
from corpus.check import corpus_env  # noqa: E402

FULL = os.environ.get("CORPUS_FULL") == "1"
PASS, FAIL, NOT_IMPORTABLE = "passes", "fails", "does not import"


def expected(built) -> dict[int, list[str]]:
    """Commit index -> results of consecutive runs."""
    case = built.case
    main = built.first_parents()  # newest first
    if case.status == "flaky":
        pattern = [PASS, FAIL] if case.name == "flaky_alternating" else [FAIL, FAIL, PASS, PASS]
        return {main[0]: pattern}
    if case.status == "not_failing":
        return {main[0]: [PASS]}
    if case.status == "no_good_commit":
        return {i: [FAIL] for i in (main if FULL else (main[0], main[-1]))}

    want = {}
    # The culprit can be on a merged branch, off the main history.
    for index in dict.fromkeys([*main, built.culprit, built.good]):
        commit = case.commits[index]
        if commit.broken:
            code = NOT_IMPORTABLE
        elif built.has_bug(index) or commit.before_feature:
            code = FAIL
        else:
            code = PASS
        needed = index in (built.culprit, built.good)
        if FULL or needed or commit.broken:
            want[index] = [code]
    if case.name == "merge_of_two_good_branches":
        want[built.parents[built.culprit][1]] = [PASS]
    return want


def run_at(built, index: int, times: int, folder: Path) -> list[str]:
    with tarfile.open(fileobj=io.BytesIO(git(built.path, "archive", built.shas[index]))) as tar:
        tar.extractall(folder, filter="data")
    test = folder / built.case.test_file
    test.parent.mkdir(parents=True, exist_ok=True)
    test.write_text(built.trees[-1][built.case.test_file], encoding="utf-8", newline="\n")
    env = corpus_env(folder.with_suffix(".state")) | {"PYTHONDONTWRITEBYTECODE": "1"}
    results = []
    for _ in range(times):
        proc = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", built.case.test],
            cwd=folder, env=env, capture_output=True, stdin=subprocess.DEVNULL, timeout=120)
        if proc.returncode in (0, 1):
            results.append((PASS, FAIL)[proc.returncode])
        elif b"ImportError" in proc.stdout:
            results.append(NOT_IMPORTABLE)
        else:
            results.append(proc.stdout.decode("utf-8", "replace"))
    return results


@pytest.fixture(scope="session")
def outcomes(request, tmp_path_factory):
    """Case name -> (built, {commit: (expected, actual)}), computed in parallel."""
    names = {i.callspec.params["case"].name for i in request.session.items
             if i.path == Path(__file__) and "case" in getattr(getattr(i, "callspec", None), "params", {})}
    root = tmp_path_factory.mktemp("corpus")
    with ThreadPoolExecutor(os.cpu_count()) as pool:
        repos = list(pool.map(lambda c: build(c, root), [c for c in CASES if c.name in names]))
        jobs = {
            b.case.name: (b, {i: (codes, pool.submit(run_at, b, i, len(codes), root / f"{b.case.name}-{i}"))
                              for i, codes in expected(b).items()})
            for b in repos
        }
        return {name: (b, {i: (codes, job.result()) for i, (codes, job) in runs.items()})
                for name, (b, runs) in jobs.items()}


def test_names_are_unique():
    assert len({c.name for c in CASES}) == len(CASES)


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.name)
def test_case(case, outcomes):
    built, runs = outcomes[case.name]
    assert 5 <= len(case.commits) <= 20
    assert not git(built.path, "status", "--porcelain")
    for index, (want, got) in runs.items():
        assert got == want, f"at commit {index} ({case.commits[index].subject})"

    if case.status != "found":
        assert not any(c.bug for c in case.commits)
        assert case.cause is case.removed is case.observed is None
        return
    assert sum(c.bug for c in case.commits) == 1
    assert (case.cause is None) != (case.removed is None)
    before = built.trees[built.parents[built.culprit][0]]
    after = built.trees[built.culprit]
    # The named line really was added (or removed) by the culprit.
    line, there, elsewhere = (
        (case.cause, after, before) if case.cause else (case.removed, before, after))
    text = there[line.file].splitlines()[line.number(there) - 1]
    assert text not in elsewhere[line.file].splitlines()
    if case.observed:
        case.observed.number(after)
