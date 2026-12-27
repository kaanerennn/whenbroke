import array
import asyncio
import collections
import dataclasses
import datetime
import decimal
import enum
import functools
import os
import pathlib
import re
import subprocess
import sys
import textwrap
import threading
import time
import types
import weakref
from unittest import mock

import pytest

from whenbroke.model import Trace
from whenbroke.recorder import (
    MAX_TEXT, Recorder, Renderer, _mask_source, is_secret_name, scrub,
)

# --------------------------------------------------------------- rendering


@pytest.fixture
def show():
    return Renderer().value


class Hostile:
    """Every hook a renderer might trip over."""

    calls = 0

    def __init__(self):
        self.x = 1

    def _boom(self, *args):
        type(self).calls += 1
        raise RuntimeError("user code was called")

    __repr__ = __str__ = __eq__ = __len__ = __iter__ = __bool__ = __getattr__ = _boom
    __hash__ = None


@dataclasses.dataclass
class Point:
    x: int
    y: int
    blob: str = dataclasses.field(default="zz", repr=False)


class Slotted:
    __slots__ = ("a", "b")

    def __init__(self):
        self.a = 1


class Color(enum.Enum):
    RED = 1


Pair = collections.namedtuple("Pair", "left right")


@pytest.mark.parametrize(
    "obj, expected",
    [
        (1, "1"), (True, "True"), (None, "None"), (1.5, "1.5"), ("a'b", '"a\'b"'), (b"x", "b'x'"),
        ([1, "a"], "[1, 'a']"), ((1,), "(1,)"), ((), "()"), ([], "[]"), ({}, "{}"),
        (set(), "set({})"), ({3, 1, 2}, "{1, 2, 3}"), ({"b", "a", 1}, "{'a', 'b', 1}"),
        (frozenset({1}), "frozenset({1})"), ({"k": [1]}, "{'k': [1]}"),
        (Slotted(), "Slotted(a=1)"), (Color.RED, "Color.RED"),
        (Point(1, 2), "Point(x=1, y=2, blob=<hidden>)"), (Pair(1, 2), "Pair(left=1, right=2)"),
        (decimal.Decimal("1.10"), "Decimal('1.10')"),
        (datetime.date(2024, 1, 2), "datetime.date(2024, 1, 2)"),
        (collections.Counter("aab"), "Counter({'a': 2, 'b': 1})"),
        (collections.defaultdict(list, a=[1]), "defaultdict({'a': [1]})"),
        (collections.deque([1, 2]), "deque([1, 2])"),
        (types.SimpleNamespace(a=1), "SimpleNamespace(a=1)"),
        (pathlib.PurePosixPath("a/b"), "PurePosixPath('a/b')"),
        (ValueError("bad", 1), "ValueError(('bad', 1))"), (KeyError("k"), "KeyError('k')"),
        (len, "<function len>"), (Point, "<class test_recorder.Point>"), (os, "<module os>"),
        (threading.Lock(), "<_thread.lock>"), (object(), "<object>"),
        (functools.partial(len, [1], k=2), "partial(<function len>, [1], k=2)"),
        ({"a": 1}.keys(), "dict_keys(['a'])"),
        (array.array("i", [1, 2]), "array(shape=(2,), format='i', [1, 2])"),
        (mock.Mock(name="db"), "Mock(name='db')"),
    ],
)
def test_render(show, obj, expected):
    assert show(obj) == expected


def test_user_code_is_never_called(show):
    Hostile.calls = 0
    item = Hostile()
    assert show(item) == "Hostile(x=1)"
    show([item, {"k": item}, (item,), ValueError(item)])

    class Lazy(dict):
        def __getitem__(self, key):
            raise RuntimeError

        items = keys = __iter__ = __len__ = __getitem__

    assert show(Lazy(a=1)) == "Lazy({'a': 1})"
    assert Hostile.calls == 0


def test_cycles_and_depth_terminate(show):
    loop = []
    loop.append(loop)
    assert show(loop) == "[<cycle list>]"
    deep = []
    for _ in range(5000):
        deep = [deep]
    assert len(show(deep)) < 100
    wide = [[[[list(range(50))] * 50] * 50] * 50] * 50
    assert len(show(wide)) <= MAX_TEXT


def test_long_values_stay_short_but_distinct(show):
    numbers = list(range(1500))
    changed = numbers.copy()
    changed[1200] = -1
    pairs = [
        ("a" * 9999 + "x", "a" * 9999 + "y"),
        (numbers, changed),
        ([str(n) for n in range(60)], [str(n) for n in range(59)] + ["?"]),
        ({n: n for n in range(90)}, {n: n if n != 80 else 0 for n in range(90)}),
        (set(range(900)), set(range(899)) | {5000}),
        (b"a" * 9999 + b"x", b"a" * 9999 + b"y"),
        (1 << 90000, (1 << 90000) + 1),
    ]
    for one, two in pairs:
        assert show(one) != show(two)
        assert show(one) == show(one)
        assert len(show(one)) <= MAX_TEXT


