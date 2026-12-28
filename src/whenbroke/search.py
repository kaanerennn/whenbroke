"""Find the first failing commit, record both sides and compare them."""

from __future__ import annotations

import re
import tempfile
from collections.abc import Callable, Collection
from pathlib import Path, PurePosixPath

from .gitops import Repo, Worktree
from .model import Report, Trace
from .runner import Runner, WrongCode, same_failure

FAILING = ("failed", "error")
EXTRA_COMMITS = 15  # tried one by one when stepping back finds no passing commit
CLEAN_CHECKOUT = ("Each commit is tested in a clean checkout, without git-ignored files or submodules. "
                  "If the test fails differently for you, that is probably why.")


class UsageError(Exception):
    pass


def split_nodeid(repo: Repo, nodeid: str, cwd: Path) -> tuple[str, str]:
    """Return (nodeid relative to the repo root, test file)."""
    file, sep, rest = nodeid.partition("::")
    if not sep or not rest:
        raise UsageError("name a single test, for example tests/test_cart.py::test_total")
    for base in (cwd, repo.root):
        full = (base / file).resolve()
        if full.is_relative_to(repo.root) and full.is_file():
            break
    else:
        full = (cwd / file).resolve()
        if not full.is_relative_to(repo.root):
            raise UsageError(f"{file} is outside the repository")
    rel = full.relative_to(repo.root).as_posix()
    return f"{rel}::{rest}", rel


def investigate(nodeid: str, *, path: Path, good: str | None = None, bad: str | None = None,
                timeout: float = 300, max_events: int | None = None,
                pytest_args: list[str] | None = None, ignore: Collection[Path] = (),
                say: Callable[[str], None] = lambda text: None) -> Report:
    """Without `bad`, start from the working copy: HEAD plus uncommitted changes,
    except the untracked files in `ignore`."""
    repo, path = Repo(path), path.resolve()
    nodeid, test_file = split_nodeid(repo, nodeid, path)
    options = dict(path=path, good=good, timeout=timeout, max_events=max_events,
                   pytest_args=pytest_args, say=say)
    if bad is not None or not repo.is_dirty(untracked=True):
        return _investigate(repo, nodeid, test_file, bad=bad or "HEAD", **options)

    with tempfile.TemporaryDirectory(prefix="whenbroke-git-", ignore_cleanup_errors=True) as tmp:
        left_out = repo.take_snapshot(Path(tmp), ignore)
        say("Including your uncommitted changes")
        report = _investigate(repo, nodeid, test_file, bad=repo.snapshot, **options)
        if left_out and report.status != "not_failing":
            report.notes.append(f"{len(left_out)} untracked file(s) were left out, such as {left_out[0]}.")
    if report.status == "not_failing":
        repo = Repo(path)
        if repo.file_at(repo.resolve("HEAD"), test_file) is not None:
            say("The test passes with your uncommitted changes, checking the last commit")
            report = _investigate(repo, nodeid, test_file, bad="HEAD", **options)
            report.notes.append("The test passes with your uncommitted changes, so the last commit "
                                "was checked without them.")
    return report


def _investigate(repo: Repo, nodeid: str, test_file: str, *, path: Path, good: str | None, bad: str,
                 timeout: float, max_events: int | None, pytest_args: list[str] | None,
                 say: Callable[[str], None]) -> Report:
    bad_sha = repo.resolve(bad)
    source = repo.file_at(bad_sha, test_file)
    if source is None:
        where = "in your checkout, or git ignores it" if bad_sha == repo.snapshot else f"at {bad}"
        raise UsageError(f"{test_file} does not exist {where}")
    good_sha = repo.resolve(good) if good else None
    if good_sha and (good_sha == bad_sha or not repo.is_ancestor(good_sha, bad_sha)):
        raise UsageError(f"{good} is not an ancestor of {bad}")

    report = Report("incomplete", nodeid)
    if repo.snapshot is None and repo.is_dirty():
        report.notes.append("Uncommitted changes were ignored; only commits are tested.")
    with Worktree(repo, bad_sha) as tree:
        runner = Runner(repo, tree, nodeid, test_file, source, subdir=path.relative_to(repo.root),
                        timeout=timeout, max_events=max_events, pytest_args=pytest_args)
        try:
            _Search(repo, runner, report, bad_sha, say).run(good_sha)
        except WrongCode as error:
            report = Report("incomplete", nodeid, tested=report.tested, notes=[
                f"The test imported project code from your checkout ({error}) instead of the "
                "commit being tested, so any answer would be wrong. This can happen with "
                "editable installs."])
    return report


