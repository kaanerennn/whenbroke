# whenbroke design

A pytest test fails. whenbroke finds the first commit where it fails, records
the test at the last passing and first failing commit, and reports the first
value or branch that differs. Output: terminal, one offline HTML file, and a
Markdown pull request comment.

## Principles
- Never overclaim. "First observed difference" is not "root cause". If a result
  is uncertain (flaky, truncated, skipped commits), say so in the output.
- Runtime dependencies: pytest and the standard library only. Python 3.12+.
- Must work on Windows, Linux and macOS. Always pass encoding="utf-8".
- A merge that broke the test is searched too, along the branch it brought in.
- Never touch the user's checkout. Work happens in temporary git worktrees.
- Traces contain program values. Nothing is uploaded; likely secrets are masked.
- Recorded text is untrusted: escape it in HTML and Markdown.

## Modules and owners
| Module | Owner | Public API |
|---|---|---|
| model.py | lead | dataclasses; change only through the lead |
| recorder.py, plugin.py | recorder | `python -m pytest -p whenbroke.plugin --whenbroke-record NODEID --whenbroke-out FILE --whenbroke-root DIR [--whenbroke-max-events N] NODEID` writes a Trace |
| compare.py | compare | `compare(good, bad, control=None) -> Comparison`; control is a second good recording |
| report_html.py, report_md.py, action.yml, comment.py | report | `render(report: Report) -> str` in both report modules |
| gitops.py, isolation.py, runner.py, search.py, lastfailed.py, cli.py | lead | `whenbroke [NODEID] [--good REV] [--bad REV] [--html FILE] [--md FILE] [--json FILE]` |
| tests/corpus, tests/test_e2e.py, benchmarks/ | quality | real miniature git histories with known answers |

Each owner also writes `tests/test_<module>.py`.

## Flow
1. Without --bad, a checkout with changes is searched as one more commit on top
   of HEAD. Its index and objects live in a temporary directory that git reads
   through GIT_OBJECT_DIRECTORY, so nothing is written to the user's repository.
   If the test passes there, HEAD is checked instead. The Action uses --bad HEAD,
   because CI jobs leave files behind.
   Confirm the test fails, running it twice. Mixed results mean "flaky".
2. Find a passing ancestor: --good, or step back 1, 2, 4, 8... commits.
3. Bisect in a temporary worktree. The test file from --bad is overlaid on each
   older commit, so a test newer than the bug still works. Untestable commits
   are skipped and counted.
4. Record both boundary commits and check the outcomes match the search.
5. compare(), then render.

## CLI exit codes
0: an answer was found. 1: no answer (flaky, no good commit...). 2: usage error.
