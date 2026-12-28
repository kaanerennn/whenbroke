# whenbroke

**Your test broke. See which commit did it, and the first value that went wrong.**

`git bisect` tells you *which commit* broke a test. You still have to work out
*why*. whenbroke finds the commit, runs the test on both sides of it, and shows
the first place where the two runs differ.

```console
$ whenbroke tests/test_cart.py::test_total --html report.html

Since e0aac32e, rate returns 0 instead of 10 at cart.py:2.
  first failing  e0aac32e  Normalise discount codes
  last passing   8bcaf249  Note 3

First observed difference: return value of rate
  good  10
        cart.py:2  return {"VIP": 10}.get(code, 0)
  bad   0
        cart.py:2  return {"vip": 10}.get(code, 0)
```

The HTML report is one offline file. Step through both runs side by side, with
source, local variables and call stack at every step.

![The report: both versions of the code side by side, with a timeline that marks where the runs split](docs/report.jpg)

## Quick start

You need Python 3.12 or newer and git. Install whenbroke into the environment
your tests run in:

```
pip install git+https://github.com/kaanerennn/whenbroke
```

Then run it in your project after a failed pytest run. It looks at the first
test that failed, or at the one you name:

```
whenbroke
whenbroke tests/test_cart.py::test_total
whenbroke tests/test_cart.py::test_total --good v1.4 --html report.html
```

**Nothing has to be committed.** Uncommitted changes are searched first, as if
they were the newest commit. So you can write a new test for an old bug and ask
right away which commit introduced it. Use `--bad HEAD` to leave them out.

Extra pytest options go after `--`. Your checkout and your git repository are
not changed: every version is tested in a temporary git worktree.

> Old commits are executed on your machine. Only run whenbroke on code you trust.

## In GitHub Actions

Run it after a failed test step. It explains the failures in the job summary
and attaches the HTML reports. See [whenbroke.yml](examples/github/whenbroke.yml).

Pull request comments are opt-in, because they contain values from your test
run: [whenbroke-comment.yml](examples/github/whenbroke-comment.yml). Two details
matter there: `fetch-depth: 0`, and checking out the pull request's head commit
rather than GitHub's temporary merge commit.

## How it works

1. Runs the test twice to confirm that it fails the same way each time.
2. Steps back 1, 2, 4, 8... commits to one where it passes, then bisects. Only
   the *same* failure counts. Commits that break in another way are set aside.
   If a merge is to blame, it continues on the merged branch.
3. Records the test on both sides with `sys.monitoring`: calls, lines, returns,
   exceptions and changed local variables. The good side is recorded twice, to
   learn which values are random.
4. Aligns the two runs by call tree and by mapping lines between the versions,
   then reports the earliest difference that is not noise or pure refactoring.

If the results are not consistent, it says the test is flaky and blames nobody.
[DESIGN.md](DESIGN.md) has the details.

## How accurate is it?

**On a real project.** We ran today's tests of
[more-itertools](https://github.com/more-itertools/more-itertools) against its
history since 2019 and picked every commit that broke one of the fast tests:
eight, plus one more from its list of bug fixes. Some had gone unnoticed for
hundreds of commits.

- whenbroke named the commit that broke the test in **9 of 9**. A separate script
  without whenbroke confirmed that the test fails there and passes just before.
- By our own reading, the reported line explains the bug in 7 of 9. The
  confidence was "medium" every time.
- In 25 other bugs the code had never worked. whenbroke blamed no commit and
  said how far back the failure goes.
- The first attempt was worse: it missed one regression and called three failing
  tests passing, because they used subtests. Both are fixed and tested.

For example, it traced [`last()` failing when `__reversed__` is
`None`](https://github.com/more-itertools/more-itertools/commit/cca3294) back
through 313 commits and a merge to
[one changed condition](https://github.com/more-itertools/more-itertools/commit/eb8e6a0e).
This is one project, so expect different numbers on yours.
[This script](benchmarks/more_itertools.py) repeats the nine cases.

**On made-up projects** with a known answer:

| | Right commit | Exact line of the bug |
|---|---|---|
| [30 regressions](tests/corpus/cases.py), mostly one bug per commit | 30 | 27 |
| 13 commits built to be hard: the bug is mixed with harmless edits | 12 | 7 |

In the first set, the three misses name the first line where the effect shows.
Two of those reports also list the exact line, as an edited line that ran.
So trust the commit, and read the line as a strong hint when a commit changes
many things. Reports then say "medium" and list the other edited lines. The set
also has four cases without a culprit, such as flaky tests; none got a commit
blamed. Finding an answer took about 14 seconds in these tiny projects and
20 to 80 seconds in more-itertools, nearly all of it spent starting pytest.

## Limits

- **The first difference is not always the mistake.** Every report has a
  confidence level with reasons. Even "high" can be wrong.
- **Recording is slow for tests that run many lines of your own code**: about
  130 to 940 times slower in our microbenchmarks, and about 5% for code that is
  mostly library calls. It is only on for three runs, and stops after 100,000
  steps or 30 seconds. Searching for the commit runs at normal speed.
- **Dependencies are not reinstalled per commit.** Everything runs in your
  current environment. Install your project in editable mode.
- **Commits are tested in a clean checkout**, without git-ignored files or
  submodules. Untracked files over 5 MB are left out too.
- **Flaky tests** can still slip through; no fixed number of reruns catches all.
- Tests that hang cannot be searched. Import-time
  code, other threads, subprocesses and the inside of C extension objects, such
  as pandas data, are not recorded.

## Privacy

whenbroke has no telemetry. The only network code is the opt-in pull request
comment. Values that look like secrets are masked, but that is guesswork, so
treat reports like logs: check them before you share them.

## Similar tools

[forkpoint](https://github.com/rishikaray20/forkpoint) and
[TraceLens](https://github.com/tld09/TraceLens) also compare two Python runs, and
are a better fit when you already have two scripts, inputs or commits to compare.
whenbroke starts from a failing pytest test and finds the commit itself.

## Development

```
pip install -e .
python -m pytest
python benchmarks/accuracy.py
```

MIT license.
