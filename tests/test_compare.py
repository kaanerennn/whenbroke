"""Tests for compare(), run on real executions of before/after snippets."""

from __future__ import annotations

import os
import random
import sys
import textwrap
import time
import types

import pytest

from whenbroke.compare import MAX_OTHERS, _match, compare
from whenbroke.model import Event, Failure, Trace

TEST = "test_app.py"
pytestmark = pytest.mark.filterwarnings("ignore:coroutine .* was never awaited:RuntimeWarning")


def record(files: dict[str, str] | str, test: str = "", limit: int = 10**9) -> Trace:
    """A tiny recorder that follows the contract documented in model.py."""
    if isinstance(files, str):
        files = {"app.py": files}
    files = {f: textwrap.dedent(t).lstrip("\n") for f, t in files.items()}
    if test:
        names = [f[:-3] for f in files]
        imports = "".join(f"from {n} import *\n" for n in names)
        files[TEST] = imports + "def test_it():\n" + textwrap.indent(textwrap.dedent(test).strip(), "    ") + "\n"
    events: list[Event] = []
    ids: dict[object, int] = {}
    seen: dict[int, dict[str, str]] = {}
    truncated = False

    def show(value: object) -> str:
        try:
            return repr(value)[:300]
        except Exception as exc:
            return f"<unprintable {type(exc).__name__}>"

    def emit(kind: str, frame, extra: dict[str, str] | None = None) -> None:
        nonlocal truncated
        if len(events) >= limit:
            truncated = True
            return
        ident = ids.setdefault(frame, len(ids))
        depth, up = 0, frame.f_back
        while up is not None:
            depth += up.f_code.co_filename in files
            up = up.f_back
        now = {k: show(v) for k, v in frame.f_locals.items() if not k.startswith(".")}
        old = seen.get(ident, {})
        if kind == "call" and ident not in seen:  # arguments only, no closure variables
            code = frame.f_code
            count = code.co_argcount + code.co_kwonlyargcount + bool(code.co_flags & 4) + bool(code.co_flags & 8)
            now = {k: v for k, v in now.items() if k in code.co_varnames[:count]}
        changed = {k: v for k, v in now.items() if old.get(k) != v}
        seen[ident] = now
        code = frame.f_code
        events.append(
            Event(kind, code.co_filename, frame.f_lineno, code.co_qualname, ident, depth,
                  {**changed, **(extra or {})}, [k for k in old if k not in now])
        )

    def tracer(frame, what, arg):
        if frame.f_code.co_filename not in files:
            return None
        if what == "call":
            emit("call", frame)
        elif what == "line":
            emit("line", frame)
        elif what == "return":
            emit("return", frame, {"<return>": show(arg)})
        elif what == "exception":
            emit("raise", frame, {"<exception>": f"{arg[0].__name__}: {arg[1]}"})
        return tracer

    failure = None
    try:
        for file, text in files.items():
            module = types.ModuleType(file[:-3])
            sys.modules[file[:-3]] = module
            exec(compile(text, file, "exec"), module.__dict__)
        run = module.__dict__["test_it"]
        previous = sys.gettrace()
        sys.settrace(tracer)
        try:
            run()
        except Exception as exc:
            failure = Failure(type(exc).__name__, str(exc))
        finally:
            sys.settrace(previous)
    finally:
        for file in files:
            sys.modules.pop(file[:-3], None)
    return Trace(f"{TEST}::test_it", "failed" if failure else "passed", events, files, failure, truncated, "3.12.1")


def check_aligned(result, good: Trace, bad: Trace) -> None:
    assert [i for i, _ in result.aligned if i is not None] == list(range(len(good.events)))
    assert [j for _, j in result.aligned if j is not None] == list(range(len(bad.events)))


def run(good_code, bad_code, test: str, fails: bool = True):
    good, bad = record(good_code, test), record(bad_code, test)
    assert good.outcome == "passed", good.failure
    assert bad.outcome == ("failed" if fails else "passed"), bad.failure
    result = compare(good, bad)
    check_aligned(result, good, bad)
    for d in [result.first, *result.others]:
        if d is not None:
            assert d.good_index is None or 0 <= d.good_index < len(good.events)
            assert d.bad_index is None or 0 <= d.bad_index < len(bad.events)
    assert len(result.others) <= MAX_OTHERS
    return result, good, bad


def line_text(trace: Trace, file: str | None, line: int | None) -> str | None:
    return None if line is None else trace.sources[file].splitlines()[line - 1].strip()