def test_secrets_are_masked(show):
    assert show("hunter2", "password") == "<masked>"
    assert show({"api_key": "abc", "n": 1}) == "{'api_key': <masked>, 'n': 1}"
    assert show({"Authorization": "x"}) == "{'Authorization': <masked>}"
    assert show([("client_secret", "x")]) == "[('client_secret', <masked>)]"
    user = types.SimpleNamespace(accessToken="abc", name="bo")
    assert show(user) == "SimpleNamespace(accessToken=<masked>, name='bo')"
    assert "abcdef" not in show("Authorization: Bearer abcdef0123456789")
    assert show("postgres://bo:pw@host/db") == "'postgres://<masked>@host/db'"
    assert show(None, "token") == "None"
    assert show(12, "max_tokens") == "12"
    assert show(1234, "password") == "<masked>"


def test_masked_value_is_hidden_under_other_names():
    renderer = Renderer()
    renderer.value("tr0ub4dor&3", "password")
    assert renderer.value("login with tr0ub4dor&3 failed", "log") == (
        "'login with <masked> failed'")
    assert "tr0ub" not in renderer.exception(ValueError("no: tr0ub4dor&3"))


# Fake tokens, assembled here so that secret scanners do not flag this file.
BODY = "a1B2c3D4" * 5
DASHES = "-" * 5
PEM = "\n".join([f"{DASHES}BEGIN RSA PRIVATE KEY{DASHES}", BODY, BODY,
                 f"{DASHES}END RSA PRIVATE KEY{DASHES}"])
TOKENS = [
    "sk_" + "live_" + BODY[:24], "sk_" + "test_" + "a" * 24, "rk_" + "live_" + BODY[:24],
    "sk-" + BODY, "AIza" + BODY[:35], "glpat-" + BODY[:20], "xoxb-" + "123456-" + BODY,
    "github_" + "pat_" + BODY, "AKIA" + "ABCD" * 4, "ASIA" + "ABCD" * 4,
    *(f"gh{c}_" + BODY[:36] for c in "opusr"),
    ".".join(["eyJ" + BODY, "eyJ" + BODY, BODY]), PEM, PEM.replace("\n", "\\n"),
]


@pytest.mark.parametrize("token", TOKENS)
def test_token_shapes_are_masked(show, token):
    for text in (token, f"got {token} here", f"'{token}'"):
        assert token not in show(text) and token not in scrub(text)
        assert BODY[:12] not in show(text) and BODY[:12] not in scrub(text)
        assert "<masked>" in scrub(text)
        assert scrub(text).count("\n") == text.count("\n")
        assert "<masked>" in _mask_source(text, ())


@pytest.mark.parametrize("text, expected", [
    ("password=hunter2 ok", "password=<masked> ok"),
    ("DB_PASSWORD='a b'", "DB_PASSWORD='<masked>'"),
    ('{"api_key": "abc", "n": 1}', '{"api_key": "<masked>", "n": 1}'),
    ('{\\"token\\": \\"abc\\"}', '{\\"token\\": \\"<masked>\\"}'),
    ("client_secret: Zx9-kk2", "client_secret: <masked>"),
    ("?access_token=abc&x=1", "?access_token=<masked>&x=1"),
    ("amqp://bo:p@w@host/q", "amqp://<masked>@host/q"),
    ("<X at 0x7f0012345678>", "<X at 0x...>"),
])
def test_scrub(text, expected):
    assert scrub(text) == expected


ORDINARY = """
def login(password: str = None, token=token, *, max_tokens=100):
    password = get_password(token)
    if token == "identifier": raise SyntaxError("unexpected token: foo")
    url = f"postgres://{user}:{password}@{host}/db"
    url = "postgres://%s:%s@%s" % (user, password, host)
    # Basic authentication, Bearer authentication, task-based-scheduling
    return text.startswith("PEM") and "http://localhost:8000/a@b"
    risk_live_view = sk_test_connection = "invalid password: too short"
""".replace("PEM", f"{DASHES}BEGIN PRIVATE KEY{DASHES}")


def test_ordinary_code_is_left_alone():
    assert _mask_source(ORDINARY, ()) == ORDINARY
    for line in ("unexpected token: foo", "invalid password: too short", "max_tokens=100",
                 "assert token == 'identifier'", "password=None", "Basic authentication"):
        assert scrub(line) == line


def test_environment_secrets_are_masked(monkeypatch, tmp_path):
    values = {"DB_PASSWORD": "Quiet" + "Otter", "SMTP_PASS": "x9" + "kfow", "API_TOKEN": "zz-" + "81kq"}
    plain = {"AUTH_TOKEN": "true", "MY_SECRET": "1", "OTHER_SECRET": "password",
             "KEY_PASSWORD": str(tmp_path), "SECRET_NAME": "billing-db", "HOME_CITY": "Trondheim"}
    for name, value in {**values, **plain}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("DATABASE_URL", "postgres://bo:" + "plum" + "42x@host/db")
    renderer = Renderer()
    for value in [*values.values(), "plum" + "42x"]:
        assert renderer.value(value, "raw") == "'<masked>'"
        assert scrub(f"a {value} b") == "a <masked> b"
    for value in plain.values():
        assert scrub(f"a {value} b") == f"a {value} b"


