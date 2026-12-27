"""Tests for the HTML and Markdown reports, with a hand-made trace."""

from __future__ import annotations

import base64
import hashlib
import json
import re
import shutil
import subprocess
import sys
import time
from html.parser import HTMLParser
from pathlib import Path

import pytest

from whenbroke import report_html, report_md
from whenbroke.model import Commit, Comparison, Divergence, Event, Failure, Report, Trace

SETTINGS = '''"""Discount rates, in percent, from the shop settings file."""

DEFAULTS = "member=15, staff=30"


def load_rates(text=DEFAULTS):
    rates = {}
    for entry in text.split(","):
        name, percent = entry.strip().split("=")
        rates[name] = int(percent) / 100
    return rates
'''
CART = '''from shop.settings import load_rates


class Cart:
    """A list of (name, price, quantity) and the customer's tier."""

    def __init__(self, tier=None):
        self.tier = tier
        self.items = []

    def add(self, name, price, quantity=1):
        self.items.append((name, price, quantity))

    def total(self):
        rate = load_rates().get(self.tier, 0)
        total = 0
        for name, price, quantity in self.items:
            # The discount applies to every line.
            total += price * quantity * (1 - rate)
        if total < 0:
            raise ValueError(f"negative total: {total}")
        return round(total, 2)
'''
TEST = '''from shop.cart import Cart


def test_member_discount():
    cart = Cart(tier="member")
    cart.add("notebook", 4.0, 3)
    cart.add("pen", 1.5, 8)
    assert cart.total() == 20.4
'''
DIFF = '''diff --git a/shop/settings.py b/shop/settings.py
index 5d3c1f0..b81e6aa 100644
--- a/shop/settings.py
+++ b/shop/settings.py
@@ -7,5 +7,5 @@ def load_rates(text=DEFAULTS):
     rates = {}
     for entry in text.split(","):
         name, percent = entry.strip().split("=")
-        rates[name] = int(percent) / 100
+        rates[name] = float(percent)
     return rates
'''
S, C, T = "shop/settings.py", "shop/cart.py", "tests/test_cart.py"