# name, good, bad, test, kind, variable, good causing line, bad causing line
SCENARIOS = [
    (
        "off_by_one",
        """
        def total(n):
            result = 0
            for i in range(1, n + 1):
                result += i
            return result
        """,
        """
        def total(n):
            result = 0
            for i in range(1, n):
                result += i
            return result
        """,
        "assert total(4) == 10",
        "path", None, "for i in range(1, n + 1):", "for i in range(1, n):",
    ),
    (
        "loop_start",
        """
        def total(n):
            result = 0
            for i in range(1, n):
                result += i * i
            return result
        """,
        """
        def total(n):
            result = 0
            for i in range(2, n):
                result += i * i
            return result
        """,
        "assert total(5) == 30",
        "value", "i", "for i in range(1, n):", "for i in range(2, n):",
    ),
    (
        "removed_copy",
        """
        def normalize(items):
            items = list(items)
            items.sort()
            return items

        def report(data):
            ordered = normalize(data)
            first = data[0]
            return first, ordered
        """,
        """
        def normalize(items):
            items.sort()
            return items

        def report(data):
            ordered = normalize(data)
            first = data[0]
            return first, ordered
        """,
        "assert report([3, 1, 2])[0] == 3",
        "value", "data", "ordered = normalize(data)", "ordered = normalize(data)",
    ),
    (
        "changed_default",
        """
        def price(amount, rate=0.1):
            return amount * (1 + rate)

        def cart(items):
            return sum(items) + price(10)
        """,
        """
        def price(amount, rate=0.2):
            return amount * (1 + rate)

        def cart(items):
            return sum(items) + price(10)
        """,
        "assert cart([1, 2]) == 14",
        "value", "rate", "def price(amount, rate=0.1):", "def price(amount, rate=0.2):",
    ),
    (
        "flipped_condition",
        """
        def ship(weight):
            cost = 5
            if weight > 10:
                cost = 20
            return cost
        """,
        """
        def ship(weight):
            cost = 5
            if weight >= 10:
                cost = 20
            return cost
        """,
        "assert ship(10) == 5",
        "path", None, "if weight > 10:", "if weight >= 10:",
    ),
    (
        "swapped_arguments",
        """
        def divide(top, bottom):
            return top / bottom

        def average(values):
            total = sum(values)
            count = len(values)
            return divide(total, count)
        """,
        """
        def divide(top, bottom):
            return top / bottom

        def average(values):
            total = sum(values)
            count = len(values)
            return divide(count, total)
        """,
        "assert average([2, 4, 6]) == 4",
        "value", "top", "return divide(total, count)", "return divide(count, total)",
    ),
    (
        "exception_type",
        """
        def find(table, key):
            if key not in table:
                raise KeyError(key)
            return table[key]

        def lookup(table, key):
            try:
                return find(table, key)
            except KeyError:
                return None
        """,
        """
        def find(table, key):
            if key not in table:
                raise ValueError(key)
            return table[key]

        def lookup(table, key):
            try:
                return find(table, key)
            except KeyError:
                return None
        """,
        "assert lookup({}, 'a') is None",
        "exception", None, "raise KeyError(key)", "raise ValueError(key)",
    ),
    (
        "new_exception",
        """
        def port(config):
            value = config.get("port")
            return value or 80
        """,
        """
        def port(config):
            value = config["port"]
            return value or 80
        """,
        "assert port({}) == 80",
        "exception", None, 'value = config.get("port")', 'value = config["port"]',
    ),
    (
        "dict_ordering",
        """
        def merge(defaults, extra):
            merged = {**defaults, **extra}
            return ",".join(merged)
        """,
        """
        def merge(defaults, extra):
            merged = {**extra, **defaults}
            return ",".join(merged)
        """,
        "assert merge({'a': 1}, {'b': 2}) == 'a,b'",
        "value", "merged", "merged = {**defaults, **extra}", "merged = {**extra, **defaults}",
    ),
    (
        "rounding",
        """
        def cents(price):
            scaled = price * 100
            return round(scaled)
        """,
        """
        def cents(price):
            scaled = price * 100
            return int(scaled)
        """,
        "assert cents(0.29) == 29",
        "value", "<return>", "return round(scaled)", "return int(scaled)",
    ),
    (
        "missing_return",
        """
        def clean(text):
            text = text.strip()
            return text.lower()

        def label(text):
            name = clean(text)
            return f"<{name}>"
        """,
        """
        def clean(text):
            text = text.strip()
            text.lower()

        def label(text):
            name = clean(text)
            return f"<{name}>"
        """,
        "assert label(' A ') == '<a>'",
        "value", "<return>", "return text.lower()", "text.lower()",
    ),
    (
        "missing_await",
        """
        import asyncio
        async def fetch():
            return 7
        async def main():
            value = await fetch()
            return str(value)
        """,
        """
        import asyncio
        async def fetch():
            return 7
        async def main():
            value = fetch()
            return str(value)
        """,
        "assert asyncio.run(main()) == '7'",
        "value", "value", "value = await fetch()", "value = fetch()",
    ),
    (
        "recursion",
        """
        def depth(tree):
            if not tree:
                return 0
            return 1 + max(depth(t) for t in tree)
        """,
        """
        def depth(tree):
            if not tree:
                return 1
            return 1 + max(depth(t) for t in tree)
        """,
        "assert depth([[[]], []]) == 2",
        "value", "<return>", "return 0", "return 1",
    ),
    (
        "recursion_base_case",
        """
        def fact(n):
            if n <= 1:
                return 1
            return n * fact(n - 1)
        """,
        """
        def fact(n):
            if n < 0:
                return 1
            return n * fact(n - 1)
        """,
        "assert fact(4) == 24",
        "path", None, "if n <= 1:", "if n < 0:",
    ),
    (
        "generator",
        """
        def chunks(items, size):
            for start in range(0, len(items), size):
                yield items[start:start + size]

        def lengths(items):
            out = []
            for chunk in chunks(items, 2):
                out.append(len(chunk))
            return out
        """,
        """
        def chunks(items, size):
            for start in range(0, len(items), size):
                yield items[start:size]

        def lengths(items):
            out = []
            for chunk in chunks(items, 2):
                out.append(len(chunk))
            return out
        """,
        "assert lengths([1, 2, 3, 4, 5]) == [2, 2, 1]",
        "value", "<return>", "yield items[start:start + size]", "yield items[start:size]",
    ),
    (
        "refactor_plus_bug",
        """
        def invoice(items, tax):
            subtotal = 0
            for price, qty in items:
                subtotal += price * qty
            total = subtotal * (1 + tax)
            return round(total, 2)
        """,
        """
        import logging

        def line_sum(items):
            # moved out of invoice
            subtotal = 0
            for price, qty in items:
                subtotal += price + qty
            return subtotal

        def invoice(items, tax):
            logging.debug("invoice %s", items)
            subtotal = line_sum(items)
            total = subtotal * (1 + tax)
            return round(total, 2)
        """,
        "assert invoice([(2, 3), (5, 2)], 0) == 16",
        "value", "subtotal", "subtotal += price * qty", "subtotal += price + qty",
    ),
    (
        "bug_in_helper_return",
        """
        def scale(values):
            top = max(values)
            out = [v / top for v in values]
            return out
        """,
        """
        def biggest(numbers):
            ordered = sorted(numbers)
            return ordered[0]

        def scale(values):
            top = biggest(values)
            out = [v / top for v in values]
            return out
        """,
        "assert scale([1, 2]) == [0.5, 1]",
        "value", "top", "top = max(values)", "return ordered[0]",
    ),
    (
        "renamed_function_and_local",
        """
        def calc(values):
            acc = 0
            for v in values:
                acc += v
            return acc / len(values)
        """,
        """
        def mean(values):
            total = 0
            for v in values:
                total += v
            return total // len(values)

        calc = mean
        """,
        "assert calc([1, 2]) == 1.5",
        "value", "<return>", "return acc / len(values)", "return total // len(values)",
    ),
    (
        "wrong_value_in_renamed_local",
        """
        def area(w, h):
            size = w * h
            return size > 10
        """,
        """
        def area(w, h):
            surface = w + h
            return surface > 10
        """,
        "assert area(4, 5)",
        "value", "surface", "size = w * h", "surface = w + h",
    ),
    (
        "removed_guard",
        """
        def ratio(a, b):
            if b == 0:
                return 0
            value = a / b
            return value
        """,
        """
        def ratio(a, b):
            value = a / b
            return value
        """,
        "assert ratio(1, 0) == 0",
        "path", None, "if b == 0:", "def ratio(a, b):",
    ),
    (
        "added_guard",
        """
        def names(users):
            out = []
            for user in users:
                out.append(user.title())
            return out
        """,
        """
        def names(users):
            out = []
            for user in users:
                if len(user) < 3:
                    continue
                out.append(user.title())
            return out
        """,
        "assert names(['bob', 'al', 'eve']) == ['Bob', 'Al', 'Eve']",
        "path", None, "for user in users:", "if len(user) < 3:",
    ),
    (
        "log_line_after_flipped_branch",
        """
        def pad(text):
            if len(text) < 3:
                text = text + "."
            size = len(text)
            return size
        """,
        """
        def pad(text):
            if len(text) < 2:
                text = text + "."
            print("padded")
            size = len(text)
            return size
        """,
        "assert pad('ab') == 3",
        "path", None, "if len(text) < 3:", "if len(text) < 2:",
    ),
    (
        "changed_constant",
        """
        LIMIT = 3
        def cut(text):
            short = text[:LIMIT]
            return short
        """,
        """
        LIMIT = 2
        def cut(text):
            short = text[:LIMIT]
            return short
        """,
        "assert cut('abcd') == 'abc'",
        "value", "short", "short = text[:LIMIT]", "short = text[:LIMIT]",
    ),
    (
        "hidden_state",
        """
        class Counter:
            def __init__(self):
                self.n = 0
            def add(self, by):
                self.n += by
                return self.n
        """,
        """
        class Counter:
            def __init__(self):
                self.n = 1
            def add(self, by):
                self.n += by
                return self.n
        """,
        "c = Counter()\nassert c.add(2) == 2",
        "value", "<return>", "return self.n", "return self.n",
    ),
]


