"""Create or update the whenbroke comment on a pull request.

python -m whenbroke.comment --md FILE --repo OWNER/NAME --pr N [--dry-run]

The token is read from GITHUB_TOKEN only. It needs "pull-requests: write".
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

ACTIONS_BOT = "github-actions[bot]"
MARKER = re.compile(r"<!-- whenbroke:[^\s<>]+ -->")
MAX_BODY = 65_536
PER_PAGE = 100
MAX_PAGES = 100


class CommentError(Exception):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """urllib would resend the token to whatever host a redirect names."""

    def redirect_request(self, *args, **kwargs):
        return None


class GitHub:
    def __init__(self, token: str, api: str = "https://api.github.com", timeout: float = 30):
        parts = urlsplit(api)
        local = parts.hostname in ("127.0.0.1", "localhost", "::1")
        if not parts.hostname or not (parts.scheme == "https" or (parts.scheme == "http" and local)):
            raise CommentError(f"refusing to send the token to {api!r}: https is required")
        self.api, self.token, self.timeout = api.rstrip("/"), token, timeout
        self.opener = urllib.request.build_opener(_NoRedirect)

    def request(self, method: str, path: str, body: dict | None = None):
        request = urllib.request.Request(
            self.api + path, method=method,
            data=None if body is None else json.dumps(body).encode("utf-8"),
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {self.token}",
                "Content-Type": "application/json",
                "User-Agent": "whenbroke",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        try:
            with self.opener.open(request, timeout=self.timeout) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            with error:
                raise CommentError(_explain(method, path, error), error.code) from None
        except (OSError, ValueError) as error:  # URLError and timeouts are OSErrors
            raise CommentError(f"{method} {path} failed: {getattr(error, 'reason', error)}") from None


def _explain(method: str, path: str, error: urllib.error.HTTPError) -> str:
    try:
        message = str(json.loads(error.read(100_000).decode("utf-8"))["message"])
    except (OSError, ValueError, KeyError, TypeError):
        message = str(error.reason)
    message = "".join(c if c.isprintable() else " " for c in message)[:300]
    hint = {
        401: "GITHUB_TOKEN is not valid.",
        403: "The token needs 'pull-requests: write'. In pull requests from forks the token is "
             "read-only, so commenting is not possible there. This can also be a rate limit.",
        404: "Check --repo and --pr, and that the token can read the repository.",
        422: "GitHub rejected the comment.",
    }.get(error.code, "")
    if 300 <= error.code < 400:
        hint = "Redirects are not followed. Was the repository renamed?"
    return f"{method} {path}: HTTP {error.code} {message}. {hint}".rstrip()


def own_login(github: GitHub) -> str:
    """The account behind the token. Installation tokens, such as the one GitHub
    Actions provides, may not call /user; for those assume the Actions bot."""
    try:
        return str(github.request("GET", "/user")["login"])
    except CommentError as error:
        if error.status in (403, 404):
            return ACTIONS_BOT
        raise


def find_comment(github: GitHub, repo: str, pr: int, marker: str, login: str) -> int | None:
    """Only a comment by `login` counts: a write token could edit anyone's."""
    for page in range(1, MAX_PAGES + 1):
        comments = github.request(
            "GET", f"/repos/{repo}/issues/{pr}/comments?per_page={PER_PAGE}&page={page}")
        for comment in comments:
            author = (comment.get("user") or {}).get("login") or ""
            if author.lower() == login.lower() and (comment.get("body") or "").startswith(marker):
                return int(comment["id"])
        if len(comments) < PER_PAGE:
            return None
    raise CommentError(f"more than {PER_PAGE * MAX_PAGES} comments; not adding another")


def publish(github: GitHub, repo: str, pr: int, body: str, login: str | None = None) -> tuple[str, str]:
    """Return ("created" or "updated", url)."""
    found = find_comment(github, repo, pr, read_marker(body), login or own_login(github))
    if found is None:
        result = github.request("POST", f"/repos/{repo}/issues/{pr}/comments", {"body": body})
        return "created", str(result.get("html_url", ""))
    result = github.request("PATCH", f"/repos/{repo}/issues/comments/{found}", {"body": body})
    return "updated", str(result.get("html_url", ""))


def read_marker(body: str) -> str:
    match = MARKER.match(body)
    if not match:
        raise CommentError("the file does not start with a whenbroke marker; create it with --md")
    if len(body) > MAX_BODY:
        raise CommentError(f"the comment is longer than GitHub allows ({MAX_BODY} characters)")
    return match[0]


def _repo(text: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9._-]+", text) or text.split("/")[1] in (".", ".."):
        raise argparse.ArgumentTypeError("expected OWNER/NAME")
    return text


def _pr(text: str) -> int:
    if not re.fullmatch(r"[1-9][0-9]{0,9}", text):
        raise argparse.ArgumentTypeError("expected a pull request number")
    return int(text)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m whenbroke.comment", description=(
        "Create or update the whenbroke comment on a pull request. The comment contains "
        "values from the test run. The token is read from GITHUB_TOKEN."))
    parser.add_argument("--md", required=True, metavar="FILE", help="written by whenbroke --md")
    parser.add_argument("--repo", required=True, type=_repo, metavar="OWNER/NAME")
    parser.add_argument("--pr", required=True, type=_pr, metavar="N")
    parser.add_argument("--login", metavar="NAME", help=(
        "account that owns the comment, for example my-app[bot]; only needed for the token "
        f"of a GitHub App other than {ACTIONS_BOT}"))
    parser.add_argument("--dry-run", action="store_true",
                        help="print the comment and make no network request")
    args = parser.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    try:
        try:
            body = Path(args.md).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as error:
            raise CommentError(f"cannot read {args.md}: {error}") from None
        read_marker(body)
        if args.dry_run:
            print(f"Dry run: would create or update a comment on {args.repo}#{args.pr}:\n")
            print(body)
            return 0
        token = os.environ.get("GITHUB_TOKEN", "").strip()
        if not token:
            raise CommentError("GITHUB_TOKEN is not set")
        if not re.fullmatch(r"[\x21-\x7e]+", token):
            raise CommentError("GITHUB_TOKEN contains characters that a token cannot have")
        github = GitHub(token, os.environ.get("GITHUB_API_URL") or "https://api.github.com")
        action, url = publish(github, args.repo, args.pr, body, args.login)
    except CommentError as error:
        print(f"whenbroke comment: {error}", file=sys.stderr)
        return 1
    print(f"Comment {action}: {url}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
