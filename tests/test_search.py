"""Search behaviour that needs a special repository or environment."""

from __future__ import annotations

import html
import json
import subprocess
import sys
import time
from dataclasses import asdict
from pathlib import Path

import pytest

from whenbroke import isolation
from whenbroke.cli import main
from whenbroke.search import investigate


def git(repo, *args):
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


def history(repo: Path, *commits: dict[str, str]) -> Path:
    repo.mkdir()
    git(repo, "init", "-q")
    for key, value in (("user.name", "Test"), ("user.email", "test@example.invalid"),
                       ("commit.gpgsign", "false"), ("core.autocrlf", "false")):
        git(repo, "config", key, value)
    for number, files in enumerate(commits):
        for name, text in files.items():
            (repo / name).parent.mkdir(parents=True, exist_ok=True)
            (repo / name).write_text(text, encoding="utf-8")
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", f"commit {number}")
    return repo


def test_setup_failure_is_not_confused_with_a_broken_import(tmp_path):
    repo = history(
        tmp_path / "repo",
        {"app.py": "def load():\n    return 1\n",
         "tests/test_app.py": "import pytest\nfrom app import load\n\n@pytest.fixture\ndef value():\n"
                              "    return load()\n\ndef test_app(value):\n    assert value == 1\n"},
        {"app.py": "def load(:\n"},
        {"app.py": "def load():\n    raise RuntimeError('no')\n"},
        {"note.txt": "x"},
    )
    report = investigate("tests/test_app.py::test_app", path=repo)
    assert report.status == "found", report.notes
    assert report.bad.subject == "commit 2"
    assert report.skipped == 1
    assert any("could not be tested" in note for note in report.notes)


def test_editable_monorepo_package(tmp_path, monkeypatch):
    repo = history(
        tmp_path / "repo",
        {"packages/foo/src/foo.py": "RATE = 1\ndef rate():\n    return RATE\n",
         "packages/foo/tests/test_foo.py": "import foo\n\ndef test_foo():\n    assert foo.rate() == 1\n"},
        {"packages/foo/src/foo.py": "RATE = 2\ndef rate():\n    return RATE\n"},
        {"note.txt": "x"},
    )
    # Same effect as the .pth file of an editable install.
    site = tmp_path / "site"
    site.mkdir()
    (site / "sitecustomize.py").write_text(
        f"import sys\nsys.path.append({str(repo / 'packages/foo/src')!r})\n", encoding="utf-8")
    monkeypatch.setenv("PYTHONPATH", str(site))
    report = investigate("packages/foo/tests/test_foo.py::test_foo", path=repo)
    assert report.status == "found", report.notes
    assert report.bad.subject == "commit 1"


def test_refuses_when_the_checkout_is_imported_anyway(tmp_path):
    test = ("import importlib.util\n\ndef test_app():\n"
            "    spec = importlib.util.spec_from_file_location('app', {!r})\n"
            "    import sys\n    app = sys.modules['app'] = importlib.util.module_from_spec(spec)\n"
            "    spec.loader.exec_module(app)\n    assert app.X == 1\n")
    path = tmp_path / "repo"
    repo = history(path, {"app.py": "X = 1\n", "test_app.py": test.format(str(path / "app.py"))},
                   {"app.py": "X = 2\n"})
    report = investigate("test_app.py::test_app", path=repo)
    assert report.status == "incomplete"
    assert report.bad is None
    assert "checkout" in report.notes[0]


@pytest.mark.parametrize("path, moved", [
    ("repo/src", True), ("repo", True), ("repository/src", False),
    ("repo/.venv/Lib/site-packages", False), ("repo/tmp/tree/src", False),
])
def test_redirect(tmp_path, path, moved):
    old, new = tmp_path.resolve() / "repo", tmp_path.resolve() / "repo/tmp/tree"
    result = isolation.redirect(str(tmp_path / path), str(old), str(new))
    assert (result != str(tmp_path / path)) == moved
    if moved:
        assert Path(result).is_relative_to(new)


