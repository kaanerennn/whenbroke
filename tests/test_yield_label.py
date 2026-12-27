from whenbroke.model import Commit, Comparison, Divergence, Report
from whenbroke.report_html import render as html
from whenbroke.report_md import render as md


def test_yielded_values_are_named_in_words():
    first = Divergence("value", None, None, "a.py", 3, "a.py", 3, "pages", "<yield>", "1", "2")
    commit = Commit("a" * 40, "Change paging", "Test", "2026-01-01T00:00:00+00:00")
    report = Report("found", "test_a.py::test_a", commit, commit, Comparison(first, confidence="high"))
    assert "yields" in md(report) and "yielded value of pages" in md(report)
    assert "yielded value of" in html(report)