def keyed(obj, name=None, key="k1"):
    """Render with a mask key; check the mask format; return the text."""
    text = Renderer(mask_key=key).value(obj, name)
    assert "<masked" not in re.sub(r"<masked#[0-9a-f]{8}>", "", text)
    return text


class Vault:
    def __init__(self, value):
        self.value = value

    def _boom(self, *args):
        raise RuntimeError("user code was called")

    __repr__ = __str__ = __eq__ = __len__ = __iter__ = _boom


class SecretBox(Vault):
    pass


@pytest.mark.parametrize("make, name", [
    (lambda v: v, "password"), (lambda v: v.encode(), "password"),
    (lambda v: [v, 1], "credentials"), (lambda v: Vault([v]), "api_key"),
    (lambda v: {"password": v}, "secret"), (lambda v: len(v) * ord(v[-1]), "pwd"),
    (lambda v: {"password": v, "n": 1}, None), (lambda v: [("token", v)], None),
    (lambda v: types.SimpleNamespace(apiKey=v), None), (SecretBox, None),
    (lambda v: f"login password={v} ok", None), (lambda v: f"db://bo:{v}@host", None),
    (lambda v: ["ghp_" + v * 4], None), (lambda v: "x" * 9000 + v, "password"),
    (lambda v: [0] * 60 + [v], "password"),
])
def test_mask_key_tells_equal_from_different(make, name):
    one, two = "Quiet" + "Otter1", "Quiet" + "Otter2"
    text = keyed(make(one), name)
    assert re.search(r"<masked#[0-9a-f]{8}>", text) and "Otter" not in text
    assert text == keyed(make(one), name)
    assert text != keyed(make(two), name)
    assert text != keyed(make(one), name, key="k2")
    assert "#" not in "".join(re.findall("<masked[^>]*>", Renderer().value(make(one), name)))


def test_mask_digest_does_not_depend_on_surroundings():
    mask = keyed("Quiet" + "Otter1", "password")
    assert mask in keyed({"password": "Quiet" + "Otter1"})
    renderer = Renderer(mask_key="k1")
    box = ["Quiet" + "Otter1"]
    before = renderer.value(box, "credentials")
    renderer.value(box[0], "password")
    assert renderer.value(box, "credentials") == before
    assert renderer.value(box, "raw") == f"['{mask}']"
    many = {f"password_{i}": Vault(list(range(i, i + 60))) for i in range(100)}
    assert len(renderer.value(many)) <= MAX_TEXT


def test_masks_are_never_cut_in_half():
    renderer = Renderer(mask_key="k1")
    for size in range(120, 200):
        text = renderer.value("x" * size + " password=" + "Quiet" + "Otter1" + " " + "y" * 200)
        assert "<masked" not in re.sub(r"<masked#[0-9a-f]{8}>", "", text)


def test_mask_key_is_not_used_by_scrub():
    assert scrub("password=" + "Quiet" + "Otter1") == "password=<masked>"


def test_letters_only_secrets_are_remembered():
    phrase = "CorrectHorse" + "Battery"
    renderer = Renderer()
    assert renderer.value(phrase, "password") == "<masked>"
    assert renderer.exception(ValueError(f"bad {phrase}")) == "ValueError: bad <masked>"
    # A parser's token must not hide the same word everywhere else.
    renderer.value("identifier", "token")
    assert renderer.value("identifier", "kind") == "'identifier'"


@pytest.mark.parametrize("name, secret", [
    ("password", True), ("DB_PASSWORD", True), ("apiKey", True), ("api_key", True),
    ("private_key", True), ("tokens", False), ("tokenize", False), ("key", False),
    ("author", False), ("compass", False), ("keyboard", False), ("sessionId", True),
])
def test_secret_names(name, secret):
    assert is_secret_name(name) is secret


def test_text_that_differs_between_runs_is_normalised(tmp_path):
    show = Renderer(roots=[tmp_path / "proj"]).value
    inside = tmp_path / "proj" / "a.txt"
    assert "<root>" in show(str(inside)) and "<root>" in show(inside)
    assert "<root>" not in show(str(tmp_path / "proj2"))
    assert show("<X object at 0x7f0012345678>") == "'<X object at 0x...>'"
    assert show("0xdeadbeef00") == "'0xdeadbeef00'"


# --------------------------------------------------------------- recording