def test_environment_inside_the_checkout_is_not_redirected(tmp_path, monkeypatch):
    old = tmp_path.resolve() / "repo"
    monkeypatch.setattr(sys, "prefix", str(old / "env"))
    lib = str(old / "env" / "lib")
    assert isolation.redirect(lib, str(old), str(tmp_path / "tree")) == lib


TEST = "from app import f\n\ndef test_f():\n    assert f(2) == 4\n"
GOOD, BUG = "def f(x):\n    return x * 2\n", "def f(x):\n    return x * 3\n"
NOTE = [{f"note{i}.txt": "x"} for i in range(9)]


def run(repo, nodeid="test_app.py::test_f", **options):
    return investigate(nodeid, path=options.pop("path", repo), **options)


def test_an_older_different_failure_is_not_the_culprit(tmp_path):
    repo = history(tmp_path / "repo", {"app.py": GOOD, "test_app.py": TEST},
                   {"app.py": "def f(x, y):\n    return x * y\n"}, NOTE[0], NOTE[1],
                   {"app.py": GOOD}, {"app.py": BUG}, NOTE[2])
    report = run(repo)
    assert (report.status, report.bad.subject) == ("found", "commit 5")


def test_passing_period_long_before_the_steps(tmp_path):
    """Only commits 5 to 9 of 60 pass; before them the function does not exist."""
    start = [{"other.py": "", "test_app.py": TEST}] + [{"app.py": f"# {i}\n"} for i in range(4)]
    good = [{"app.py": GOOD + f"# {i}\n"} for i in range(5)]
    late = [{"app.py": BUG + f"# {i}\n"} for i in range(50)]
    report = run(history(tmp_path / "repo", *start, *good, *late))
    assert (report.status, report.bad.subject) == ("found", "commit 10")


def test_says_when_the_code_never_worked(tmp_path):
    repo = history(tmp_path / "repo", {"other.py": "", "test_app.py": TEST}, NOTE[0], NOTE[1],
                   {"app.py": BUG}, NOTE[2], NOTE[3])
    report = run(repo)
    assert report.status == "no_good_commit"
    assert any("(commit 3)" in note and "may never have passed" in note for note in report.notes)


@pytest.mark.parametrize("nodeid, test", [
    ("test_app.py::T::test_f", "import unittest\nfrom app import f\n\nclass T(unittest.TestCase):\n"
     "    def test_f(self):\n        for x in (0, 2, 0):\n            with self.subTest(x=x):\n"
     "                self.assertEqual(f(x), 2 * x)\n"),
    ("test_app.py::test_f", "from app import f\n\ndef test_f(subtests):\n    for x in (0, 2, 0):\n"
     "        with subtests.test(x=x):\n            assert f(x) == 2 * x\n"),
])
def test_failed_subtest_is_a_failure(tmp_path, nodeid, test):
    if "subtests" in test and pytest.version_tuple < (9, 0):
        pytest.skip("the subtests fixture came with pytest 9")
    repo = history(tmp_path / "repo", {"app.py": GOOD, "test_app.py": test}, {"app.py": BUG}, NOTE[0])
    report = run(repo, nodeid)
    assert (report.status, report.bad.subject) == ("found", "commit 1")
    assert report.bad_trace.failure.type == "AssertionError"


def test_the_same_assertion_broken_twice(tmp_path):
    repo = history(tmp_path / "repo", {"app.py": GOOD, "test_app.py": TEST},
                   {"app.py": GOOD.replace("2", "5")}, NOTE[0], NOTE[1],
                   {"app.py": GOOD}, {"app.py": BUG}, NOTE[2])
    report = run(repo)
    assert (report.status, report.bad.subject) == ("found", "commit 5")


def test_moved_module_is_the_same_import_error(tmp_path):
    repo = history(tmp_path / "repo", {"app.py": GOOD, "test_app.py": TEST},
                   {"app.py": GOOD.replace("f(", "g(")}, NOTE[0])
    (repo / "app.py").unlink()
    (repo / "app").mkdir()
    (repo / "app/__init__.py").write_text(GOOD.replace("f(", "g("), encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "make it a package")
    report = run(repo)
    assert report.bad.subject == "commit 1"


