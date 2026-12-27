"""Runs the real command on every corpus case and on a dirty checkout."""

from __future__ import annotations

import hashlib
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from corpus import CASES, build  # noqa: E402
from corpus.build import git  # noqa: E402
from corpus.check import grade, run_whenbroke  # noqa: E402


def snapshot(repo: Path) -> dict[str, object]:
    """Everything a user would be upset to see changed."""
    files = {
        str(p.relative_to(repo)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in repo.rglob("*") if p.is_file() and ".git" not in p.relative_to(repo).parts
    }
    return {
        "files": files,
        "HEAD": (repo / ".git" / "HEAD").read_text(encoding="utf-8"),
        "config": (repo / ".git" / "config").read_text(encoding="utf-8"),
        "refs": git(repo, "for-each-ref"),  # branches and the newest stash entry
        "stash": git(repo, "stash", "list"),
        "index": git(repo, "ls-files", "--stage"),
        "status": git(repo, "status", "--porcelain=v2", "--branch"),
        "worktrees": git(repo, "worktree", "list", "--porcelain"),
    }


def investigate(case, root):
    built = build(case, root)
    before = snapshot(built.path)
    result = run_whenbroke(built.path, case.test)
    return built, result, before, snapshot(built.path)


@pytest.fixture(scope="session")
def runs(request, tmp_path_factory):
    """Case name -> result. All selected cases run in parallel."""
    names = {i.callspec.params["case"].name for i in request.session.items
             if i.path == Path(__file__) and "case" in getattr(getattr(i, "callspec", None), "params", {})}
    root = tmp_path_factory.mktemp("e2e")
    with ThreadPoolExecutor(os.cpu_count()) as pool:
        jobs = {c.name: pool.submit(investigate, c, root) for c in CASES if c.name in names}
        return {name: job.result() for name, job in jobs.items()}


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.name)
def test_answer(case, runs):
    built, result, _, _ = runs[case.name]
    answer = grade(built, result)
    # Only accepts a line other than the cause where the case says why.
    correct = answer.status and answer.culprit in (True, None) and answer.line_or_observed in (True, None)
    assert correct, "; ".join(answer.problems) + "\n" + result.output
    assert result.exit_code == (0 if case.status == "found" else 1)
    if case.status == "found":
        assert result.report["good"]["sha"] == built.shas[built.good]
        if case.name == "broken_import_before_bug":
            assert result.report["skipped"] >= 1
            assert result.report["notes"], "the skipped commit must be mentioned"
    else:
        assert result.report["bad"] is None


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.name)
def test_repository_is_untouched(case, runs):
    _, result, before, after = runs[case.name]
    assert after == before
    assert result.leftovers == []


def test_dirty_checkout(tmp_path):
    case = next(c for c in CASES if c.name == "off_by_one")
    built = build(case, tmp_path)
    repo = built.path
    git(repo, "checkout", "-q", "-b", "feature/work")
    readme = repo / "README.md"
    readme.write_text("stashed\n", encoding="utf-8")
    git(repo, "stash", "push", "-q")
    readme.write_text("staged\n", encoding="utf-8")
    git(repo, "add", "README.md")
    readme.write_text("staged, then edited\n", encoding="utf-8")
    (repo / "docs" / "add-changelog.md").unlink()
    (repo / "untracked çalışma.txt").write_text("mine\n", encoding="utf-8")
    # The working copy no longer has the bug. The committed code still has.
    paging = repo / "paging.py"
    paging.write_text(paging.read_text(encoding="utf-8").replace("size - 1", "size"), encoding="utf-8")

    before = snapshot(repo)
    result = run_whenbroke(repo, case.test)
    assert snapshot(repo) == before
    assert result.leftovers == []
    answer = grade(built, result)
    assert answer.culprit and answer.line, answer.problems
    assert any("ncommitted" in note for note in result.report["notes"])