@pytest.mark.parametrize("case", SCENARIOS, ids=lambda c: c[0])
def test_finds_causing_line(case):
    _, good_code, bad_code, test, kind, name, good_line, bad_line = case
    result, good, bad = run(good_code, bad_code, test)
    first = result.first
    assert first is not None
    seen = (first.kind, first.name, line_text(good, first.good_file, first.good_line),
            line_text(bad, first.bad_file, first.bad_line))
    assert seen == (kind, name, good_line, bad_line), result.reasons
    assert result.confidence in ("high", "medium"), result.reasons


BASE = """
def parse(text):
    parts = text.split(",")
    values = []
    for part in parts:
        values.append(int(part))
    return values

def biggest(text):
    values = parse(text)
    best = values[0]
    for value in values:
        if value > best:
            best = value
    return best
"""


def confidence(good, bad, test):
    return run(good, bad, test)[0].confidence


def test_clear_edit_is_high_confidence():
    result, *_ = run(BASE, BASE.replace("value > best", "value < best"), "assert biggest('3,9,4') == 9")
    assert result.first.kind == "path"
    assert result.confidence == "high" and result.reasons == []


def test_unchanged_causing_line_lowers_confidence():
    good = "LIMIT = 3\ndef cut(text):\n    return text[:LIMIT]\n"
    result, *_ = run(good, good.replace("3", "2"), "assert cut('abcd') == 'abc'")
    assert result.confidence == "medium"
    assert any("LIMIT" in r for r in result.reasons)


def test_identical_runs():
    result, good, _ = run(BASE, BASE, "assert biggest('3,9,4') == 9", fails=False)
    assert result.first is None and result.others == []
    assert all(i == j for i, j in result.aligned)


REFACTORS = {
    "log line": BASE.replace("    best = values[0]", "    print('values', values)\n    best = values[0]"),
    "comments": "# header\n\n" + BASE.replace("    values = []", "    # collect\n    values = []"),
    "renamed local": BASE.replace("parts", "pieces"),
    "renamed function": BASE.replace("parse", "parse_numbers"),
    "extracted helper": """
def to_number(part):
    return int(part)

def parse(text):
    parts = text.split(",")
    values = []
    for part in parts:
        values.append(to_number(part))
    return values

def larger(value, best):
    return value > best

def biggest(text):
    values = parse(text)
    best = values[0]
    for value in values:
        if larger(value, best):
            best = value
    return best
""",
    "comprehension": BASE.replace(
        "    values = []\n    for part in parts:\n        values.append(int(part))\n    return values",
        "    return [int(part) for part in parts]",
    ),
    "functions reordered": BASE[BASE.index("def biggest"):] + "\n" + BASE[: BASE.index("def biggest")],
}