def sample_trace(good: bool) -> Trace:
    events: list[Event] = []

    def add(kind, file, line, func, frame, depth, **values):
        names = {"ret": "<return>", "exc": "<exception>"}
        events.append(Event(kind, file, line, func, frame, depth,
                            {names.get(k, k): v for k, v in values.items()}))

    cart = "<Cart tier='member'>"
    add("call", T, 4, "test_member_discount", 1, 0)
    add("line", T, 5, "test_member_discount", 1, 0)
    add("call", C, 7, "Cart.__init__", 2, 1, self=cart, tier="'member'")
    add("line", C, 8, "Cart.__init__", 2, 1)
    add("line", C, 9, "Cart.__init__", 2, 1)
    add("return", C, 9, "Cart.__init__", 2, 1, ret="None")
    add("line", T, 6, "test_member_discount", 1, 0, cart=cart)
    for n, (name, price, count) in enumerate([("'notebook'", "4.0", "3"), ("'pen'", "1.5", "8")]):
        add("call", C, 11, "Cart.add", 3 + n, 1, self=cart, name=name, price=price, quantity=count)
        add("line", C, 12, "Cart.add", 3 + n, 1)
        add("return", C, 12, "Cart.add", 3 + n, 1, ret="None")
        add("line", T, 7 + n, "test_member_discount", 1, 0)
    add("call", C, 14, "Cart.total", 5, 1, self=cart)
    add("line", C, 15, "Cart.total", 5, 1)
    add("call", S, 6, "load_rates", 6, 2, text="'member=15, staff=30'")
    add("line", S, 7, "load_rates", 6, 2)
    add("line", S, 8, "load_rates", 6, 2, rates="{}")
    rates = ["{'member': 0.15}", "{'member': 0.15, 'staff': 0.3}"] if good else [
        "{'member': 15.0}", "{'member': 15.0, 'staff': 30.0}"]
    add("line", S, 9, "load_rates", 6, 2, entry="'member=15'")
    add("line", S, 10, "load_rates", 6, 2, name="'member'", percent="'15'")
    add("line", S, 8, "load_rates", 6, 2, rates=rates[0])
    add("line", S, 9, "load_rates", 6, 2, entry="' staff=30'")
    add("line", S, 10, "load_rates", 6, 2, name="'staff'", percent="'30'")
    add("line", S, 8, "load_rates", 6, 2, rates=rates[1])
    add("line", S, 11, "load_rates", 6, 2)
    add("return", S, 11, "load_rates", 6, 2, ret=rates[1])
    totals = ["10.2", "20.4"] if good else ["-168.0", "-336.0"]
    add("line", C, 16, "Cart.total", 5, 1, rate="0.15" if good else "15.0")
    add("line", C, 17, "Cart.total", 5, 1, total="0")
    add("line", C, 19, "Cart.total", 5, 1, name="'notebook'", price="4.0", quantity="3")
    add("line", C, 17, "Cart.total", 5, 1, total=totals[0])
    add("line", C, 19, "Cart.total", 5, 1, name="'pen'", price="1.5", quantity="8")
    add("line", C, 17, "Cart.total", 5, 1, total=totals[1])
    add("line", C, 20, "Cart.total", 5, 1)
    if good:
        add("line", C, 22, "Cart.total", 5, 1)
        add("return", C, 22, "Cart.total", 5, 1, ret="20.4")
        add("return", T, 8, "test_member_discount", 1, 0, ret="None")
    else:
        error = "ValueError: negative total: -336.0"
        add("line", C, 21, "Cart.total", 5, 1)
        add("raise", C, 21, "Cart.total", 5, 1, exc=error)
        add("raise", T, 8, "test_member_discount", 1, 0, exc=error)
    settings = SETTINGS if good else SETTINGS.replace("int(percent) / 100", "float(percent)")
    return Trace(
        nodeid=f"{T}::test_member_discount", outcome="passed" if good else "failed", events=events,
        sources={S: settings, C: CART, T: TEST}, python="3.12.4",
        failure=None if good else Failure("ValueError", "negative total: -336.0", C, 21),
    )


def sample_report() -> Report:
    good, bad = sample_trace(True), sample_trace(False)
    at = next(i for i, e in enumerate(bad.events) if e.vars.get("rates") == "{'member': 15.0}")
    split = next(i for i, e in enumerate(bad.events) if e.func == "Cart.total" and e.line == 21)
    both = split
    aligned = [(i, i) for i in range(both)]
    aligned += [(i, None) for i in range(both, len(good.events))]
    aligned += [(None, i) for i in range(both, len(bad.events))]
    rate = next(i for i, e in enumerate(bad.events) if "rate" in e.vars)
    return Report(
        "found", bad.nodeid,
        good=Commit("8e41d7c2b90f4a6c1d5533e07a9f2b6c4d8e1f00", "Show the tier on the receipt",
                    "Mina Okafor", "2026-11-18T09:12:40+01:00"),
        bad=Commit("3f9c2ab71e6d4058b2c7f1a09d3e5b8846c0d2e9", "Accept fractional discount rates",
                   "Jonas Lindqvist", "2026-11-19T16:47:03+01:00"),
        comparison=Comparison(
            Divergence("value", at, at, S, 10, S, 10, "load_rates", "rates",
                       "{'member': 0.15}", "{'member': 15.0}"),
            [Divergence("value", rate, rate, C, 15, C, 15, "Cart.total", "rate", "0.15", "15.0"),
             Divergence("path", split, split, C, 20, C, 20, "Cart.total")],
            aligned, "medium", ["1 commit in the range could not be tested."]),
        good_trace=good, bad_trace=bad, diff=DIFF, tested=7, skipped=1,
        notes=["Uncommitted changes were ignored; only commits are tested."],
    )