def test_change_in_an_unrecorded_file_lowers_confidence(tmp_path):
    repo = history(tmp_path / "repo", {"app.py": "from settings import N\n\n" + GOOD, "settings.py": "N = 1\n",
                                       "test_app.py": TEST},
                   {"app.py": "from settings import N\n\n" + BUG, "settings.py": "N = 2\n", "README.md": "x"})
    report = run(repo)
    assert report.comparison.confidence == "medium"
    reason = next(r for r in report.comparison.reasons if "not recorded" in r)
    assert "settings.py" in reason and "README" not in reason


def test_bug_in_a_masked_value(tmp_path):
    test = "from app import check\n\ndef test_f():\n    assert check('Ann')\n"
    app = ("def check(user):\n    token = user{} + '-sig'\n    ok = token.startswith('Ann')\n"
           "    return ok\n")
    repo = history(tmp_path / "repo", {"app.py": app.format(""), "test_app.py": test},
                   {"app.py": app.format(".lower()")})
    report = run(repo)
    first = report.comparison.first
    assert (first.name, first.bad_line) == ("token", 2)
    assert "different masked value" in first.bad_value
    assert "<masked#" not in json.dumps(asdict(report))


def test_different_collection_errors_are_told_apart(tmp_path):
    repo = history(tmp_path / "repo", {"app.py": GOOD, "test_app.py": TEST},
                   {"app.py": "def f(:\n"}, NOTE[0], NOTE[1],
                   {"app.py": GOOD}, {"app.py": GOOD.replace("f(", "g(")}, NOTE[2])
    report = run(repo)
    # Imports are not recorded, so there is a culprit but no value to show.
    assert (report.status, report.bad.subject) == ("no_divergence", "commit 5")
    assert any("before it starts" in note for note in report.notes)


def test_doubt_is_stated_when_the_neighbours_failed_differently(tmp_path):
    repo = history(tmp_path / "repo", {"app.py": GOOD, "test_app.py": TEST},
                   {"app.py": "def f(x, y):\n    return x * y\n"}, {"app.py": BUG})
    report = run(repo)
    assert report.bad.subject == "commit 2"
    assert report.comparison.confidence != "high"
    assert any("different way" in note for note in report.notes)


def test_runs_in_the_directory_the_user_is_in(tmp_path):
    test = "from app import f\n\ndef test_f():\n    assert f(int(open('data/x.txt').read())) == 4\n"
    repo = history(tmp_path / "repo", NOTE[0],
                   {"backend/pyproject.toml": "[tool.pytest.ini_options]\npythonpath = ['.']\n",
                    "backend/app.py": GOOD, "backend/data/x.txt": "2", "backend/tests/test_app.py": test},
                   {"backend/app.py": BUG})
    report = run(repo, "tests/test_app.py::test_f", path=repo / "backend")
    assert (report.status, report.bad.subject) == ("found", "commit 2")


def test_src_package_does_not_shadow_the_standard_library(tmp_path):
    repo = history(tmp_path / "repo",
                   {"src/__init__.py": "", "src/types.py": "X = 1\n", "src/app.py": GOOD,
                    "test_app.py": TEST.replace("from app", "from src.app")}, {"src/app.py": BUG})
    assert run(repo).status == "found"


def test_failed_first_option_in_the_project_config(tmp_path):
    repo = history(tmp_path / "repo", {"pytest.ini": "[pytest]\naddopts = --ff\n", "app.py": GOOD,
                                       "test_app.py": TEST}, {"app.py": BUG})
    assert run(repo).status == "found"


def test_changed_expectation_is_mentioned(tmp_path):
    repo = history(tmp_path / "repo", {"app.py": GOOD, "test_app.py": TEST}, NOTE[0],
                   {"test_app.py": TEST.replace("== 4", "== 5")})
    report = run(repo)
    assert report.status == "no_good_commit"
    assert report.bad_trace.failure.type == "AssertionError"
    assert any("test file was changed" in note for note in report.notes)


