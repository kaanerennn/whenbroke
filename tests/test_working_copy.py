"""Uncommitted changes, and running without naming a test."""

from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import asdict

import pytest
from test_e2e import snapshot
from test_search import BUG, GOOD, NOTE, TEST, git, history, run

from whenbroke import gitops, report_html
from whenbroke.cli import main
from whenbroke.model import UNCOMMITTED


def objects(repo):
    return sorted(p.name for p in (repo / ".git/objects").rglob("*") if p.is_file())


def test_uncommitted_change_is_the_culprit(tmp_path):
    repo = history(tmp_path / "repo ü", {"app.py": GOOD, "test_app.py": TEST}, NOTE[0])
    (repo / "app.py").write_text(BUG, encoding="utf-8")
    (repo / "secret.txt").write_text("do not show", encoding="utf-8")
    before = snapshot(repo), objects(repo)
    report = run(repo)
    assert (snapshot(repo), objects(repo)) == before
    assert (report.status, report.bad.sha, report.good.subject) == ("found", UNCOMMITTED, "commit 1")
    assert (report.comparison.first.bad_file, report.comparison.first.bad_line) == ("app.py", 2)
    assert "+    return x * 3" in report.diff
    assert "do not show" not in json.dumps(asdict(report))
    assert "With your uncommitted changes" in report_html.render(report)


def test_new_test_for_an_old_bug(tmp_path):
    """The test was only just written and is not even added to git."""
    repo = history(tmp_path / "repo", {"app.py": GOOD}, NOTE[0], {"app.py": BUG}, NOTE[1], NOTE[2])
    (repo / "test_app.py").write_text(TEST, encoding="utf-8")
    report = run(repo)
    assert (report.status, report.bad.subject) == ("found", "commit 2")


def test_staged_new_and_deleted_files(tmp_path):
    repo = history(tmp_path / "repo", {"app.py": GOOD, "test_app.py": TEST})
    (repo / "app.py").unlink()
    (repo / "app").mkdir()
    (repo / "app/__init__.py").write_text("from .core import f\n", encoding="utf-8")
    (repo / "app/core.py").write_text(BUG, encoding="utf-8")
    git(repo, "add", "app/core.py")
    report = run(repo)
    assert (report.status, report.bad.sha) == ("found", UNCOMMITTED)
    assert "app/core.py" in report.bad_trace.sources


def test_fixed_but_not_committed(tmp_path):
    repo = history(tmp_path / "repo", {"app.py": GOOD, "test_app.py": TEST}, {"app.py": BUG}, NOTE[0])
    (repo / "app.py").write_text(GOOD, encoding="utf-8")
    report = run(repo)
    assert (report.status, report.bad.subject) == ("found", "commit 1")
    assert any("passes with your uncommitted changes" in note for note in report.notes)


def test_naming_a_commit_leaves_the_working_copy_out(tmp_path):
    repo = history(tmp_path / "repo", {"app.py": GOOD, "test_app.py": TEST})
    (repo / "app.py").write_text(BUG, encoding="utf-8")
    assert run(repo, bad="HEAD").status == "not_failing"
    assert run(repo, good="HEAD").bad.sha == UNCOMMITTED


def test_large_untracked_files_and_own_reports_are_left_out(tmp_path, monkeypatch):
    monkeypatch.setattr(gitops, "MAX_UNTRACKED_BYTES", 1000)
    repo = history(tmp_path / "repo", {"app.py": GOOD, "test_app.py": TEST})
    (repo / "app.py").write_text(BUG, encoding="utf-8")
    (repo / "big.bin").write_bytes(b"x" * 2000)
    (repo / "report.html").write_text("old", encoding="utf-8")
    report = run(repo, ignore=[(repo / "report.html").resolve()])
    assert report.status == "found"
    assert any("big.bin" in note for note in report.notes)
    assert not any("report.html" in note for note in report.notes)


def test_test_that_runs_git(tmp_path):
    test = TEST + ("\ndef test_git():\n    import subprocess\n"
                   "    subprocess.run(['git', 'show', '-s', 'HEAD'], check=True)\n    assert f(2) == 4\n")
    repo = history(tmp_path / "repo", {"app.py": GOOD, "test_app.py": test})
    (repo / "app.py").write_text(BUG, encoding="utf-8")
    report = run(repo, "test_app.py::test_git")
    assert report.bad.sha == UNCOMMITTED
    assert report.bad_trace.failure.type == "AssertionError"


@pytest.mark.parametrize("folder", [".", "tests"])
def test_last_failed_test_is_used(tmp_path, monkeypatch, capsys, folder):
    test = TEST + "\ndef test_ok():\n    pass\n\ndef test_z():\n    assert 0\n"
    repo = history(tmp_path / "repo", {"pytest.ini": "[pytest]\npythonpath = .\n", ".gitignore": ".pytest_cache\n__pycache__\n",
                                       "app.py": GOOD, "tests/test_app.py": test}, {"app.py": BUG})
    subprocess.run([sys.executable, "-m", "pytest", "-q"], cwd=repo, capture_output=True)
    monkeypatch.chdir(repo / folder)
    assert main([]) == 0
    out, err = capsys.readouterr()
    assert "test_f" in err and "1 more failed" in err
    assert "f returns 6 instead of 4" in out


def test_no_last_failure(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(history(tmp_path / "repo", {"app.py": GOOD, "test_app.py": TEST}))
    assert main([]) == 2
    assert "Run pytest first" in capsys.readouterr().err


def test_edited_line_is_shown_when_the_difference_is_elsewhere(tmp_path, monkeypatch, capsys):
    """The value differs inside an unchanged helper, because its caller changed."""
    app = ("def last(items):\n    return list(items)[-1]\n\n"
           "def f(n):\n    return last(iter(range(n{})))\n")
    test = "from app import f\n\ndef test_f():\n    assert f(2) == 2\n"
    repo = history(tmp_path / "repo", {"app.py": app.format(" + 1"), "test_app.py": test},
                   {"app.py": app.format("")})
    monkeypatch.chdir(repo)
    out = tmp_path / "out"
    assert main(["test_app.py::test_f", f"--html={out / 'r.html'}", f"--md={out / 'r.md'}"]) == 0
    text = capsys.readouterr().out
    assert "at app.py:2" in text
    assert "This edited line ran or was used:\n  app.py:5  return last(iter(range(n)))" in text
    assert "app.py:5" in (out / "r.md").read_text(encoding="utf-8").split("<details>")[0]
    assert "<dt>Edited lines</dt>" in (out / "r.html").read_text(encoding="utf-8")