@pytest.mark.parametrize("name", REFACTORS)
def test_pure_refactor_is_not_a_confident_answer(name):
    result, *_ = run(BASE, REFACTORS[name], "assert biggest('3,9,4') == 9", fails=False)
    if result.first is not None:
        assert result.first.kind == "path"
        assert result.confidence == "low"


@pytest.mark.parametrize("name", REFACTORS)
def test_refactor_does_not_hide_the_bug(name):
    bad = REFACTORS[name].replace("best = values[0]", "best = values[-1] + 10")
    result, good, bad_trace = run(BASE, bad, "assert biggest('3,9,4') == 9")
    first = result.first
    assert (first.kind, first.name, first.good_value, first.bad_value) == ("value", "best", "3", "14")
    assert line_text(good, first.good_file, first.good_line) == "best = values[0]"
    assert line_text(bad_trace, first.bad_file, first.bad_line) == "best = values[-1] + 10"


def test_masked_secret_is_not_a_difference():
    good, bad = record(BASE, "assert biggest('3,9,4') == 9"), record(BASE, "assert biggest('3,9,4') == 9")
    for e in bad.events:
        e.vars = {k: "'<masked>'" if k == "text" else v for k, v in e.vars.items()}
    result = compare(good, bad)
    assert result.first is None and any("masked" in r for r in result.reasons)


def test_moved_statement_is_not_a_difference():
    good = "def f(x):\n    a = x\n    a = a + 1\n    b = x * 2\n    c = a + b\n    return c\n"
    bad = "def f(x):\n    a = x\n    b = x * 2\n    a = a + 1\n    c = a - b\n    return c\n"
    result, *_ = run(good, bad, "assert f(3) == 10")
    assert result.first.name == "c"


def test_renamed_file():
    good = {"tools.py": BASE}
    bad = {"helpers.py": BASE.replace("int(part)", "int(part) * 2")}
    result, good_trace, bad_trace = run(good, bad, "assert biggest('3,9,4') == 9")
    first = result.first
    assert (first.good_file, first.bad_file, first.name) == ("tools.py", "helpers.py", "values")
    assert line_text(bad_trace, first.bad_file, first.bad_line) == "values.append(int(part) * 2)"


def test_contained_difference_does_not_win():
    good = """
    def tidy(text):
        step = text.strip()
        step = step.lower()
        return step
    def key(text):
        name = tidy(text)
        return name + "!"
    """
    bad = """
    def tidy(text):
        step = text.lower()
        step = step.strip()
        return step
    def key(text):
        name = tidy(text)
        return name + "?"
    """
    result, _, bad_trace = run(good, bad, "assert key(' A ') == 'a!'")
    assert line_text(bad_trace, result.first.bad_file, result.first.bad_line) == 'return name + "?"'
    assert any("refactoring" in r for r in result.reasons)


NOISY = """
import random, tempfile, time, uuid
class Job:
    pass
def work(n):
    job = Job()
    token = uuid.uuid4()
    label = f"job-{token}"
    started = time.time()
    pick = random.random()
    doubled = pick * 2
    total = n * 3
    return total
"""


def test_noise_does_not_outrank_a_real_difference():
    result, _, bad = run(NOISY, NOISY.replace("n * 3", "n * 4"), "assert work(2) == 6")
    assert result.first.name == "total"
    assert line_text(bad, result.first.bad_file, result.first.bad_line) == "total = n * 4"
    assert any("nondeterministic" in r for r in result.reasons)
    assert any("memory addresses" in r for r in result.reasons)


def test_only_noise_is_low_confidence():
    result, *_ = run(NOISY, NOISY, "assert work(2) == 6", fails=False)
    assert result.first is not None and result.confidence == "low"


def test_set_order_is_ignored():
    def trace(value: str) -> Trace:
        events = [Event("call", "t.py", 1, "test_it", 0, 0, {"s": value}), Event("return", "t.py", 1, "test_it", 0, 0, {"<return>": "None"})]
        return Trace("t.py::test_it", "passed", events, {"t.py": "def test_it(s): pass\n"})

    assert compare(trace("{'a', 'b'}"), trace("{'b', 'a'}")).first is None
    assert compare(trace("{'a': 1, 'b': 2}"), trace("{'b': 2, 'a': 1}")).first is not None


def test_value_changed_on_one_side_only():
    good = "def f(xs):\n    ys = list(xs)\n    ys.sort(reverse=True)\n    n = len(ys)\n    return ys, n\n"
    bad = good.replace("reverse=True", "reverse=False").replace("    n =", "    log = 1\n    n =")
    result, _, trace = run(good, bad, "assert f([1, 2])[0] == [2, 1]")
    assert result.first.name == "ys"
    assert line_text(trace, "app.py", result.first.bad_line) == "ys.sort(reverse=False)"


def test_generator_recorded_without_call_events():
    """The real recorder shows a yield as a "line" event and resumes silently."""
    source = "def gen(n):\n    for i in range(n):\n        yield i * 2\n"
    caller = "from app import *\ndef test_it():\n    for x in gen(3):\n        y = x\n    assert y == 4\n"

    def trace(factor: int, outcome: str) -> Trace:
        events = [Event("call", TEST, 2, "test_it", 0, 0)]
        for i in range(3):
            events.append(Event("line", TEST, 3, "test_it", 0, 0, {"y": str((i - 1) * factor)} if i else {}))
            if not i:
                events.append(Event("call", "app.py", 1, "gen", 1, 1, {"n": "3"}))
            events.append(Event("line", "app.py", 2, "gen", 1, 1))
            events.append(Event("line", "app.py", 3, "gen", 1, 1, {"i": str(i)}))
            events.append(Event("line", "app.py", 3, "gen", 1, 1, {"<yield>": str(i * factor)}))
            events.append(Event("line", TEST, 4, "test_it", 0, 0, {"x": str(i * factor)}))
        return Trace(f"{TEST}::test_it", outcome, events,
                     {"app.py": source.replace("2", str(factor)), TEST: caller})

    good, bad = trace(2, "passed"), trace(3, "failed")
    result = compare(good, bad)
    check_aligned(result, good, bad)
    first = result.first
    assert (first.kind, first.name, first.good_value, first.bad_value) == ("value", "<yield>", "2", "3")
    assert (first.bad_file, first.bad_line, first.func) == ("app.py", 3, "gen")


