"""The case format, and a builder that writes a whole history in one git call."""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

Tree = dict[str, str]


@dataclass(frozen=True)
class Line:
    """A line named by a text that occurs exactly once in the file."""

    file: str
    text: str

    def number(self, tree: Tree) -> int:
        hits = [n for n, line in enumerate(tree[self.file].splitlines(), 1) if self.text in line]
        if len(hits) != 1:
            raise ValueError(f"{self.text!r} is on {len(hits)} lines of {self.file}, expected 1")
        return hits[0]


@dataclass(frozen=True)
class Commit:
    subject: str
    files: dict[str, str | None] = field(default_factory=dict)  # None deletes
    edits: tuple[tuple[str, str, str], ...] = ()  # (file, old, new); old occurs once
    bug: bool = False  # the known culprit
    broken: bool = False  # the project does not import at this commit
    before_feature: bool = False  # the tested feature does not exist yet, so the test fails
    branch: str = "main"  # a new name forks from the current tip of main
    merge: str | None = None  # merge this branch into `branch`


@dataclass(frozen=True)
class Case:
    """One history and its answer.

    cause: the line whose change introduced the bug, in the culprit commit.
    removed: use instead of `cause` when the culprit deleted the line; it is
        looked up in the last good commit.
    observed: set only when recorded values cannot differ at the cause yet, for
        example after `b = a` instead of `b = list(a)`. It is the first line
        whose effect is visible, derived by reading the code.
    """

    name: str
    test: str
    commits: tuple[Commit, ...]
    status: str = "found"
    cause: Line | None = None
    removed: Line | None = None
    observed: Line | None = None
    folder: str | None = None  # directory name of the repository

    @property
    def test_file(self) -> str:
        return self.test.partition("::")[0]


@dataclass
class Built:
    case: Case
    path: Path
    shas: list[str]
    trees: list[Tree]
    parents: list[list[int]]

    @property
    def culprit(self) -> int:
        return next(i for i, c in enumerate(self.case.commits) if c.bug)

    @property
    def good(self) -> int:
        """The nearest first-parent ancestor of the culprit that can be tested."""
        index = self.parents[self.culprit][0]
        while self.case.commits[index].broken:
            index = self.parents[index][0]
        return index

    def has_bug(self, index: int) -> bool:
        """Is the culprit this commit or one of its ancestors?"""
        return index == self.culprit or any(map(self.has_bug, self.parents[index]))

    def first_parents(self) -> list[int]:
        """Main history, newest first."""
        index, result = len(self.shas) - 1, []
        while True:
            result.append(index)
            if not self.parents[index]:
                return result
            index = self.parents[index][0]


def git(path: Path, *args: str, stdin: bytes | None = None) -> bytes:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["GIT_OPTIONAL_LOCKS"] = "0"
    proc = subprocess.run(["git", *args], cwd=path, env=env, input=stdin, capture_output=True)
    if proc.returncode:
        raise RuntimeError(f"git {args[0]}: {proc.stderr.decode('utf-8', 'replace')}")
    return proc.stdout


def plan(case: Case) -> tuple[list[Tree], list[list[int]]]:
    """Work out the files and parents of every commit."""
    trees: list[Tree] = []
    parents: list[list[int]] = []
    tips: dict[str, int] = {}
    forks: dict[str, int] = {}
    for index, commit in enumerate(case.commits):
        if commit.branch not in tips and tips:
            tips[commit.branch] = forks[commit.branch] = tips["main"]
        parent = tips.get(commit.branch)
        tree = dict(trees[parent]) if parent is not None else {}
        links = [parent] if parent is not None else []
        if commit.merge:
            base, theirs = trees[forks[commit.merge]], trees[tips[commit.merge]]
            for file in base.keys() | theirs.keys():
                if base.get(file) == theirs.get(file):
                    continue
                if tree.get(file) != base.get(file):
                    raise ValueError(f"{case.name}: {file} changed on both branches")
                if file in theirs:
                    tree[file] = theirs[file]
                else:
                    del tree[file]
            links.append(tips[commit.merge])
        for file, text in commit.files.items():
            if text is None:
                del tree[file]
            else:
                tree[file] = text
        for file, old, new in commit.edits:
            if tree[file].count(old) != 1:
                raise ValueError(f"{case.name}: {old!r} occurs {tree[file].count(old)}x in {file}")
            tree[file] = tree[file].replace(old, new)
        trees.append(tree)
        parents.append(links)
        tips[commit.branch] = index
    return trees, parents


def _data(content: bytes) -> bytes:
    return b"data %d\n%s\n" % (len(content), content)


def build(case: Case, folder: Path) -> Built:
    """Create the repository below `folder`, checked out at the tip of main."""
    trees, parents = plan(case)
    path = folder / (case.folder or case.name)
    path.mkdir(parents=True)
    git(path, "init", "-q", "-b", "main", "--template=")
    with (path / ".git" / "config").open("a", encoding="utf-8", newline="\n") as config:
        config.write(
            '[user]\n\tname = Test\n\temail = test@example.invalid\n'
            "[commit]\n\tgpgsign = false\n[core]\n\tautocrlf = false\n"
        )
    stream = []
    for index, commit in enumerate(case.commits):
        who = b"Test <test@example.invalid> %d +0000\n" % (1_700_000_000 + index * 3600)
        stream += [b"commit refs/heads/%s\n" % commit.branch.encode(), b"mark :%d\n" % (index + 1),
                   b"author " + who, b"committer " + who, _data(commit.subject.encode())]
        links = parents[index]
        if links:
            stream.append(b"from :%d\n" % (links[0] + 1))
        stream += [b"merge :%d\n" % (link + 1) for link in links[1:]]
        before = trees[links[0]] if links else {}
        for file, text in trees[index].items():
            if before.get(file) != text:
                stream += [b"M 100644 inline %s\n" % file.encode(), _data(text.encode())]
        stream += [b"D %s\n" % file.encode() for file in before.keys() - trees[index].keys()]
    git(path, "fast-import", "--quiet", "--export-marks=.git/corpus-marks", stdin=b"".join(stream))
    marks_file = path / ".git" / "corpus-marks"
    marks = dict(line.split() for line in marks_file.read_text(encoding="ascii").splitlines())
    marks_file.unlink()
    git(path, "reset", "-q", "--hard", "main")
    return Built(case, path, [marks[f":{i + 1}"] for i in range(len(case.commits))], trees, parents)


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def chore(subject: str, **kwargs) -> Commit:
    """An unrelated commit."""
    return Commit(subject, {f"docs/{slug(subject)}.md": subject + ".\n"}, **kwargs)