@pytest.fixture
def record(tmp_path):
    """Compile source as a project file, call its run(), return the recorder."""

    def go(source, max_events=10_000, expect=None, key=""):
        path = tmp_path / "mod.py"
        path.write_text(textwrap.dedent(source).lstrip("\n"), encoding="utf-8")
        space = {"__name__": "mod"}
        exec(compile(path.read_text(encoding="utf-8"), str(path), "exec"), space)
        recorder = Recorder(tmp_path, max_events, mask_key=key)
        with recorder:
            if expect:
                with pytest.raises(expect):
                    space["run"]()
            else:
                recorder.result = space["run"]()
        assert not recorder.running
        assert all(sys.monitoring.get_tool(n) != "whenbroke" for n in range(6))
        return recorder

    return go


def brief(recorder):
    return [(e.kind, e.func, e.line, e.vars) for e in recorder.events]


def test_calls_lines_and_changes(record):
    rec = record("""
        def add(a, *rest, b=2, **kw):
            c = a + b
            return c

        def run():
            xs = [1]
            xs.append(add(1))
            del xs
            return 5
    """)
    assert brief(rec) == [
        ("call", "run", 5, {}),
        ("line", "run", 6, {}),
        ("line", "run", 7, {"xs": "[1]"}),
        ("call", "add", 1, {"a": "1", "b": "2", "rest": "()", "kw": "{}"}),
        ("line", "add", 2, {}),
        ("line", "add", 3, {"c": "3"}),
        ("return", "add", 3, {"<return>": "3"}),
        ("line", "run", 8, {"xs": "[1, 3]"}),
        ("line", "run", 9, {}),
        ("return", "run", 9, {"<return>": "5"}),
    ]
    assert rec.events[8].gone == ["xs"]
    assert [e.depth for e in rec.events] == [0, 0, 0, 1, 1, 1, 1, 0, 0, 0]
    assert {e.file for e in rec.events} == {"mod.py"} == set(rec.sources)
    assert rec.sources["mod.py"].startswith("def add(")
    assert not rec.warnings


def test_secrets_learned_late_are_masked_in_earlier_events(record):
    phrase = "Late" + "Learner"
    rec = record(f"""
        def login(password): return 1
        def run():
            raw = "{phrase}"
            box = [raw]
            return login(raw)
    """)
    assert phrase not in str(rec.events)
    assert any(e.vars.get("box") == "['<masked>']" for e in rec.events)


def test_late_masks_carry_the_same_digest(record):
    phrase = "Late" + "Learner"
    rec = record(f"""
        def login(password): return 1
        def run():
            raw = "{phrase}"
            box = [raw]
            login(raw)
            return 2
    """, key="k1")
    mask = Renderer(mask_key="k1").value(phrase, "password")
    assert mask.startswith("<masked#") and phrase not in str(rec.events)
    # "box" is reported once: masking it later is not a change.
    assert [e.vars["box"] for e in rec.events if "box" in e.vars] == [f"['{mask}']"]
    assert [e.vars["password"] for e in rec.events if "password" in e.vars] == [mask]


def test_recursion_has_separate_frames(record):
    rec = record("""
        def fact(n):
            return 1 if n < 2 else n * fact(n - 1)
        def run():
            return fact(4)
    """)
    calls = [e for e in rec.events if e.func == "fact" and e.kind == "call"]
    assert [e.vars["n"] for e in calls] == ["4", "3", "2", "1"]
    assert [e.depth for e in calls] == [1, 2, 3, 4]
    assert len({e.frame for e in calls}) == 4
    returns = [e.vars["<return>"] for e in rec.events if e.kind == "return"]
    assert returns == ["1", "2", "6", "24", "24"]


def test_generators_keep_one_frame(record):
    rec = record("""
        def gen(n):
            for i in range(n):
                got = yield i
            return "end"
        def run():
            a, b = gen(2), gen(2)
            out = [next(a), next(b), a.send("hi")]
            a.close()
            return out + list(b)
    """)
    assert rec.result == [0, 0, 1, 1]
    gens = [e for e in rec.events if e.func == "gen"]
    first, second = dict.fromkeys(e.frame for e in gens)
    assert [e.vars["<yield>"] for e in gens if "<yield>" in e.vars and e.frame == first] == [
        "0", "1"]
    assert any(e.vars.get("got") == "'hi'" for e in gens if e.frame == first)
    assert [e.kind for e in gens if e.frame == second][-1] == "return"
    assert {e.depth for e in gens} == {1}
    assert {e.depth for e in rec.events if e.func == "run"} == {0}


def test_coroutines_keep_one_frame(record):
    rec = record("""
        import asyncio
        async def work(n):
            await asyncio.sleep(0)
            return n * 2
        async def ticks():
            for i in range(2):
                await asyncio.sleep(0)
                yield i
        async def main():
            total = sum(await asyncio.gather(work(1), work(2)))
            async for t in ticks():
                total += t
            return total
        def run():
            return asyncio.run(main())
    """)
    assert rec.result == 7
    work = [e for e in rec.events if e.func == "work"]
    assert len({e.frame for e in work}) == 2
    assert [e.vars["<return>"] for e in work if e.kind == "return"] == ["2", "4"]
    assert len({e.frame for e in rec.events if e.func == "ticks"}) == 1
    assert not any("<yield>" in e.vars for e in rec.events)