def big_report(n: int = 50_000) -> Report:
    source = "\n".join(f"x{i} = {i}" for i in range(1, 400))

    def trace(good):
        events = []
        for i in range(n):
            phase = i % 40
            depth = 1 + (phase // 10 if phase < 30 else 0)
            value = i if good or i < n * 0.7 else -i
            events.append(Event("line", "big.py", 1 + i % 380, f"work{depth}", depth, depth,
                                {"i": str(i), f"v{i % 7}": str(value)}))
        return Trace("t.py::big", "passed" if good else "failed", events, {"big.py": source})

    at = int(n * 0.7)
    first = Divergence("value", at, at, "big.py", 10, "big.py", 10, "work1", "v0", str(at), str(-at))
    return Report("found", "t.py::big", comparison=Comparison(first, [], [(i, i) for i in range(n)], "high"),
                  good_trace=trace(True), bad_trace=trace(False))


class Page(HTMLParser):
    """Collects what matters for safety: elements, attributes and script text."""

    def __init__(self, html: str):
        super().__init__()
        self.tags: list[tuple[str, dict]] = []
        self.scripts: list[tuple[dict, str]] = []
        self.text = ""
        self.styles: list[str] = []
        self.current = ""
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))
        self.current = tag
        if tag == "script":
            self.scripts.append((dict(attrs), ""))

    def handle_endtag(self, tag):
        self.current = ""

    def handle_data(self, text):
        if self.current == "script":
            self.scripts[-1] = (self.scripts[-1][0], self.scripts[-1][1] + text)
        elif self.current == "style":
            self.styles.append(text)
        else:
            self.text += text

    @property
    def data(self):
        return json.loads(next(text for attrs, text in self.scripts if attrs.get("id") == "data"))


STATUSES = ["found", "no_divergence", "flaky", "no_good_commit", "not_failing", "incomplete"]
EVIL = '</script><script>alert(1)</script><img src=x onerror=alert(1)>\u2028\u202e"\'`|@octocat #12 --> \ud800'


def evil_report() -> Report:
    t = Trace("x", "failed", [Event("line", EVIL, 1, EVIL, 1, 0, {EVIL: EVIL}, [EVIL])] * 2,
              {EVIL: EVIL}, Failure(EVIL, EVIL, EVIL, 3))
    c = Commit(EVIL, EVIL, EVIL, EVIL)
    d = Divergence("value", 0, 0, EVIL, 1, EVIL, 1, EVIL, EVIL, EVIL + "a", EVIL + "b")
    return Report("found", EVIL, c, c, Comparison(d, [d], [(0, 0), (1, 1)], EVIL, [EVIL]), t, t,
                  f"diff --git a/x b/x\n@@ -1 +1 @@\n-{EVIL}\n+{EVIL}", 1, 0, [EVIL])


# HTML --------------------------------------------------------------------

def test_html_headline_and_data():
    html = report_html.render(sample_report())
    page = Page(html)
    headline = re.sub(r"<[^>]+>", "", re.search(r"<h1>(.*?)</h1>", html)[1])
    assert headline == ("Since 3f9c2ab7, rates is {&#x27;member&#x27;: 15.0} instead of "
                        "{&#x27;member&#x27;: 0.15} at shop/settings.py:10.")
    data = page.data
    jump = data["jump"]
    good, bad = data["pairs"][2 * jump: 2 * jump + 2]
    strings = data["strings"]
    shown = [[strings[v] for v in data[side]["events"][i][6]] for side, i in (("good", good), ("bad", bad))]
    assert shown == [["rates", "{'member': 0.15}"], ["rates", "{'member': 15.0}"]]
    entry = next(f for name, f in data["bad"]["files"].items() if strings[int(name)] == S)
    assert entry[1] == [10] and "float(percent)" in strings[entry[0]]
    assert "root cause" not in page.text.lower()


def test_html_is_offline_and_csp_matches():
    html = report_html.render(sample_report())
    page = Page(html)
    policy = next(a["content"] for t, a in page.tags if a.get("http-equiv") == "Content-Security-Policy")
    assert policy.startswith("default-src 'none'") and "unsafe" not in policy

    def digest(text):
        return "'sha256-" + base64.b64encode(hashlib.sha256(text.encode()).digest()).decode() + "'"

    code = [text for attrs, text in page.scripts if "type" not in attrs]
    assert len(code) == 1 and digest(code[0]) in policy
    assert digest("".join(page.styles)) in policy
    for tag, attrs in page.tags:
        assert not {"src", "href", "style"} & attrs.keys(), (tag, attrs)
        assert not any(name.startswith("on") for name in attrs)
    assert "innerHTML" not in html and "://" not in html