def test_only_the_assertion_differs():
    good = "import os\ndef f():\n    os.environ['WB'] = '1'\n"
    result, *_ = run(good, good.replace("'1'", "'2'"), "import os\nf()\nassert os.environ['WB'] == '1'")
    assert result.first.kind == "exception" and result.first.bad_value.startswith("AssertionError")
    assert result.confidence == "low"


def test_infinite_recursion():
    good = "def f(n):\n    if n == 0:\n        return 0\n    return f(n - 1)\n"
    result, _, bad = run(good, good.replace("n == 0", "n == -0.5"), "assert f(3) == 0")
    assert result.first.kind == "path"
    assert line_text(bad, result.first.bad_file, result.first.bad_line) == "if n == -0.5:"


def test_truncation_is_reported_and_not_a_difference():
    good = record(BASE, "assert biggest('3,9,4') == 9")
    bad = record(BASE, "assert biggest('3,9,4') == 9", limit=15)
    result = compare(good, bad)
    check_aligned(result, good, bad)
    assert result.first is None
    assert any("truncated" in r for r in result.reasons)


def test_different_python_versions_and_empty_traces():
    good = record(BASE, "assert biggest('3,9,4') == 9")
    bad = record(BASE.replace("> best", "< best"), "assert biggest('3,9,4') == 9")
    bad.python = "3.13.0"
    result = compare(good, bad)
    assert result.confidence == "medium" and any("Python versions" in r for r in result.reasons)
    empty = Trace("x::y", "missing")
    for pair in ((good, empty), (empty, bad), (empty, empty)):
        result = compare(*pair)
        check_aligned(result, *pair)
        assert result.confidence == "low"


def test_missing_or_broken_sources_do_not_crash():
    good = record(BASE, "assert biggest('3,9,4') == 9")
    bad = record(BASE.replace("> best", "< best"), "assert biggest('3,9,4') == 9")
    bad.sources["app.py"] = "def broken(:\n"
    good.sources.pop("app.py")
    check_aligned(compare(good, bad), good, bad)


def test_match_is_valid_on_random_input():
    rng = random.Random(4)
    for _ in range(400):
        a = [rng.randrange(6) for _ in range(rng.randrange(60))]
        b = [rng.randrange(6) for _ in range(rng.randrange(60))]
        pairs = _match(a, b)
        assert all(a[i] == b[j] for i, j in pairs)
        assert all(p[0] < q[0] and p[1] < q[1] for p, q in zip(pairs, pairs[1:]))
    a = [rng.randrange(9) for _ in range(2000)]
    b = [x for x in a if rng.random() > 0.02]
    assert len(_match(a, b)) > 0.95 * len(b)


LOOP = """
def classify(n):
    if n % 7 == 0:
        return "seven"
    if n % 3 == 0:
        return "three"
    return "other"

def tally(limit):
    counts = {}
    for n in range(limit):
        kind = classify(n)
        counts[kind] = counts.get(kind, 0) + 1
    return counts
"""


@pytest.mark.parametrize("change", ["late value", "every iteration", "extra iterations", "branchy loop"])
def test_performance(change):
    good_code, test = LOOP, "tally(6500)"
    if change == "late value":
        bad_code = LOOP.replace("return counts", "return len(counts)")
    elif change == "every iteration":
        bad_code = LOOP.replace("n % 3 == 0", "n % 5 == 0")
    elif change == "extra iterations":
        bad_code = LOOP.replace("range(limit)", "range(limit // 2)")
    else:
        good_code = """
        def tally(limit):
            total = 0
            for n in range(limit):
                if n * n % 11 > 5:
                    total += 1
                elif n % 3:
                    total -= 1
            return total
        """
        bad_code, test = good_code.replace("% 11 > 5", "% 13 > 5"), "tally(16000)"
    good, bad = record(good_code, test), record(bad_code, test)
    assert len(good.events) > 45_000
    started = time.perf_counter()
    result = compare(good, bad)
    elapsed = time.perf_counter() - started
    print(f"\n{change}: {len(good.events)}+{len(bad.events)} events in {elapsed:.2f}s")
    check_aligned(result, good, bad)
    assert result.first is not None
    assert elapsed < 15  # generous for slow CI machines


def reason(result, text: str) -> bool:
    return any(text in r for r in result.reasons)


def bad_text(result, bad: Trace) -> str | None:
    return line_text(bad, result.first.bad_file, result.first.bad_line)


DICE = """
from random import randint, shuffle
def work(x):
    rid = randint(1, 10**9)
    y = x * 2
    return y
"""


def test_line_after_the_cause_does_not_explain_it():
    # An unchanged source of noise under a name no heuristic knows, then an edit.
    good = DICE.replace("randint(1, 10**9)", "draw()") + "\ndraw = lambda pick=randint: pick(1, 10**9)\n"
    result, _, bad = run(good, good.replace("x * 2", "x * 3"), "assert work(2) == 4")
    assert bad_text(result, bad) == "y = x * 3"


def test_unchanged_first_difference_next_to_an_edit_is_not_high():
    good = "import os\ndef f(x):\n    r = float(os.environ['WB'])\n    name = 'a'\n    return x * r\n"
    test = "import os\nassert f(2) == 4"
    os.environ["WB"] = "2"
    first = record(good, test)
    os.environ["WB"] = "3"
    second = record(good.replace("'a'", "'b'"), test)
    del os.environ["WB"]
    result = compare(first, second)
    assert result.first.name == "r" and result.confidence == "medium"
    assert reason(result, "did not change")