def test_exceptions_caught_and_uncaught(record):
    rec = record("""
        def bad(x):
            raise ValueError(f"no {x}")
        def run():
            try:
                bad(1)
            except ValueError as e:
                n = 1
            try:
                bad(2)
            finally:
                n = 2
    """, expect=ValueError)
    raised = [(e.func, e.line, e.vars["<exception>"]) for e in rec.events if e.kind == "raise"]
    assert raised == [
        ("bad", 2, "ValueError: no 1"), ("run", 5, "ValueError: no 1"),
        ("bad", 2, "ValueError: no 2"), ("run", 9, "ValueError: no 2"),
    ]
    assert not any(e.kind == "return" for e in rec.events)
    assert {e.depth for e in rec.events if e.func == "run"} == {0}


def test_foreign_code_is_ignored(record, tmp_path):
    site = tmp_path / "lib" / "site-packages"
    env = tmp_path / "myenv"
    for folder in (site, env):
        folder.mkdir(parents=True)
        (folder / "dep.py").write_text("def f(): return 1\n", encoding="utf-8")
    (env / "pyvenv.cfg").write_text("", encoding="utf-8")
    rec = Recorder(tmp_path)
    assert rec.relative(str(site / "dep.py")) is None
    assert rec.relative(str(env / "dep.py")) is None
    assert rec.relative(os.__file__) is None
    assert rec.relative("<string>") is None
    assert Recorder(pathlib.Path(__file__).parents[1]).relative(
        sys.modules["whenbroke.recorder"].__file__) is None
    rec = record("""
        import json
        def run():
            return json.loads(json.dumps({"a": 1}))
    """)
    assert {e.func for e in rec.events} == {"run"}


def test_import_inside_a_test_is_not_recorded(record, tmp_path, monkeypatch):
    (tmp_path / "wb_late.py").write_text(
        "def helper():\n    return 3\nX = helper()\n", encoding="utf-8")
    monkeypatch.syspath_prepend(tmp_path)
    rec = record("""
        def run():
            import wb_late
            return wb_late.helper()
    """)
    assert [e.func for e in rec.events if e.kind == "call"] == ["run", "helper"]
    assert [e.vars["<return>"] for e in rec.events if e.kind == "return"] == ["3", "3"]


def test_finalizers_are_not_recorded(record):
    rec = record("""
        def log(): return 1
        class Thing:
            def __del__(self): log()
        def run():
            t = Thing()
            t = None
            log()
    """)
    assert [e.func for e in rec.events if e.kind == "call"] == ["run", "log"]


def test_failed_import_does_not_stop_recording(record, tmp_path, monkeypatch):
    (tmp_path / "wb_broken.py").write_text("def f():\n    1 / 0\nf()\n", encoding="utf-8")
    monkeypatch.syspath_prepend(tmp_path)
    rec = record("""
        def after(): return 1
        def run():
            try:
                import wb_broken
            except ZeroDivisionError:
                pass
            return after()
    """)
    assert [e.func for e in rec.events if e.kind == "call"] == ["run", "after"]


def test_event_limit_stops_recording_only(record):
    rec = record("""
        def step(n): return n + 1
        def run():
            n = 0
            while n < 5000:
                n = step(n)
            return n
    """, max_events=100)
    assert rec.result == 5000
    assert len(rec.events) == 100 and rec.truncated


def test_time_limit_stops_recording_only(record, monkeypatch):
    monkeypatch.setattr("whenbroke.recorder.MAX_SECONDS", 0.0)
    rec = record("def run():\n    return sum(i for i in range(1000))\n")
    assert rec.result == 499500
    assert rec.truncated and "seconds" in rec.warnings[0]


def test_other_threads_are_reported(record):
    rec = record("""
        import threading
        def work(): return 1
        def run():
            t = threading.Thread(target=work)
            t.start(); t.join()
            work()
    """)
    assert [e.func for e in rec.events if e.kind == "call"] == ["run", "work"]
    assert "other threads" in rec.warnings[0]


def test_objects_are_not_kept_alive(record):
    rec = record("""
        import weakref
        class Thing: pass
        def run():
            t = Thing()
            ref = weakref.ref(t)
            del t
            dead = ref() is None
            return dead
    """)
    assert rec.result is True


def test_hostile_objects_do_not_break_the_program(record):
    rec = record("""
        class Bad:
            def __getattribute__(self, name): raise RuntimeError(name)
            def __repr__(self): raise SystemExit
            def __eq__(self, other): raise RuntimeError
        def run():
            b = Bad()
            items = [b]
            return len(items)
    """)
    assert rec.result == 1
    assert not rec.warnings


