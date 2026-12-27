"""Tests for the comment command and the action, against a local fake server."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import textwrap
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from whenbroke import comment
from whenbroke.model import Report
from whenbroke.report_md import marker, render

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "test-token"
BOT = "github-actions[bot]"


class FakeGitHub:
    def __init__(self):
        self.comments: list[dict] = []
        self.calls: list[tuple[str, str]] = []
        self.user: str | None = None  # None: an installation token
        self.fail: dict[str, tuple[int, bytes, dict]] = {}
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def reply(self, status, body, headers=None):
                raw = body if isinstance(body, bytes) else json.dumps(body).encode()
                self.send_response(status)
                for name, value in (headers or {}).items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def handle_any(self):
                size = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(size)) if size else None
                url = urlsplit(self.path)
                fake.calls.append((self.command, url.path))
                if self.headers["Authorization"] != f"Bearer {TOKEN}":
                    return self.reply(401, {"message": "Bad credentials"})
                if self.command in fake.fail:
                    return self.reply(*fake.fail[self.command])
                if url.path == "/user":
                    if fake.user is None:
                        return self.reply(403, {"message": "Resource not accessible by integration"})
                    return self.reply(200, {"login": fake.user})
                if self.command == "GET" and url.path == "/repos/o/r/issues/7/comments":
                    query = parse_qs(url.query)
                    size, page = int(query["per_page"][0]), int(query["page"][0])
                    return self.reply(200, fake.comments[(page - 1) * size: page * size])
                if self.command == "POST" and url.path == "/repos/o/r/issues/7/comments":
                    fake.add(fake.user or BOT, body["body"])
                    return self.reply(201, {"html_url": "http://example.invalid/new"})
                match = re.fullmatch(r"/repos/o/r/issues/comments/(\d+)", url.path)
                if self.command == "PATCH" and match:
                    item = next(c for c in fake.comments if c["id"] == int(match[1]))
                    item["body"] = body["body"]
                    return self.reply(200, {"html_url": "http://example.invalid/edited"})
                self.reply(404, {"message": "Not Found"})

            do_GET = do_POST = do_PATCH = handle_any

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True).start()

    def add(self, login, body):
        self.comments.append({"id": 100 + len(self.comments), "user": login and {"login": login}, "body": body})


@pytest.fixture
def github(monkeypatch):
    fake = FakeGitHub()
    monkeypatch.setenv("GITHUB_API_URL", fake.url)
    monkeypatch.setenv("GITHUB_TOKEN", TOKEN)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    yield fake
    fake.server.shutdown()
    fake.server.server_close()


@pytest.fixture
def md(tmp_path):
    path = tmp_path / "comment.md"
    path.write_text(render(Report("flaky", "t.py::test_é")), encoding="utf-8")
    return path


MARK = marker("t.py::test_é")


def run(md, *extra):
    return comment.main(["--md", str(md), "--repo", "o/r", "--pr", "7", *extra])


def test_creates_then_updates(github, md, capsys):
    assert run(md) == 0
    assert "created" in capsys.readouterr().out
    md.write_text(MARK + "\nnew text é\n", encoding="utf-8")
    assert run(md) == 0
    assert "updated" in capsys.readouterr().out
    assert [c["body"] for c in github.comments] == [MARK + "\nnew text é\n"]


def test_never_edits_other_comments(github, md):
    others = [("mallory", MARK), (None, MARK), (BOT, "text " + MARK), (BOT, marker("t.py::other")),
              ("github-actions", MARK)]
    for login, body in others:
        github.add(login, body)
    assert run(md) == 0
    assert [c["body"] for c in github.comments[:5]] == [body for _, body in others]
    assert len(github.comments) == 6


def test_personal_token_uses_its_own_comments(github, md):
    github.user = "Alice"
    github.add(BOT, MARK)
    github.add("alice", MARK)
    assert run(md) == 0
    assert github.comments[0]["body"] == MARK and github.comments[1]["body"] != MARK


def test_login_option_and_pagination(github, md):
    for i in range(230):
        github.add("someone", f"comment {i}")
    github.add("my-app[bot]", MARK)
    assert run(md, "--login", "my-app[bot]") == 0
    assert len(github.comments) == 231 and github.comments[-1]["body"] != MARK
    assert ("GET", "/user") not in github.calls


def test_dry_run_makes_no_request(github, md, capsys, monkeypatch):
    monkeypatch.delenv("GITHUB_TOKEN")
    assert run(md, "--dry-run") == 0
    assert github.calls == [] and MARK in capsys.readouterr().out


@pytest.mark.parametrize("method,reply,expected", [
    ("POST", (403, {"message": "Resource not accessible"}), "forks"),
    ("POST", (422, {"message": "Validation Failed"}), "Validation Failed"),
    ("GET", (500, b"<html>"), "HTTP 500"),
    ("GET", (301, {"message": "Moved"}, {"Location": "http://127.0.0.1:9/elsewhere"}), "Redirects are not followed"),
    ("GET", (200, b"not json"), "failed"),
])
def test_errors_are_clear(github, md, capsys, method, reply, expected):
    github.fail[method] = reply if len(reply) == 3 else (*reply, {})
    assert run(md) == 1
    error = capsys.readouterr().err
    assert expected in error and TOKEN not in error


def test_bad_token_and_missing_token(github, md, capsys, monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "wrong")
    assert run(md) == 1 and "not valid" in capsys.readouterr().err
    monkeypatch.setenv("GITHUB_TOKEN", " ")
    assert run(md) == 1 and "not set" in capsys.readouterr().err
    assert not any(method != "GET" for method, _ in github.calls)


def test_token_only_goes_to_https(github, md, capsys, monkeypatch):
    monkeypatch.setenv("GITHUB_API_URL", "http://api.example.invalid")
    assert run(md) == 1 and "https is required" in capsys.readouterr().err


def test_rejects_bad_input(github, md, capsys):
    for args in (["--repo", "o/r/../x"], ["--repo", "o/.."], ["--pr", "0"], ["--pr", "7/x"]):
        with pytest.raises(SystemExit):
            run(md, *args)
    md.write_text("no marker", encoding="utf-8")
    assert run(md) == 1
    md.write_text(MARK + "x" * 70_000, encoding="utf-8")
    assert run(md) == 1
    assert run(md.parent / "missing.md") == 1
    assert github.calls == []


# action.yml --------------------------------------------------------------

ACTION = (ROOT / "action.yml").read_text(encoding="utf-8")


def test_action_never_puts_expressions_in_scripts():
    scripts = re.findall(r"^( +)run: (?:\|\n((?:\1  .*\n|\n)+)|(.*)\n)", ACTION, re.M)
    assert len(scripts) == 3
    assert not any("${{" in part for script in scripts for part in script)
    assert re.search(r"  comment:\n.*\n    default: \"false\"", ACTION)


def test_action_gives_the_token_only_to_the_comment_step():
    steps = re.split(r"\n    - name: ", ACTION.split("\n  steps:\n")[1])
    assert [s.splitlines()[0] for s in steps if "github-token" in s] == ["Comment on the pull request"]


def test_examples_are_safe():
    for path in (ROOT / "examples" / "github").glob("*.yml"):
        text = path.read_text(encoding="utf-8")
        used = re.sub(r"#.*", "", text)
        assert "pull_request_target" not in used and "fetch-depth: 0" in used


def analyse(tmp_path, **env):
    """Run the script inside action.yml with a stand-in for the whenbroke CLI."""
    script = textwrap.dedent(re.search(r"<<'PY'\n(.*?)\n +PY\n", ACTION, re.S)[1])
    fake = tmp_path / "fake" / "whenbroke"
    fake.mkdir(parents=True)
    (fake / "__init__.py").write_text("")
    (fake / "cli.py").write_text(
        "import json, sys\nfrom pathlib import Path\n"
        "with open('calls.jsonl', 'a') as f: f.write(json.dumps(sys.argv[1:]) + '\\n')\n"
        "if 'usage' in sys.argv[-1]: sys.exit(2)\n"
        "for a in sys.argv:\n"
        "    if a.startswith(('--html=', '--md=')): Path(a.split('=', 1)[1]).write_text('report ' + sys.argv[-1])\n"
    )
    (tmp_path / "runner").mkdir()
    settings = {
        **os.environ, "PYTHONPATH": str(tmp_path / "fake"), "WB_NODEIDS": "", "WB_MAX_TESTS": "3",
        "WB_GOOD": "", "WB_TIMEOUT": "300", "WB_CACHE_DIR": ".pytest_cache", "WB_SUMMARY": "true",
        "RUNNER_TEMP": str(tmp_path / "runner"), "GITHUB_OUTPUT": str(tmp_path / "output"),
        "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"), "PYTHONUTF8": "1", **env,
    }
    done = subprocess.run([sys.executable, "-"], input=script, cwd=tmp_path, env=settings,
                          capture_output=True, text=True, encoding="utf-8")
    calls = tmp_path / "calls.jsonl"
    calls = [json.loads(line) for line in calls.read_text().splitlines()] if calls.exists() else []
    output = (tmp_path / "output").read_text() if (tmp_path / "output").exists() else ""
    return done, calls, output


def test_action_reads_last_failures_and_limits(tmp_path):
    cache = tmp_path / ".pytest_cache" / "v" / "cache"
    cache.mkdir(parents=True)
    names = ["tests/broken.py", "t.py::a", "t.py::b[$(touch x)]", "t.py::c", "t.py::d"]
    (cache / "lastfailed").write_text(json.dumps(dict.fromkeys(names, True)))
    done, calls, output = analyse(tmp_path)
    assert done.returncode == 0, done.stderr
    assert [c[-1] for c in calls] == names[1:4]
    assert "count=3\n" in output
    summary = (tmp_path / "summary").read_text()
    assert "report t.py::a" in summary and "1 more failing test(s)" in summary


def test_action_inputs(tmp_path):
    done, calls, output = analyse(
        tmp_path, WB_NODEIDS="t.py::a\n--html=evil::x\n t.py::a \nt.py::usage\n", WB_GOOD="v1", WB_SUMMARY="false")
    assert done.returncode == 0, done.stderr
    assert [c[-1] for c in calls] == ["t.py::a", "t.py::usage"] and "--good=v1" in calls[0]
    assert "count=1\n" in output and "::warning::" in done.stdout
    assert not (tmp_path / "summary").exists()


def test_action_without_failures(tmp_path):
    done, calls, output = analyse(tmp_path)
    assert done.returncode == 0 and calls == [] and "count=0\n" in output