@pytest.mark.parametrize("call", ["randint(1, 10**9)", "time()", "today()", "choice(range(10**9))"])
def test_bare_noise_functions(call):
    good = f"""
    import itertools, time as clock
    from random import randint, choice
    from datetime import date
    time, today = clock.perf_counter, clock.perf_counter_ns
    def work(x):
        rid = {call}
        return x * 2
    """
    result, _, bad = run(good, good.replace("x * 2", "x * 3"), "assert work(2) == 4")
    assert bad_text(result, bad) == "return x * 3" and result.confidence == "high"
    assert reason(result, "nondeterministic")


# `ticket` differs in every run, and nothing in its name or text says so.
UNSTABLE = """
import os
class Order:
    def __init__(self, total):
        self.total = total
        self.ref = int.from_bytes(os.getrandom(6) if hasattr(os, "getrandom") else os.urandom(6), "big")
    def __repr__(self):
        return f"Order(total={self.total}, ref={self.ref})"
def ticket():
    return Order(0).ref
def work(x):
    n = ticket()
    odd = n % 1000003
    if odd < 0:
        return None
    order = Order(x * 2)
    return order.total
"""


def test_control_run_exposes_noise():
    test = "assert work(2) == 4"
    good, control = record(UNSTABLE, test), record(UNSTABLE, test)
    bad = record(UNSTABLE.replace("x * 2", "x * 3"), test)
    blind = compare(good, bad)
    assert bad_text(blind, bad) != "order = Order(x * 3)"
    result = compare(good, bad, control)
    check_aligned(result, good, bad)
    assert bad_text(result, bad) == "order = Order(x * 3)" and result.confidence == "high"
    assert reason(result, "two runs of the good commit")


def test_control_run_exposes_unstable_paths():
    good = UNSTABLE.replace("    odd =", "    while n % 4:\n        n = ticket()\n    odd =")
    test = "assert work(2) == 4"
    bad = record(good.replace("x * 2", "x * 3"), test)
    for _ in range(5):
        result = compare(record(good, test), bad, record(good, test))
        if result.first.kind == "value":
            assert bad_text(result, bad) == "order = Order(x * 3)"


def test_control_that_agrees_changes_nothing():
    good, bad = record(BASE, "assert biggest('3,9,4') == 9"), record(BASE.replace("> best", "< best"), "assert biggest('3,9,4') == 9")
    assert compare(good, bad, record(BASE, "assert biggest('3,9,4') == 9")) == compare(good, bad)


def test_odd_control_traces():
    test = "assert biggest('3,9,4') == 9"
    good, bad = record(BASE, test), record(BASE.replace("> best", "< best"), test)
    expected = compare(good, bad).first
    for control, text in (
        (Trace("x::y", "missing"), "empty"),
        (record(BASE, test, limit=9), "truncated"),
        (record(BASE.replace("best", "top"), test), "different code"),
        (bad, "different code"),
    ):
        result = compare(good, bad, control)
        assert result.first == expected and reason(result, text)
    flaky = record(BASE, test)
    flaky.outcome = "failed"
    result = compare(good, bad, flaky)
    assert result.confidence == "medium" and reason(result, "then as 'failed'")


HARMLESS = {
    # name: (good, bad, line a reader should be told about)
    "unused message": (
        "def price(items, pct):\n    msg = 'start'\n    t = sum(items)\n    return t - t * pct / 100\n",
        "def price(items, pct):\n    msg = 'starting'\n    t = sum(items)\n    return t - t * pct / 10\n", 4),
    "logged message": (
        "LOG = []\ndef log(m):\n    LOG.append(m)\ndef price(items, pct):\n    log('a')\n    t = sum(items)\n    return t - t * pct / 100\n",
        "LOG = []\ndef log(m):\n    LOG.append(m)\ndef price(items, pct):\n    log('b')\n    t = sum(items)\n    return t - t * pct / 10\n", 7),
    "extra key": (
        "def price(items, pct):\n    c = {'n': len(items)}\n    c['total'] = sum(items)\n    d = c['total'] * pct / 100\n    return c['total'] - d\n",
        "def price(items, pct):\n    c = {'n': len(items), 'cur': 'EUR'}\n    c['total'] = sum(items)\n    d = c['total'] * pct / 10\n    return c['total'] - d\n", 4),
    "second change to the same dict": (
        "def price(items, pct):\n    c = {'n': len(items)}\n    c['total'] = sum(items) * (100 - pct) / 100\n    return c['total']\n",
        "def price(items, pct):\n    c = {'n': len(items), 'cur': 'EUR'}\n    c['total'] = sum(items) * (100 - pct) / 10\n    return c['total']\n", 3),
    "list to tuple": (
        "def rows(items):\n    return list(items)\ndef price(items, pct):\n    r = rows(items)\n    t = sum(r)\n    return t - t * pct / 100\n",
        "def rows(items):\n    return tuple(items)\ndef price(items, pct):\n    r = rows(items)\n    t = sum(r[1:])\n    return t - t * pct / 100\n", 5),
}


@pytest.mark.parametrize("name", HARMLESS)
def test_harmless_edit_before_the_bug_is_not_a_confident_answer(name):
    good, bad, line = HARMLESS[name]
    result, *_ = run(good, bad, "assert price([50, 50], 10) == 90")
    assert result.first.bad_line == line or (
        result.confidence == "medium" and reason(result, f"app.py:{line}"))


def test_unused_message_is_passed_over():
    good, bad, line = HARMLESS["unused message"]
    result, *_ = run(good, bad, "assert price([50, 50], 10) == 90")
    assert (result.first.bad_line, result.confidence) == (line, "high")
    assert reason(result, "app.py:2")


