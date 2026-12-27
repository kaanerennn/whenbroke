"""Read-only access to the user's repository, plus temporary worktrees."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from .model import Commit


class GitError(RuntimeError):
    pass


# Set by git inside hooks. They would redirect our commands to another repo.
# User settings that would run hooks or change the output we parse.
_CONFIG = ("-c", f"core.hooksPath={os.devnull}", "-c", "core.fsmonitor=false",
           "-c", "core.quotePath=false", "-c", "log.showSignature=false")
_GIT_ENV = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_PREFIX", "GIT_COMMON_DIR")


def clean_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in _GIT_ENV}
    env["GIT_OPTIONAL_LOCKS"] = "0"  # `git status` must not refresh the user's index
    return env


class Repo:
    def __init__(self, path: str | Path = "."):
        self.root = Path(path).resolve()
        self.root = Path(self.git("rev-parse", "--show-toplevel").strip()).resolve()

    def git(self, *args: str, cwd: Path | None = None) -> str:
        return self.git_bytes(*args, cwd=cwd).decode("utf-8", "replace")

    def git_bytes(self, *args: str, cwd: Path | None = None) -> bytes:
        try:
            proc = subprocess.run(
                ["git", *_CONFIG, *args], cwd=cwd or self.root, env=clean_env(),
                capture_output=True, stdin=subprocess.DEVNULL,
            )
        except FileNotFoundError:
            raise GitError("git was not found on PATH") from None
        if proc.returncode:
            message = proc.stderr.decode("utf-8", "replace").strip()
            raise GitError(message or f"git {args[0]} failed")
        return proc.stdout

    def resolve(self, rev: str) -> str:
        try:
            return self.git("rev-parse", "--verify", "--end-of-options", f"{rev}^{{commit}}").strip()
        except GitError:
            raise GitError(f"{rev!r} is not a commit in this repository") from None

    def commit(self, sha: str) -> Commit:
        out = self.git("show", "-s", "--format=%H%x00%s%x00%an%x00%aI", sha)
        return Commit(*out.rstrip("\n").split("\0"))

    def ancestors(self, sha: str, *paths: str) -> list[str]:
        """First-parent history, newest first, including `sha`.
        With paths, only commits that change a matching file."""
        return self.git("rev-list", "--first-parent", sha, "--", *paths).split()

    def is_ancestor(self, old: str, new: str) -> bool:
        proc = subprocess.run(
            ["git", "merge-base", "--is-ancestor", old, new],
            cwd=self.root, env=clean_env(), capture_output=True,
        )
        if proc.returncode > 1:
            raise GitError(proc.stderr.decode("utf-8", "replace").strip())
        return proc.returncode == 0

    def changed_files(self, old: str, new: str) -> list[str]:
        out = self.git("diff", "--name-only", "-z", "--no-renames", "--no-ext-diff", old, new, "--")
        return [name for name in out.split("\0") if name]

    def parents(self, sha: str) -> list[str]:
        return self.git("rev-list", "--parents", "-n", "1", sha).split()[1:]

    def branch(self, tip: str, main: str) -> list[str]:
        """First-parent history of a merged branch, newest first, ending with
        the commit it started from. Empty if there is no such commit."""
        own = self.git("rev-list", "--first-parent", tip, f"^{main}").split()
        start = self.parents(own[-1]) if own else []
        return own + start[:1] if start else []

    def merge_base(self, a: str, b: str, among: list[str]) -> str | None:
        """Newest commit in `among` that both contain."""
        shared = set(self.git("rev-list", a).split()) & set(self.git("rev-list", b).split())
        return next((sha for sha in among if sha in shared), None)

    def is_shallow(self) -> bool:
        return self.git("rev-parse", "--is-shallow-repository").strip() == "true"

    def is_dirty(self) -> bool:
        return bool(self.git("status", "--porcelain", "--untracked-files=no").strip())

    def file_at(self, sha: str, path: str) -> bytes | None:
        try:
            return self.git_bytes("cat-file", "blob", f"{sha}:{path}")
        except GitError:
            return None

    def diff(self, old: str, new: str) -> str:
        return self.git("diff", "--no-color", "--no-ext-diff", "--no-textconv",
                        "--src-prefix=a/", "--dst-prefix=b/", old, new, "--")


class Worktree:
    """A detached checkout in the temp directory, removed on exit."""

    def __init__(self, repo: Repo, sha: str):
        self.repo = repo
        self._tmp = Path(tempfile.mkdtemp(prefix="whenbroke-")).resolve()
        self.path = self._tmp / "tree"
        try:
            self.repo.git("worktree", "add", "--detach", "--force", str(self.path), sha)
        except BaseException:
            self.close()
            raise

    def checkout(self, sha: str) -> None:
        self.repo.git("checkout", "--detach", "--force", sha, cwd=self.path)
        self.repo.git("clean", "-ffdxq", cwd=self.path)

    def overlay(self, path: str, content: bytes) -> None:
        target = self.path / path
        if not target.resolve().is_relative_to(self.path):
            raise GitError(f"refusing to write outside the worktree: {path}")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)

    def close(self) -> None:
        try:
            self.repo.git("worktree", "remove", "--force", "--force", str(self.path))
        except GitError:
            pass  # may never have been registered, or a file is still locked
        # On Windows, files stay locked for a moment after a process ends.
        for _ in range(10):
            shutil.rmtree(self._tmp, ignore_errors=True)
            if not self._tmp.exists():
                return
            time.sleep(0.2)
        print(f"whenbroke: could not remove {self._tmp}; is a process still using it?",
              file=sys.stderr)

    def __enter__(self) -> "Worktree":
        return self

    def __exit__(self, *exc) -> None:
        self.close()