def test_deep_recursion_still_raises_normally(record):
    rec = record("""
        def down(n): return down(n + 1)
        def run():
            try:
                down(0)
            except RecursionError:
                return "ok"
    """, max_events=100_000)
    assert rec.result == "ok"


def test_works_next_to_other_monitoring_tools(record):
    monitoring = sys.monitoring
    taken = [n for n in range(6) if monitoring.get_tool(n) is None]
    lines = []
    source = "def run():\n    x = 1\n    return x\n"
    tool = taken.pop()
    monitoring.use_tool_id(tool, "other")
    try:
        monitoring.register_callback(
            tool, monitoring.events.LINE, lambda code, line: lines.append((code.co_name, line)))
        monitoring.set_events(tool, monitoring.events.LINE)
        rec = record(source)
        assert len(rec.events) == 4
        assert {("run", 2), ("run", 3)} <= set(lines)
        for n in taken:
            monitoring.use_tool_id(n, "other")
        rec = record(source)
        assert rec.result == 1 and not rec.events
        assert "No free" in rec.warnings[0]
    finally:
        for n in range(6):
            if monitoring.get_tool(n) == "other":
                monitoring.set_events(n, 0)
                monitoring.free_tool_id(n)


def test_works_under_settrace(record):
    old, seen = sys.gettrace(), []

    def tracer(frame, event, arg):
        if frame.f_code.co_filename.endswith("mod.py"):
            seen.append(event)
        return tracer

    sys.settrace(tracer)
    try:
        rec = record("def run():\n    x = 1\n    return x\n")
    finally:
        sys.settrace(old)
    assert [e.kind for e in rec.events] == ["call", "line", "line", "return"]
    assert "line" in seen


# ------------------------------------------------------------------ plugin


@pytest.fixture
def project(tmp_path):
    """Write files, run pytest with the plugin, return (trace, exit code)."""
    root = tmp_path / "proj"
    root.mkdir()
    (root / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")

    def go(nodeid, *args, cwd=None, target=None, environ=None, **files):
        for name, text in files.items():
            path = root / (name.replace("__", "/") + ".py")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(textwrap.dedent(text).lstrip("\n"), encoding="utf-8")
        out = tmp_path / "out" / "trace.json"
        env = dict(os.environ, PYTHONPATH=str(root), PYTHONDONTWRITEBYTECODE="1", **(environ or {}))
        for name in ("PYTEST_ADDOPTS", "PYTEST_PLUGINS"):
            env.pop(name, None)
        proc = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", "whenbroke.plugin",
             "--whenbroke-record", nodeid, "--whenbroke-out", str(out),
             "--whenbroke-root", str(root), *args, target or nodeid],
            cwd=cwd or root, env=env, capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=60)
        assert out.exists(), proc.stdout + proc.stderr
        go.output = proc.stdout + proc.stderr
        return Trace.load(out), proc.returncode

    go.root = root
    return go


def test_plugin_failing_test_with_fixture(project):
    trace, code = project(
        "tests/test_a.py::test_total",
        shop="""
            LOADED = [n for n in range(3)]
            def total(items, password):
                raise ValueError(f"bad {len(items)}")
        """,
        tests__conftest="""
            import pytest
            @pytest.fixture
            def items(tmp_path):
                yield [1, 2]
                print("teardown")
        """,
        tests__test_a="""
            from shop import total
            def test_other(): total([], "")
            def test_total(items, tmp_path):
                assert total(items, "s3cret-value") == 3
        """,
        target="tests/test_a.py",
    )
    assert code == 1
    assert trace.outcome == "failed" and not trace.truncated and trace.warnings == []
    assert (trace.failure.type, trace.failure.message) == ("ValueError", "bad 2")
    assert (trace.failure.file, trace.failure.line) == ("shop.py", 3)
    calls = [(e.file, e.func) for e in trace.events if e.kind == "call"]
    assert calls == [("tests/conftest.py", "items"), ("tests/test_a.py", "test_total"),
                     ("shop.py", "total")]
    test_call = next(e for e in trace.events if e.func == "test_total")
    assert test_call.vars["items"] == "[1, 2]"
    assert "<tmp>" in test_call.vars["tmp_path"]
    assert trace.events[-1].kind == "raise"
    assert set(trace.sources) == {"shop.py", "tests/conftest.py", "tests/test_a.py"}
    assert trace.sources["shop.py"].startswith("LOADED")
    assert "s3cret" not in str(trace.events)
    assert trace.python and trace.duration > 0


def test_plugin_assertion_message_and_windows_param_id(project):
    nodeid = "tests/test_p.py::TestX::test_p[a/b::c-2]"
    trace, _ = project(
        nodeid.replace("tests/", ".\\tests\\" if os.name == "nt" else "./tests/", 1),
        tests__test_p="""
            import pytest
            class TestX:
                @pytest.mark.parametrize("s, n", [("a/b::c", 1), ("a/b::c", 2)])
                def test_p(self, s, n):
                    assert n == 1
        """,
        target="tests/test_p.py",
    )
    assert trace.outcome == "failed"
    assert trace.failure.type == "AssertionError"
    assert trace.failure.message.startswith("assert 2 == 1")
    assert trace.failure.line == 5
    assert trace.events[0].vars == {"self": "TestX()", "s": "'a/b::c'", "n": "2"}
    assert {e.func for e in trace.events} == {"TestX.test_p"}