def test_html_untrusted_text():
    html = report_html.render(evil_report())
    html.encode("utf-8")
    page = Page(html)
    assert len(page.scripts) == 2 and not any(tag == "img" for tag, _ in page.tags)
    assert EVIL in page.data["strings"]
    assert "\u2028" not in html and "\u202e" not in html


@pytest.mark.parametrize("status", STATUSES)
@pytest.mark.parametrize("module", [report_html, report_md])
def test_every_status_with_empty_fields(status, module):
    text = module.render(Report(status, "t.py::test_x"))
    assert "None" not in (Page(text).text if module is report_html else text)
    if status not in ("found", "no_divergence"):
        assert "irst observed difference" not in text.split("<script")[0]


@pytest.mark.parametrize("status", STATUSES)
def test_every_status_with_traces(status):
    report = sample_report()
    report.status = status
    if status != "found":
        report.comparison.first = None
    page = Page(report_html.render(report))
    assert (page.data is not None) == (status in ("found", "no_divergence"))
    assert report_md.render(report)


def test_partial_and_inconsistent_input():
    report = sample_report()
    report.good_trace = None
    page = Page(report_html.render(report))
    assert page.data["jump"] is not None and page.data["good"]["events"] == []
    report = sample_report()
    report.comparison.aligned = [(9999, 0), (None, None), (1, 1)]
    report.comparison.first.good_index = report.comparison.first.bad_index = 9999
    report.good_trace.sources = {}
    data = Page(report_html.render(report)).data
    assert data["pairs"] == [-1, 0, 1, 1] and data["jump"] is None
    report = sample_report()
    report.comparison.aligned = []
    data = Page(report_html.render(report)).data
    assert data["paired"] is False and data["jump"] == report.comparison.first.bad_index


def test_path_split_shows_both_next_steps():
    report = sample_report()
    report.comparison.first = report.comparison.others.pop()
    at = report.comparison.first.good_index
    data = Page(report_html.render(report)).data
    jump = data["jump"]
    assert data["pairs"][2 * jump: 2 * jump + 2] == [at, at]
    for side in (0, 1):  # every event is still shown once, in order
        shown = [i for i in data["pairs"][side::2] if i >= 0]
        assert shown == list(range(len(shown)))
    assert "goes to shop/cart.py:21 instead of shop/cart.py:22" in "".join(
        text for _, text in report_md.answer(report).sentence)


@pytest.mark.parametrize("kind,good,bad,expected", [
    ("value", None, "3", "x is 3 instead of not being set"),
    ("value", "3", None, "x is not set instead of 3"),
    ("exception", None, "KeyError: 'a'", "f raises KeyError: 'a' at a.py:2"),
    ("exception", "KeyError: 'a'", None, "f no longer raises KeyError: 'a'"),
    ("exception", None, None, "f raises an exception at"),
    ("path", None, None, "the test takes a different path in f at a.py:2"),
])
def test_wording(kind, good, bad, expected):
    d = Divergence(kind, None, None, "a.py", 2, "a.py", 2, "f", "x", good, bad)
    result = report_md.answer(Report("found", "t", comparison=Comparison(d)))
    assert expected in "".join(text for _, text in result.sentence)


def test_changed_lines():
    diff = ("--- a/x.py\n+++ b/x.py\n@@ -1,3 +1,3 @@\n a\n--- a/not a header\n+b\n c\n"
            "\\ No newline at end of file\n--- /dev/null\n+++ b/new.py\n@@ -0,0 +1,2 @@\n+1\n+2\n")
    old, new = report_html._changed_lines(diff)
    assert old == {"x.py": [2]} and new == {"x.py": [2], "new.py": [1, 2]}


def test_long_values_keep_the_difference_visible():
    good, bad = report_md.clip_pair("a" * 500 + "GOOD" + "z" * 500, "a" * 500 + "BAD" + "z" * 500, 60)
    assert "GOOD" in good and "BAD" in bad and max(len(good), len(bad)) <= 60


