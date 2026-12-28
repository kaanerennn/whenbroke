"""Read-only access to the user's repository, plus temporary worktrees."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Collection
from datetime import datetime
from pathlib import Path

from .model import UNCOMMITTED, Commit

# A snapshot leaves out untracked files that are probably data or tools.
MAX_UNTRACKED_BYTES = 5_000_000
MAX_UNTRACKED_FILES = 500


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
        self.snapshot: str | None = None  # a commit of the working copy, see take_snapshot()
        self.base: str | None = None  # the commit the snapshot was made on
        self.untracked: list[str] = []  # files only the snapshot has
        self._objects: dict[str, str] = {}
        self.root = Path(self.git("rev-parse", "--show-toplevel").strip()).resolve()

    def git(self, *args: str, cwd: Path | None = None, **options) -> str:
        return self.git_bytes(*args, cwd=cwd, **options).decode("utf-8", "replace")

    def git_bytes(self, *args: str, cwd: Path | None = None, stdin: bytes = b"",
                  env: dict[str, str] | None = None) -> bytes:
        try:
            proc = subprocess.run(
                ["git", *_CONFIG, *args], cwd=cwd or self.root,
                env=clean_env() | self._objects | (env or {}), capture_output=True, input=stdin,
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

    def take_snapshot(self, tmp: Path, ignore: Collection[Path] = ()) -> list[str]:
        """Commit the working copy without touching the repository: the index and
        all new objects live in `tmp`. Returns the untracked files left out."""
        objects = Path(tmp) / "objects"
        objects.mkdir()
        real = (self.root / self.git("rev-parse", "--git-path", "objects").strip()).resolve()
        others = os.environ.get("GIT_ALTERNATE_OBJECT_DIRECTORIES")
        # Quoted, because the path may contain the separator.
        quoted = '"' + real.as_posix().replace("\\", "\\\\").replace('"', '\\"') + '"'
        self._objects = {
            "GIT_OBJECT_DIRECTORY": str(objects),
            "GIT_ALTERNATE_OBJECT_DIRECTORIES": quoted + (os.pathsep + others if others else ""),
        }
        env = {"GIT_INDEX_FILE": str(Path(tmp) / "index")}
        for role in ("AUTHOR", "COMMITTER"):
            env |= {f"GIT_{role}_NAME": "whenbroke", f"GIT_{role}_EMAIL": "whenbroke@example.invalid"}
        index = self.root / self.git("rev-parse", "--git-path", "index").strip()
        if index.exists():
            # Keep the time: git needs it to notice edits made just after a commit.
            shutil.copy2(index, env["GIT_INDEX_FILE"])

        names = self.git("ls-files", "--others", "--exclude-standard", "-z").split("\0")
        names = [n for n in names if n and not n.endswith("/") and self.root / n not in ignore]
        wanted = [n for n in names if self._is_small(n)]
        if len(wanted) > MAX_UNTRACKED_FILES:
            wanted = [n for n in wanted if n.endswith(".py")][:MAX_UNTRACKED_FILES]
        self.git("add", "--update", env=env)
        if wanted:
            self.git("add", "--pathspec-from-file=-", "--pathspec-file-nul", env=env | {"GIT_LITERAL_PATHSPECS": "1"},
                     stdin="\0".join(wanted).encode("utf-8", "surrogateescape"))
        self.base, self.untracked = self.resolve("HEAD"), wanted
        self.snapshot = self.git("commit-tree", self.git("write-tree", env=env).strip(),
                                 "-p", self.base, "-m", "Uncommitted changes", env=env).strip()
        return sorted(set(names) - set(wanted))

    def _is_small(self, name: str) -> bool:
        try:
            return (self.root / name).lstat().st_size <= MAX_UNTRACKED_BYTES
        except OSError:
            return False

    def commit(self, sha: str) -> Commit:
        if sha == self.snapshot:
            now = datetime.now().astimezone().isoformat(timespec="seconds")
            return Commit(UNCOMMITTED, "Your uncommitted changes", "you", now)
        out = self.git("show", "-s", "--format=%H%x00%s%x00%an%x00%aI", sha)
        return Commit(*out.rstrip("\n").split("\0"))

    def ancestors(self, sha: str, *paths: str) -> list[str]:
        """First-parent history, newest first, including `sha`.
        With paths, only commits that change a matching file."""
        return self.git("rev-list", "--first-parent", sha, "--", *paths).split()

    def is_ancestor(self, old: str, new: str) -> bool:
        proc = subprocess.run(
            ["git", "merge-base", "--is-ancestor", old, new],
            cwd=self.root, env=clean_env() | self._objects, capture_output=True,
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

    def is_dirty(self, untracked: bool = False) -> bool:
        return bool(self.git("status", "--porcelain",
                             f"--untracked-files={'normal' if untracked else 'no'}").strip())

    def file_at(self, sha: str, path: str) -> bytes | None:
        try:
            return self.git_bytes("cat-file", "blob", f"{sha}:{path}")
        except GitError:
            return None

    def diff(self, old: str, new: str) -> str:
        # Untracked files may hold anything, and reports get shared. Only show code.
        hidden = [f":(top,exclude,literal){n}" for n in self.untracked if not n.endswith(".py")]
        return self.git("diff", "--no-color", "--no-ext-diff", "--no-textconv",
                        "--src-prefix=a/", "--dst-prefix=b/", old, new, "--",
                        *([":/", *hidden] if hidden and new == self.snapshot else []))


class Worktree:
    """A detached checkout in the temp directory, removed on exit."""

    def __init__(self, repo: Repo, sha: str):
        self.repo = repo
        self._tmp = Path(tempfile.mkdtemp(prefix="whenbroke-")).resolve()
        self.path = self._tmp / "tree"
        try:
            self.repo.git("worktree", "add", "--detach", "--force", str(self.path),
                          self.repo.base if sha == self.repo.snapshot else sha)
        except BaseException:
            self.close()
            raise

    def checkout(self, sha: str) -> None:
        snapshot = sha == self.repo.snapshot
        # HEAD must be a commit that git also finds when the test itself runs git.
        self.repo.git("checkout", "--detach", "--force", self.repo.base if snapshot else sha, cwd=self.path)
        self.repo.git("clean", "-ffdxq", cwd=self.path)
        if snapshot:
            self.repo.git("read-tree", "--reset", "-u", sha, cwd=self.path)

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