def test_plugin_nodeid_relative_to_subdirectory(project):
    (project.root / "sub").mkdir()
    trace, code = project("test_s.py::test_s", cwd=project.root / "sub",
                          sub__test_s="def test_s():\n    assert True\n")
    assert (trace.outcome, code) == ("passed", 0)
    assert trace.events[0].file == "sub/test_s.py"


@pytest.mark.parametrize("limit", ["0", "1000"])
def test_plugin_masks_environment_secrets(project, limit):
    phrase, token = "Quiet" + "Otter", "ghp_" + BODY[:36]
    source = f"""
        import os, pytest
        FAKE = "{token}"
        LITERAL = "{phrase}"
        def test_v():
            raw = os.environ["DB_PASSWORD"]
            HOW
    """
    for how, outcome in (("pytest.exit('bye ' + raw)", "error"),
                         ("pytest.skip('bye ' + raw)", "skipped"),
                         ("raise ValueError('bye ' + raw + FAKE)", "failed")):
        trace, _ = project("test_v.py::test_v", "--whenbroke-max-events", limit,
                           environ={"DB_PASSWORD": phrase}, test_v=source.replace("HOW", how))
        assert trace.outcome == outcome
        assert phrase not in str(trace) and token not in str(trace)
        assert "bye <masked>" in str(trace)
        if limit != "0":
            assert trace.sources["test_v.py"].count("\n") == 6


def test_plugin_mask_key(project):
    key, phrase = "0123456789abcdef" * 2, "Quiet" + "Otter"
    trace, _ = project("test_k.py::test_k", environ={
        "WHENBROKE_MASK_KEY": key, "DB_PASSWORD": phrase}, test_k="""
        import os, subprocess, sys
        assert "WHENBROKE_MASK_KEY" not in os.environ
        def test_k():
            show = "import os; print(os.environ.get('WHENBROKE_MASK_KEY'))"
            seen = subprocess.run([sys.executable, "-c", show], capture_output=True, text=True)
            assert seen.stdout.strip() == "None"
            password = os.environ["DB_PASSWORD"]
            raise ValueError("bad " + password)
    """)
    assert trace.failure.type == "ValueError"
    assert trace.failure.message == "bad <masked>"
    mask = Renderer(mask_key=key).value(phrase, "password")
    assert any(e.vars.get("password") == mask for e in trace.events)
    assert trace.events[-1].vars["<exception>"] == f"ValueError: bad {mask}"
    assert key not in str(trace) and phrase not in str(trace)
    assert "<masked#" not in str((trace.sources, trace.warnings, trace.failure))


def test_plugin_outcome_only(project):
    source = """
        import sys
        def test_x():
            assert all(sys.monitoring.get_tool(n) is None for n in range(6))
            assert "unittest.mock" not in sys.modules
            raise KeyError("k")
    """
    trace, code = project("test_x.py::test_x", "--whenbroke-max-events", "0", test_x=source)
    assert code == 1
    assert trace.outcome == "failed"
    assert (trace.failure.type, trace.failure.file, trace.failure.line) == (
        "KeyError", "test_x.py", 5)
    assert trace.events == [] and trace.sources == {}
    assert not trace.truncated and trace.warnings == []


def test_plugin_outcome_only_does_not_load_the_recorder(project):
    trace, _ = project("test_x.py::test_x", "--whenbroke-max-events", "0", test_x="""
        import sys
        def test_x(): assert "whenbroke.recorder" not in sys.modules
    """)
    assert trace.outcome == "passed"


def test_import_stays_light():
    def loaded(statement):
        code = f"import sys; {statement}; print(*sys.modules)"
        return set(subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                                  encoding="utf-8", check=True).stdout.split())

    base = loaded("import pytest")
    assert "whenbroke.recorder" not in loaded("import whenbroke.plugin")
    extra = loaded("import whenbroke.plugin, whenbroke.recorder") - base
    assert not extra & {"unittest.mock", "unittest", "asyncio", "decimal", "zoneinfo"}


def test_plugin_truncation(project):
    trace, code = project("test_t.py::test_t", "--whenbroke-max-events", "50", test_t="""
        def test_t():
            n = 0
            for i in range(1000):
                n += i
            assert n == 499500
    """)
    assert (trace.outcome, code) == ("passed", 0)
    assert trace.truncated and len(trace.events) == 50