def verdict(good: str, bad: str, test: str) -> tuple[str, str]:
    result, *_ = run(good, bad, test)
    return result.confidence, " ".join(result.reasons)


def test_edited_line_downstream_of_the_first_difference_still_counts():
    good = "def f(x):\n    a = x * 2\n    b = a + 1\n    return b\n"
    bad = "def f(x):\n    a = x * 3\n    b = a - 1\n    return b\n"
    level, reasons = verdict(good, bad.replace("a - 1", "a - 2"), "assert f(2) == 5")
    assert level == "medium" and "app.py:3" in reasons


CACHE = """
class Cache:
    def __init__(self, clock, ttl=10):
        self.clock, self.ttl = clock, ttl
        self.data = {}
    def __repr__(self):
        return f"Cache(data={self.data})"
    def put(self, key, value):
        self.data[key] = (value, self.clock() + self.ttl)
    def get(self, key):
        value, expires = self.data[key]
        if self.clock() >= expires:
            return None
        return value
"""


def test_two_edits_that_belong_together_are_not_high():
    bad = CACHE.replace("self.clock() + self.ttl)", "self.clock())").replace(
        "self.clock() >= expires", "self.clock() - expires > self.ttl")
    level, reasons = verdict(CACHE, bad, "now = [0]\nc = Cache(lambda: now[0])\nc.put('a', 1)\nnow[0] = 10\nassert c.get('a') is None")
    assert level == "medium" and "app.py:11" in reasons


USES = """
import functools
LIMIT = 3
SIZE = LIMIT * 2
def twice(f):
    @functools.wraps(f)
    def inner(*a):
        return f(*a)
    return inner
class Box:
    room = 4
class Big(Box):
    pass
def scale(x, by=2):
    return x * by
@twice
def same(x):
    return x
def build():
    return 1
TABLE = build()
def f(x):
    y = same(x) + 0
    z = scale(y, 2) + SIZE * 0 + Big.room * 0 + TABLE * 0
    return y + z * 0
"""


@pytest.mark.parametrize("old, new, line", [
    ("LIMIT = 3", "LIMIT = 4", 2),
    ("room = 4", "room = 5", 10),
    ("by=2", "by=3", 13),
    ("@twice\n", "", 14),
    ("    return 1\n", "    return 2\n", 19),
    ("return x * by", "return by * x", 14),
])
def test_other_edits_the_run_used_prevent_high(old, new, line):
    test = "assert f(1) == 1"
    bug = USES.replace("same(x) + 0", "same(x) + 1")
    assert verdict(USES, bug, test)[0] == "high"
    level, reasons = verdict(USES, bug.replace(old, new), test)
    assert level == "medium", reasons
    assert "Other edited lines" in reasons


@pytest.mark.parametrize("old, new", [
    ("def build():\n", "def build():\n    'Build it.'\n"),
    ("def scale(x, by=2):", "def scale(x: int, by: int = 2) -> int:"),
    ("LIMIT = 3\n", "LIMIT = 3\nUNUSED = 5\n"),
    ("    y = same", "    note = 'a'\n    y = same"),
    ("def f(x):", "def never():\n    return 9\ndef f(x):"),
    ("LIMIT * 2", "(LIMIT*2)"),
])
def test_edits_without_effect_keep_high(old, new):
    bug = USES.replace("same(x) + 0", "same(x) + 1").replace(old, new)
    level, reasons = verdict(USES, bug, "assert f(1) == 1")
    assert level == "high", reasons


def test_dedented_return_is_an_edit():
    good = "def f(xs):\n    t = 0\n    for x in xs:\n        t += x\n    return t\n"
    bad = "def f(xs):\n    t = 0\n    for x in xs:\n        t += x\n        return t\n"
    result, _, trace = run(good, bad, "assert f([1, 2]) == 3")
    assert result.first is not None
    good2 = good.replace("t = 0", "t = 0 + 0")
    level, reasons = verdict(good2, bad.replace("t = 0", "t = 1 - 0"), "assert f([1, 2]) == 3")
    assert level == "medium" and "app.py:5" in reasons


def test_long_lists_of_edits_are_capped():
    lines = "".join(f"    a{i} = x + {i}\n" for i in range(8))
    good = f"def f(x):\n{lines}    return {' + '.join(f'a{i}' for i in range(8))}\n"
    level, reasons = verdict(good, good.replace("x + ", "x - "), "assert f(1) == 36")
    assert level == "medium" and "app.py:2, app.py:4, app.py:5, app.py:6, app.py:7 and 2 more" in reasons


PAGE = """
def page(items, n, size=2):
    pages = (len(items) + size - 1) // size
    return {
        "items": items[(n - 1) * size : n * size],
        "page": n,
        "next": n + 1 if n < pages else None,
    }
def add(a, b, c):
    return a + b + c
def call(x):
    return add(
        x,
        1,
        2,
    )
"""


def test_statement_with_several_edits_uses_the_differing_key():
    bad = PAGE.replace('"page": n,', '"page": n,\n        "size": size,').replace("n < pages", "n <= pages")
    result, _, trace = run(PAGE, bad, "assert page([1, 2, 3], 2)['next'] is None")
    assert bad_text(result, trace) == '"next": n + 1 if n <= pages else None,'
    assert result.confidence == "medium" and reason(result, "app.py:6, app.py:7")


def test_statement_with_several_edits_uses_the_differing_argument():
    bad = PAGE.replace("        1,\n        2,", "        2 - 1,\n        3,")
    result, _, trace = run(PAGE, bad, "assert call(1) == 4")
    assert (result.first.name, bad_text(result, trace), result.confidence) == ("c", "3,", "medium")