class _Search:
    """History is newest first, so the good side has the higher index."""

    def __init__(self, repo: Repo, runner: Runner, report: Report, bad_sha: str,
                 say: Callable[[str], None]):
        self.repo, self.runner, self.report, self.say = repo, runner, report, say
        # First parents only; inside_merge() looks into a merge that is to blame.
        self.head_sha = bad_sha
        self.history = repo.ancestors(bad_sha)
        self.results: dict[str, str] = {}
        self.messages: dict[str, str] = {}  # of the failing commits
        self.head = Trace(report.nodeid, "missing")
        self.head_started = False

    def is_same_failure(self, trace: Trace) -> bool:
        return (trace.outcome == self.head.outcome and self.runner.started == self.head_started
                and same_failure(trace.failure, self.head.failure, self.runner.test_file))

    def test(self, index: int) -> str:
        """"passed", "failing" (the failure we are looking for), "different"
        (another failure) or "untestable"."""
        sha = self.history[index]
        if sha not in self.results:
            trace = self.runner.run(sha)
            if trace.outcome == "passed":
                result = "passed"
            elif self.is_same_failure(trace):
                result = "failing"
                self.messages[sha] = _message(trace)
            elif trace.outcome == self.head.outcome and self.runner.started == self.head_started:
                result = "different"
            else:
                # Cannot be imported, lacks a fixture, timed out... That says
                # nothing about this failure.
                result = "untestable"
            self.results[sha] = result
            self.report.tested += 1
            self.report.skipped += result == "untestable"
            self.say(f"  {self.repo.commit(sha).short}  {'fails differently' if result == 'different' else result}")
        return self.results[sha]

    def run(self, good_sha: str | None) -> None:
        if not self.confirm():
            return
        found = self.check_good(good_sha) if good_sha else self.step_back()
        if found is None:
            self.report.status = "no_good_commit"
            self.report.notes.append(CLEAN_CHECKOUT)
            return
        hi, lo = self.bisect(*found)
        while (nearer := self.nearer_pass(hi)) is not None:
            hi, lo = self.bisect(self.newest_failure_before(nearer), nearer)
        gaps = bool(self.untested(hi))
        while (inner := self.inside_merge(hi, lo)) is not None:
            hi, lo = self.bisect(*inner)
        self.explain(hi, lo, gaps)

    def confirm(self) -> bool:
        report, runner = self.report, self.runner
        self.say("Checking that the test fails")
        self.head = report.bad_trace = runner.run(self.history[0])
        self.head_started = runner.started
        report.tested = 1
        second = runner.run(self.history[0])
        if not self.is_same_failure(second):
            report.status = "flaky"
            report.notes.append("Two runs of the same commit gave different results: "
                                f"{_describe(self.head)}; {_describe(second)}.")
            return False
        if self.head.outcome == "passed":
            report.status, report.bad_trace = "not_failing", None
            return False
        if self.head.outcome not in FAILING:
            from .recorder import scrub

            report.notes.append(f"The test could not be run ({self.head.outcome}).")
            report.notes += self.head.warnings
            report.notes += [scrub(x) for x in runner.last_output.strip().splitlines()[-5:]]
            return False
        self.results[self.history[0]] = "failing"
        self.messages[self.history[0]] = _message(self.head)
        return True

    def check_good(self, good_sha: str) -> tuple[int, int] | None:
        base = good_sha
        if good_sha not in self.history:
            base = self.repo.merge_base(good_sha, self.history[0], self.history)
            if base is None:
                self.report.notes.append("The good commit shares no first-parent history with the bad one.")
                return None
            self.report.notes.append(f"The good commit is on a merged branch; {base[:8]}, where that "
                                     "branch started, was used instead.")
        self.say("Checking the good commit")
        index = self.history.index(base)
        if self.test(index) != "passed":
            self.report.notes.append("The test does not pass at the commit given as good.")
            return None
        return 0, index

    def step_back(self) -> tuple[int, int] | None:
        self.say("Looking for a commit where the test passes")
        last, index, hi, step = len(self.history) - 1, 0, 0, 1
        while index < last:
            index, step = min(index + step, last), step * 2
            state = self.test(index)
            if state == "passed":
                return hi, index
            if state == "failing":
                hi = index
        if (index := self.oldest_failure(hi)) is not None:
            return self.newest_failure_before(index), index
        # The steps may also have jumped over a short period where it passed.
        for index in self.untested(len(self.history))[:EXTRA_COMMITS]:
            if self.test(index) == "passed":
                return self.newest_failure_before(index), index

        report = self.report
        if report.tested < len(self.history):
            report.notes.append(f"Only {report.tested} of {len(self.history)} commits were tested. "
                                "If you know one where it passed, use --good.")
        if self.repo.is_shallow():
            report.notes.append("This is a shallow clone. Fetch the full history and retry.")
        self.check_test_change()
        return None

    def oldest_failure(self, hi: int) -> int | None:
        """Narrow down where this failure began. Older commits fail in another
        way, often because the code did not exist yet, and a passing period may
        lie in between. Returns a passing commit if it meets one."""
        old = min((i for i, sha in enumerate(self.history) if i > hi and sha in self.results),
                  default=None)
        if old is None:
            self.report.notes.append("The test fails in the same way at the oldest commit too.")
            return None
        while old - hi > 1:
            middle = (hi + old) // 2
            state = self.test(middle)
            if state == "passed":
                return middle
            if state == "failing":
                hi = middle
            else:
                old = middle
        first = self.repo.commit(self.history[hi])
        self.report.notes.append(
            f"This failure goes back to {first.short} ({first.subject}). Before that the test could not "
            "run or failed in another way, so it may never have passed.")
        return None

    def untested(self, end: int) -> list[int]:
        """Commits that touch Python files first: they cover every state of the code."""
        code = set(self.repo.ancestors(self.history[0], "*.py"))
        rest = [i for i, sha in enumerate(self.history[:end]) if sha not in self.results]
        return sorted(rest, key=lambda i: (self.history[i] not in code, i))

    def nearer_pass(self, hi: int) -> int | None:
        """The test may have been broken, fixed and broken again. The steps can
        jump over that, but then the message at the culprit usually differs."""
        if self.messages[self.history[hi]] == self.messages[self.history[0]]:
            return None
        self.say("The failure message has changed since, checking the commits between")
        for index in self.untested(hi)[:EXTRA_COMMITS]:
            if self.test(index) == "passed":
                return index
        return None

    def newest_failure_before(self, good: int) -> int:
        return max(i for i in range(good) if self.results.get(self.history[i]) == "failing")

    def check_test_change(self) -> None:
        """Every commit was tried with today's test. Was the test itself the change?"""
        changes = [s for s in self.repo.ancestors(self.history[0], self.runner.test_file)
                   if s in self.history]
        if not changes or changes[0] == self.history[-1]:
            return
        before = self.history[self.history.index(changes[0]) + 1]
        if self.runner.run(before, overlay=False).outcome == "passed":
            commit = self.repo.commit(changes[0])
            self.report.notes.append(
                f"The test file was changed in {commit.short} ({commit.subject}). The version of "
                "the test before that change passed, so the new expectations may be the difference.")

    def bisect(self, hi: int, lo: int) -> tuple[int, int]:
        self.say("Bisecting")
        while True:
            open_ = [i for i in range(hi + 1, lo)
                     if self.results.get(self.history[i]) not in ("untestable", "different")]
            if not open_:
                return hi, lo
            index = open_[len(open_) // 2]
            state = self.test(index)
            if state == "passed":
                lo = index
            elif state == "failing":
                hi = index

    def inside_merge(self, hi: int, lo: int) -> tuple[int, int] | None:
        """If a merge broke the test, continue on the branch it brought in."""
        merge = self.history[hi]
        parents = self.repo.parents(merge)
        if len(parents) < 2 or lo != hi + 1:
            return None
        for tip in parents[1:]:
            branch = self.repo.branch(tip, parents[0])
            if not branch:
                continue
            main, self.history = self.history, branch
            self.say(f"Looking inside merge {merge[:8]}")
            last = len(branch) - 1
            if self.test(0) == "failing" and self.test(last) == "passed":
                commit = self.repo.commit(merge)
                self.report.notes.append(f"It was merged in {commit.sha[:8]} ({commit.subject}).")
                return 0, last
            self.history = main
        return None

    def explain(self, hi: int, lo: int, gaps: bool) -> None:
        from .compare import compare
        from .recorder import scrub

        report, runner = self.report, self.runner
        good, bad = self.history[lo], self.history[hi]
        self.say("Recording both sides")
        good_trace = runner.run(good, record=True)
        bad_trace = runner.run(bad, record=True)
        steady = self.is_same_failure(bad_trace)
        # Interleaved with the runs above, one more of each exposes most flaky
        # tests. The second good recording also shows which values are random.
        control = runner.run(good, record=True)
        steady = steady and self.is_same_failure(runner.run(bad))
        if not steady or good_trace.outcome != "passed" or control.outcome != "passed":
            report.status = "flaky"
            report.notes.append("Repeated runs of the same commit gave different results, "
                                "so no commit is blamed.")
            return

        report.good, report.bad = self.repo.commit(good), self.repo.commit(bad)
        report.good_trace, report.bad_trace = good_trace, bad_trace
        report.diff = scrub(self.repo.diff(good, bad))
        report.comparison = compare(good_trace, bad_trace, control)
        report.status = "found" if report.comparison.first else "no_divergence"

        _hide_digests(report)
        if self.messages[bad] != self.messages[self.head_sha]:
            self.doubt("The failure message at the reported commit differs from the one at the "
                       f"checked commit, which is: {self.messages[self.head_sha]}",
                       lower=gaps)
        between = [self.results[self.history[i]] for i in range(hi + 1, lo)]
        for state, text in (("untestable", "could not be tested"),
                            ("different", "failed in a different way")):
            if count := between.count(state):
                self.doubt(f"{count} commit(s) between the last passing and the reported one {text}; "
                           "the break may have started there.")
        if unseen := self.unrecorded_changes(good, bad):
            names = ", ".join(unseen[:5]) + (f" and {len(unseen) - 5} more" if len(unseen) > 5 else "")
            self.doubt(f"The commit also changes files that were not recorded: {names}.")
        if not self.head_started:
            report.notes.append("The test fails before it starts, while its modules are imported. "
                                "That part is not recorded, so read the diff and the failure.")
        if len(self.repo.parents(bad)) > 1:
            report.notes.append("The reported commit is a merge, and its branch alone does not explain "
                                "the failure. Both sides together may cause it.")
        for side, trace in (("good", good_trace), ("bad", bad_trace)):
            report.notes += [f"{side} run: {w}" for w in trace.warnings]


    def unrecorded_changes(self, good: str, bad: str) -> list[str]:
        """Changed files that could matter but do not appear in the recordings,
        such as data files and modules that only define constants."""
        seen = {*self.report.good_trace.sources, *self.report.bad_trace.sources, self.runner.test_file}

        def matters(name: str) -> bool:
            path = PurePosixPath(name)
            return not (name in seen or path.suffix in (".md", ".rst") or path.parts[0] in ("docs", ".github")
                        or path.match("test_*.py") or path.match("*_test.py"))

        return [name for name in self.repo.changed_files(good, bad) if matters(name)]

    def doubt(self, text: str, lower: bool = True) -> None:
        self.report.notes.append(text)
        if lower:
            self.report.comparison.reasons.append(text)
            if self.report.comparison.confidence == "high":
                self.report.comparison.confidence = "medium"


def _message(trace: Trace) -> str:
    failure = trace.failure
    return f"{failure.type}: {failure.message.strip().splitlines()[0]}" if failure and failure.message.strip() else trace.outcome


_DIGEST = re.compile(r"<masked#[0-9a-f]+>")


def _hide_digests(report: Report) -> None:
    """They were only needed to notice that two masked values differ."""
    def plain(text: str | None) -> str | None:
        return text and _DIGEST.sub("<masked>", text)

    for trace in (report.good_trace, report.bad_trace):
        for event in trace.events:
            if any("<masked#" in v for v in event.vars.values()):
                event.vars = {k: plain(v) for k, v in event.vars.items()}
    comparison = report.comparison
    comparison.reasons = [plain(r) for r in comparison.reasons]
    for item in filter(None, [comparison.first, *comparison.others]):
        differ = item.good_value != item.bad_value
        item.good_value, item.bad_value = plain(item.good_value), plain(item.bad_value)
        if differ and item.good_value is not None and item.good_value == item.bad_value:
            item.bad_value += " (a different masked value)"


def _describe(trace: Trace) -> str:
    return f"{trace.outcome} ({trace.failure.type})" if trace.failure else trace.outcome