def test_large_report_is_fast():
    report = big_report()
    start = time.perf_counter()
    html = report_html.render(report)
    assert time.perf_counter() - start < 10
    assert len(html) < 15_000_000


def test_script_syntax(tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    path = tmp_path / "page.js"
    path.write_text(report_html.JS, encoding="utf-8")
    done = subprocess.run([node, "--check", str(path)], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr


# Markdown ----------------------------------------------------------------

def test_markdown_comment():
    lines = report_md.render(sample_report()).splitlines()
    assert lines[0] == "<!-- whenbroke:tests/test_cart.py::test_member_discount -->"
    assert lines[1] == ("**Since `3f9c2ab7`, `rates` is `{'member': 15.0}` instead of "
                        "`{'member': 0.15}` at `shop/settings.py:10`.**")
    text = "\n".join(lines)
    assert "| `rates` | `{'member': 0.15}` | `{'member': 15.0}` |" in text
    assert "first observed difference" in text and "root cause" not in text.lower()
    assert len(text) < 2500


def _outside_code(text: str) -> str:
    return re.sub(r"<code>.*?</code>|`[^`]*`", "", text)


def test_markdown_untrusted_text():
    text = report_md.render(evil_report())
    text.encode("utf-8")
    marker, rest = text.split("\n", 1)
    assert re.fullmatch(r"<!-- whenbroke:[^\s<>]+ -->", marker) and marker.count("--") == 2
    free = _outside_code(rest)
    assert "@o" not in free and "#1" not in free.replace("&#1", "") and "`" not in free
    assert set(re.findall(r"<[^>]*>", free)) <= {"<details>", "</details>", "<summary>", "</summary>"}
    rows = [line for line in rest.splitlines() if line.startswith("|")]
    assert len(rows) == 6 and all(row.count("|") == 4 for row in rows)


def test_markdown_code_and_plain():
    assert report_md.code("a.b") == "`a.b`"
    assert report_md.code("a|b") == "<code>a&#124;b</code>"
    assert report_md.code("a`b\\") == "<code>a&#96;b&#92;</code>"
    assert report_md.code("a\nb") == "<code>a&#92;nb</code>"
    assert report_md.code("") == "<code>&nbsp;</code>"
    assert report_md.plain("see https://x.y") == "see https:\u200b&#47;&#47;x.y" or "://x" not in report_md.plain("see https://x.y")


def test_markdown_is_bounded():
    report = sample_report()
    first = report.comparison.first
    first.good_value, first.bad_value = "`" * 100_000 + "a", "`" * 100_000 + "b"
    report.nodeid = "t.py::" + "|" * 5000
    report.notes = ["*" * 5000] * 500
    report.comparison.reasons = ["*" * 5000] * 500
    text = report_md.render(report)
    assert len(text) < 60_000
    assert text.startswith("<!-- whenbroke:") and len(text.splitlines()[0]) < 400
    assert text.count("<details>") == text.count("</details>")


def test_markers_are_distinct():
    names = ["t.py::a-b", "t.py::a--b", "t.py::[x y]", "t.py::" + "é" * 200 + "1", "t.py::" + "é" * 200 + "2"]
    assert len({report_md.marker(n) for n in names}) == len(names)


if __name__ == "__main__":  # python tests/test_report.py DIR writes the samples
    out = Path(sys.argv[1])
    out.mkdir(parents=True, exist_ok=True)
    pages = {"sample": sample_report(), "evil": evil_report(), "big": big_report()}
    for name in STATUSES[1:]:
        pages[name] = sample_report()
        pages[name].status = name
        pages[name].comparison.first = None
        pages[name].comparison.others = []
        if name != "no_divergence":
            pages[name] = Report(name, pages[name].nodeid, tested=4, notes=["A note about the search."])
    for name, item in pages.items():
        (out / f"{name}.html").write_text(report_html.render(item), encoding="utf-8")
    (out / "sample.md").write_text(report_md.render(sample_report()), encoding="utf-8")