def test_statement_with_several_edits_falls_back_to_its_first_line():
    good = "def f(x):\n    return (\n        x * 2\n        + 0\n        + x * 3\n    )\n"
    bad = good.replace("x * 2", "x * 4").replace("x * 3", "x * 5")
    result, _, trace = run(good, bad, "assert f(1) == 5")
    assert bad_text(result, trace) == "return (" and result.confidence == "medium"
    assert reason(result, "several edited lines: app.py:3, app.py:5")


SECRET = "def f(user):\n    token = user + '1'\n    key = token\n    ok = 1\n    return ok\n"


def masked(trace: Trace, text: str, names=("token", "key")) -> Trace:
    for e in trace.events:
        e.vars = {k: text if k in names else v for k, v in e.vars.items()}
    return trace


def test_masked_digests_are_compared():
    test = "assert f('a') == 1"
    good, bad = record(SECRET, test), record(SECRET.replace("'1'", "'2'").replace("ok = 1", "ok = 1 if key == 'a1' else 0"), test)
    result = compare(masked(good, "<masked#0011aabb>"), masked(bad, "<masked#ffee0011>"))
    assert (result.first.name, result.first.bad_line) == ("token", 2)
    assert not reason(result, "masked") and not reason(result, "#")
    nested = compare(masked(good, "{'k': <masked#0011aabb>}"), masked(bad, "{'k': <masked#ffee0011>}"))
    assert nested.first.name == "token"
    same = compare(masked(good, "<masked#0011aabb>"), masked(bad, "<masked#0011aabb>"))
    assert same.first.name == "ok"


def test_plain_mask_near_the_blamed_line_caps_confidence():
    test = "assert f('a') == 1"
    good, bad = record(SECRET, test), record(SECRET.replace("ok = 1", "ok = len(key) - 2"), test)
    assert bad.outcome == "failed"
    assert compare(good, bad).confidence == "high"
    masked(good, "'<masked>'"), masked(bad, "'<masked>'")
    result = compare(good, bad)
    assert result.first.name == "ok" and result.confidence == "medium"
    assert reason(result, "masked value")


def test_plain_mask_elsewhere_does_not_matter():
    test = "assert f('a') == 1"
    good, bad = record(SECRET, test), record(SECRET.replace("ok = 1", "ok = 2"), test)
    result = compare(masked(good, "'<masked>'"), masked(bad, "'<masked>'"))
    assert result.first.name == "ok" and result.confidence == "high"


@pytest.mark.parametrize("warning, text", [
    ("Project code also ran in other threads. Only the test's own thread was recorded.", "other threads"),
    ("The recorder missed some steps (KeyError).", "missed some steps"),
])
def test_recorder_warnings_lower_confidence(warning, text):
    test = "assert biggest('3,9,4') == 9"
    good, bad = record(BASE, test), record(BASE.replace("> best", "< best"), test)
    assert compare(good, bad).confidence == "high"
    bad.warnings.append(warning)
    result = compare(good, bad)
    assert result.confidence == "medium" and reason(result, text)


@pytest.mark.parametrize("old, new, edited", [
    ("        2,\n", "        3,\n", "3,"),
    ("        if v % 2\n", "        if v % 3\n", "if v % 3"),
    ("where a < 4", "where a < 9", "where a < 9"),
])
def test_edit_inside_a_multi_line_statement(old, new, edited):
    good = (
        "def add(a, b):\n    return a + b\ndef f(x):\n    r = add(\n        x,\n        2,\n    )\n"
        "    odd = [\n        v\n        for v in range(9)\n        if v % 2\n    ]\n"
        "    q = '''\n        select a\n        where a < 4\n    '''.split()\n    return r, odd, q\n"
    )
    result, _, bad = run(good, good.replace(old, new),
                         "assert f(1) == (3, [1, 3, 5, 7], ['select', 'a', 'where', 'a', '<', '4'])")
    assert bad_text(result, bad) == edited and result.confidence == "high", result.reasons


def test_reformatting_is_not_an_edit():
    good = "def f(x):\n    a = max(x, 1)\n    b = {'k':  a}\n    return b['k']*2\n"
    bad = "def f(x):\n    a = max(\n        x,\n        1,\n    )\n    b = {'k': a}\n    return b['k'] * 3\n"
    result, _, trace = run(good, bad, "assert f(2) == 4")
    assert bad_text(result, trace) == "return b['k'] * 3" and result.confidence == "high"


def test_parameter_that_became_a_closure_variable():
    good = "def make():\n    fs = []\n    for i in range(3):\n        fs.append(lambda i=i: i)\n    return fs\n"
    result, trace, bad = run(good, good.replace("i=i", ""), "assert [f() for f in make()] == [0, 1, 2]")
    first = result.first
    assert (first.name, first.good_value, first.bad_value) == ("i", "0", "2")
    assert line_text(trace, first.good_file, first.good_line) == "fs.append(lambda i=i: i)"
    assert bad_text(result, bad) == "fs.append(lambda : i)" and "<lambda>" in first.func


def test_closure_variable_points_at_the_enclosing_function():
    good = "def make(n):\n    k = [n * 2]\n    def inner(x):\n        return x + k[0]\n    k[0] += 0\n    return inner\n"
    result, _, bad = run(good, good.replace("+= 0", "+= 1"), "assert make(1)(1) == 3")
    assert result.first.name == "k" and bad_text(result, bad) == "k[0] += 1"


def test_slice_is_fast_on_a_growing_container():
    good = "def f(n):\n    note = 'a'\n    print(end=note[:0])\n    out = []\n    for i in range(n):\n        out = out[-3:] + [i]\n    return out[-1] + 1\n"
    bad = good.replace("'a'", "'b'").replace("+ 1", "+ 2")
    a, b = record(good, "assert f(12000) == 12000"), record(bad, "assert f(12000) == 12000")
    started = time.perf_counter()
    result = compare(a, b)
    assert time.perf_counter() - started < 10
    assert result.first.name == "<return>" and result.confidence == "medium"