OUTCOMES = """
    import pytest, unittest
    @pytest.fixture
    def broken(): raise OSError("no db")
    @pytest.fixture
    def messy():
        yield
        raise OSError("late")
    def test_error(broken): pass
    def test_teardown(messy): pass
    def test_skip(): pytest.skip("not today")
    @pytest.mark.xfail
    def test_xfail(): assert 0
    @pytest.mark.xfail
    def test_xpass(): pass
    @pytest.mark.xfail(strict=True, reason="known")
    def test_strict(): pass
    @pytest.mark.parametrize("n", [1, 2])
    def test_many(n): pass
    @pytest.mark.parametrize("n", [1])
    def test_one(n): pass
    def test_stop(): raise KeyboardInterrupt
    class Case(unittest.TestCase):
        def setUp(self): self.n = 1
        def test_case(self): self.assertEqual(self.n, 2)
"""


@pytest.fixture(scope="module")
def outcomes(tmp_path_factory):
    """Run every test of OUTCOMES on its own, all in one process to save time."""
    root = tmp_path_factory.mktemp("outcomes")
    (root / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (root / "test_o.py").write_text(textwrap.dedent(OUTCOMES), encoding="utf-8")
    driver = """if True:
        import sys, pytest
        for i, name in enumerate(sys.argv[1:]):
            pytest.main(["-q", "-p", "no:cacheprovider", "-p", "whenbroke.plugin",
                         "--whenbroke-record", "test_o.py::" + name,
                         "--whenbroke-out", f"{i}.json", "test_o.py::" + name])
    """
    subprocess.run([sys.executable, "-c", driver, *OUTCOME_NAMES], cwd=root,
                   capture_output=True, timeout=60)
    return {name: Trace.load(root / f"{i}.json") for i, name in enumerate(OUTCOME_NAMES)}


OUTCOME_CASES = [
    ("test_error", "error", "OSError", None),
    ("test_teardown", "error", "OSError", "teardown failed"),
    ("test_skip", "skipped", None, "not today"),
    ("test_xfail", "skipped", "AssertionError", "xfail"),
    ("test_xpass", "passed", None, "xfail"),
    ("test_strict", "failed", "XPASS(strict)", None),
    ("test_many", "missing", None, "test_many[1]"),
    ("test_one", "passed", None, "test_one[1]"),
    ("test_nope", "missing", None, None),
    ("test_stop", "error", "KeyboardInterrupt", None),
    ("Case::test_case", "failed", "AssertionError", None),
]
OUTCOME_NAMES = [case[0] for case in OUTCOME_CASES]


@pytest.mark.parametrize("name, outcome, failure, warning", OUTCOME_CASES)
def test_plugin_outcomes(outcomes, name, outcome, failure, warning):
    trace = outcomes[name]
    assert trace.outcome == outcome
    assert (trace.failure and trace.failure.type) == failure
    if failure and failure != "XPASS(strict)":
        assert trace.failure.file == "test_o.py"
    if warning:
        assert warning in " ".join(trace.warnings)
    else:
        assert trace.warnings == []


@pytest.mark.parametrize("files, outcome, failure, where", [
    ({"test_c": "import helper", "helper": "x = 1\ny = {}['k']"}, "error", "KeyError",
     ("helper.py", 2)),
    ({"test_c": "def test_c(:\n"}, "error", "SyntaxError", ("test_c.py", 1)),
    ({"conftest": "import nope_nope"}, "error", "ModuleNotFoundError", ("conftest.py", 1)),
    ({"test_c": "import pytest\npytest.importorskip('nope_nope')"}, "skipped", None, None),
])
def test_plugin_collection_problems(project, files, outcome, failure, where):
    trace, code = project("test_c.py::test_c", **files)
    assert code != 0
    assert trace.outcome == outcome, project.output
    assert (trace.failure and trace.failure.type) == failure
    if where:
        assert (trace.failure.file, trace.failure.line) == where
    assert trace.events == []


def test_plugin_survives_a_hard_exit(project):
    trace, code = project("test_h.py::test_h", test_h="""
        import os
        def test_h(): os._exit(7)
    """)
    assert code == 7
    assert trace.outcome == "error"
    assert "ended before" in trace.warnings[0]


def test_plugin_traces_are_deterministic(project):
    source = """
        import os, tempfile
        class Node:
            def __init__(self, tags): self.tags = tags
        def test_d(tmp_path, request, monkeypatch):
            nodes = [Node({"x", "yy", "zzz", str(n)}) for n in range(9)]
            text = object.__repr__(nodes[0])
            with tempfile.TemporaryDirectory() as folder:
                here = os.path.join(folder, __file__)
            assert nodes
    """
    first, _ = project("test_d.py::test_d", test_d=source)
    second, _ = project("test_d.py::test_d")
    assert first.outcome == "passed"
    assert first.events == second.events


def test_masking_time_is_bounded():
    begin = f"{DASHES}BEGIN PRIVATE KEY{DASHES}"
    started = time.perf_counter()
    for unit in ("sk-", "Bearer ", "://a:", "password='", "key: ", "a", begin + "A" * 20):
        scrub(unit * (30_000 // len(unit)))
    assert time.perf_counter() - started < 5
