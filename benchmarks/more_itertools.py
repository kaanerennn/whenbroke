"""Repeat the more-itertools result in the README.

    git clone https://github.com/more-itertools/more-itertools
    python benchmarks/more_itertools.py path/to/that/clone [CULPRIT ...]

This runs old versions of that project on your machine. It adds a few loose
commits to the clone, so use a fresh one. About ten minutes for all cases.
"""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

# (a revision where the test fails, revision to take the test from, test, culprit)
CASES = [
    ("c834d6e4a0c4", "a49d0c5", "tests/test_more.py::LastTests::test_reversed_is_none", "eb8e6a0eedbc"),
    ("b42d339405ce", "a49d0c5", "tests/test_more.py::DistinctPermutationsTests::test_unhashable", "d2803f5b49de"),
    ("4ebeea3e5693", "a49d0c5", "tests/test_more.py::OneTests::test_too_long_does_not_evaluate_repr", "e0ee0c0f456b"),
    ("08dca284ba54", "a49d0c5", "tests/test_more.py::NumericRangeTests::test_eq_above_maxsize", "069b30002a98"),
    ("2fcba76555fe", "a49d0c5", "tests/test_more.py::SequenceViewTests::test_slicing_basic", "9b2f58433371"),
    ("790bb0bb2c03", "a49d0c5", "tests/test_more.py::IchunkedTests::test_zero_nonempty", "3f43b98e8704"),
    ("aa8c48008605", "a49d0c5", "tests/test_more.py::ProductIndexTests::test_iterator_input", "4332c7e59aa6"),
    ("9ed3dbb0ae52", "a49d0c5", "tests/test_more.py::ZipBroadcastTests::test_single_use_iterable", "395bdfc00db8"),
    ("b0aa91e^", "b0aa91e", "tests/test_recipes.py::RandomProductTests::test_list_with_repeat", "baa6fc149cf9"),
]


def git(repo, *args, **env):
    proc = subprocess.run(["git", *args], cwd=repo, env={**os.environ, **env}, check=True, capture_output=True)
    return proc.stdout.decode().strip()


def with_test(repo, bad, source, file, tmp):
    """A commit on top of `bad` that only adds the newer test file."""
    env = {"GIT_INDEX_FILE": str(Path(tmp) / "index")}
    for role in ("AUTHOR", "COMMITTER"):
        env |= {f"GIT_{role}_NAME": "Test", f"GIT_{role}_EMAIL": "test@example.invalid"}
    git(repo, "read-tree", bad, **env)
    blob = git(repo, "rev-parse", f"{source}:{file}")
    git(repo, "update-index", "--add", "--cacheinfo", f"100644,{blob},{file}", **env)
    parent = git(repo, "rev-parse", bad)
    return git(repo, "commit-tree", git(repo, "write-tree", **env), "-p", parent, "-m", "Add the test", **env)


def main(repo, wanted):
    cases = [c for c in CASES if not wanted or c[3].startswith(tuple(wanted))]
    right = 0
    for bad, source, test, culprit in cases:
        with tempfile.TemporaryDirectory() as tmp:
            broken = with_test(repo, bad, source, test.partition("::")[0], tmp)
            out = Path(tmp) / "report.json"
            subprocess.run([sys.executable, "-m", "whenbroke.cli", test, "--bad", broken, "--json", str(out)],
                           cwd=repo, capture_output=True)
            report = json.loads(out.read_text(encoding="utf-8"))
        named = (report["bad"] or {}).get("sha", "")
        right += named.startswith(culprit)
        print("ok   " if named.startswith(culprit) else "WRONG", culprit, named[:12] or report["status"], test, flush=True)
    print(f"{right}/{len(cases)} commits right")


if __name__ == "__main__":
    main(Path(sys.argv[1]).resolve(), sys.argv[2:])