def test_good_commit_on_a_merged_branch(tmp_path):
    repo = history(tmp_path / "repo", {"app.py": GOOD, "test_app.py": TEST})
    git(repo, "checkout", "-qb", "topic")
    for files in (NOTE[0], {"app.py": BUG}):
        for name, text in files.items():
            (repo / name).write_text(text, encoding="utf-8")
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "on topic")
    git(repo, "checkout", "-q", "-")
    git(repo, "commit", "-q", "--allow-empty", "-m", "main")
    git(repo, "merge", "-q", "--no-ff", "-m", "Merge topic", "topic")
    report = run(repo, good="topic~1")
    assert (report.status, report.bad.subject) == ("found", "on topic")
    assert report.bad_trace.sources["app.py"] == BUG
    assert any("(Merge topic)" in note for note in report.notes)


def test_ambiguous_parameters_are_explained(tmp_path):
    repo = history(tmp_path / "repo", {"test_app.py": "import pytest\n\n@pytest.mark.parametrize('x', [1, 2])\n"
                                                      "def test_f(x):\n    assert not x\n"})
    report = run(repo)
    assert report.status == "incomplete"
    assert any("test_f[1]" in note for note in report.notes)


def test_unplaceable_test_file_is_skipped(tmp_path):
    repo = history(tmp_path / "repo", {"app.py": GOOD, "tests": "a file"})
    (repo / "tests").unlink()
    for files in ({"tests/test_app.py": TEST}, {"app.py": BUG}):
        for name, text in files.items():
            (repo / name).parent.mkdir(exist_ok=True)
            (repo / name).write_text(text, encoding="utf-8")
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "later")
    report = run(repo, "tests/test_app.py::test_f", good="HEAD~2")
    assert report.status == "no_good_commit"


def test_timeout_ends_child_processes(tmp_path):
    beat = tmp_path / "beat"
    child = f"import time\nwhile True:\n    open({str(beat)!r}, 'a').write('x'); time.sleep(.1)"
    repo = history(tmp_path / "repo", {"test_app.py": "import subprocess, sys, time\n\ndef test_f():\n"
                                       f"    subprocess.Popen([sys.executable, '-c', {child!r}])\n    time.sleep(60)\n"})
    report = run(repo, timeout=6)
    assert report.status == "incomplete" and "timed out" in " ".join(report.notes)
    size = beat.stat().st_size
    time.sleep(1)
    assert size and beat.stat().st_size == size


def test_output_directory_is_created_and_secrets_in_output_are_masked(tmp_path, monkeypatch, capsys):
    secret = "Zx9" + "-plmokn-" + "7731"
    monkeypatch.setenv("DB_PASSWORD", secret)
    repo = history(tmp_path / "repo", {"conftest.py": "import os\n\ndef pytest_report_header():\n"
                                       "    return 'using ' + os.environ['DB_PASSWORD']\n"
                                       "def pytest_terminal_summary(terminalreporter):\n"
                                       "    terminalreporter.write_line('using ' + os.environ['DB_PASSWORD'])\n",
                                       "test_app.py": "def test_other():\n    pass\n"})
    monkeypatch.chdir(repo)
    out = tmp_path / "new" / "dir"
    code = main(["test_app.py::test_f", "--html", str(out / "r.html"), "--md", str(out / "r.md"),
                 "--json", str(out / "r.json")])
    assert code == 1
    texts = [p.read_text(encoding="utf-8") for p in out.iterdir()] + [capsys.readouterr().out]
    assert len(texts) == 4
    assert all("using" in text for text in texts)
    assert not any(secret in html.unescape(text) for text in texts)


def test_unknown_revision_is_named(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(history(tmp_path / "repo", {"app.py": GOOD, "test_app.py": TEST}))
    assert main(["test_app.py::test_f", "--good", "nope"]) == 2
    assert "'nope'" in capsys.readouterr().err
