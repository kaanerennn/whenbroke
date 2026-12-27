"""Record what project code does, using sys.monitoring.

Two halves: `Renderer` turns any object into short, stable, masked text without
running the project's own `__repr__`; `Recorder` turns interpreter events into
`model.Event` objects.

Only call-like events are switched on globally. Line events are switched on per
code object once it is known to belong to the project, so foreign code costs a
single callback per code object.
"""

from __future__ import annotations

import array
import collections
import datetime
import enum
import functools
import hashlib
import hmac
import inspect
import io
import os
import pathlib
import re
import sys
import sysconfig
import tempfile
import time
import threading
import tokenize
import types
from itertools import islice

from .model import Event

DEFAULT_MAX_EVENTS = 100_000
MAX_SECONDS = 30.0  # stop recording, not the test, after this long

MAX_TEXT = 500  # characters per recorded value
MAX_STR = 200  # characters of one string
MAX_ITEMS = 30  # items shown per container
MAX_NODES = 80  # objects (not counting numbers and strings) visited per value
MAX_DEPTH = 5
DIGEST_ITEMS = 2000  # numbers of a long list covered by its digest
DIGEST_CHARS = 65536
MAX_DICT = 120  # entries of one dict that are looked at
MAX_SET = 500  # larger mixed sets are described by their length only

MASK = "<masked>"

# ---------------------------------------------------------------- secrets

_WORDS = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+")
_SECRET_WORDS = frozenset(
    "password passwords passwd passphrase pwd secret secrets token tokens apikey apikeys "
    "authorization credential credentials cookie cookies".split()
)
_SECRET_PAIRS = frozenset(
    {("api", "key"), ("api", "keys"), ("private", "key"), ("access", "key"),
     ("auth", "key"), ("auth", "header"), ("signing", "key"), ("encryption", "key"),
     ("session", "id"), ("session", "key")}
)
_COUNT_WORDS = frozenset(
    "max min count num number n len length total limit index idx pos position size used "
    "usage per".split()
)
# Words that make a name describe a secret rather than hold one.
_ABOUT_WORDS = frozenset(
    "url uri path file dir name type kind host endpoint expiry expires ttl algorithm field "
    "header prefix env var".split()
)
_COMMON_VALUES = frozenset(
    "true false none null yes no on off password passwd secret changeme change-me default "
    "required optional disabled enabled testing development production staging localhost "
    "example undefined placeholder anonymous username postgres administrator password1 "
    "password123 unauthorized forbidden incorrect redacted missing <masked> <hidden>".split()
)
# Alternatives start with literals so that the regex engine can skip quickly;
# the character before a match is checked in _mask_shape.
_SHAPES = re.compile(
    r"""
      [bB](?:earer|EARER|asic|ASIC)[ \t]+(?=[\w\-.+/=~]{0,200}(?:\d|[a-z][A-Z]|=))[\w\-.+/=~]{12,}
    | sk-(?=[\w\-]{0,80}\d|[A-Za-z0-9]{20})[\w\-]{12,}
    | [sr]k_(?:live|test)_[A-Za-z0-9]{16,}
    | AIza[\w\-]{30,}
    | A(?:KIA|SIA)[0-9A-Z]{16}(?![0-9A-Za-z])
    | glpat-[\w\-.]{16,}
    | gh[pousr]_[A-Za-z0-9]{16,}
    | github_pat_\w{20,}
    | xox[a-z]-[\w\-]{10,}
    | eyJ[\w\-.+/=]{12,}
    | npm_[A-Za-z0-9]{30,}
    | pypi-[\w\-]{30,}
    | hf_[A-Za-z0-9]{30,}
    | -----BEGIN[ ](?:[A-Z0-9]+[ ]){0,3}PRIVATE[ ]KEY-----
      (?=(?:\\[nr]|[\s"'+\\])*(?:Proc-Type|[A-Za-z0-9+/=]{16}))
      (?: [A-Za-z0-9+/=\s"'\\,:\-]{0,20000}?-----END[ ](?:[A-Z0-9]+[ ]){0,3}PRIVATE[ ]KEY-----
        | (?:(?:\\[nr]|[\s"'])*[A-Za-z0-9+/=]{16,})+ )
    | ://(?P<login>[^/\s:@"'<>]*:[^/\s"'<>]+)(?=@)
    """,
    re.VERBOSE,
)
_PLACEHOLDER = re.compile(r"\{[^{}]*\}|%s|%\(|\$\{|\$\w+:")
_PAIR = re.compile(
    r"""(?<![\w\-])(?P<name>[A-Za-z_][\w\-]{1,60})(?P<key_quote>\\?["'])?
        (?P<sep>[ \t]{0,3}(?:==?|:)[ \t]{0,3})
        (?:(?P<quote>\\?["'])(?P<quoted>.*?)(?P=quote)|(?P<bare>[^\s,;&"'}\])]+))""",
    re.VERBOSE,
)
_PAIR_HINTS = ("passw", "secret", "token", "key", "auth", "pwd", "credential", "cookie",
               "passphrase", "session")
_LITERALS = frozenset({"none", "null", "true", "false", "...", MASK, ""})
_CALL = re.compile(r"[A-Za-z_][\w.]*\(")
_MASKED = re.compile(r"<masked(?:#[0-9a-f]{8})?>")
_NUMERIC = re.compile(r"[-+]?[\d.]+")
_ADDRESS = re.compile(r"(?<= at )0x[0-9A-Fa-f]{6,}")

_name_cache: dict[str, tuple[bool, bool]] = {}


def _classify_name(name: str) -> tuple[bool, bool]:
    """Return (is secret, is a count of something) for a variable-like name."""
    known = _name_cache.get(name)
    if known is not None:
        return known
    words = [w.lower() for w in _WORDS.findall(name[:200])]
    # A bare "tokens" is nearly always a lexer's or tokenizer's output.
    secret = words != ["tokens"] and (
        not _SECRET_WORDS.isdisjoint(words)
        or not _SECRET_PAIRS.isdisjoint(zip(words, words[1:]))
        or any(w.endswith(("password", "passwd", "apikey")) for w in words)
    )
    result = secret, not _COUNT_WORDS.isdisjoint(words)
    if len(_name_cache) > 20_000:
        _name_cache.clear()
    _name_cache[name] = result
    return result


def is_secret_name(name: str) -> bool:
    return _classify_name(name)[0]


def _is_path(text: str) -> bool:
    if not re.match(r"~|\.{0,2}[\\/]|[A-Za-z]:[\\/]", text):
        return False
    try:
        full = os.path.expanduser(text)
        parent = os.path.dirname(full)
        return os.path.exists(full) or (
            len(parent.strip("\\/")) > 2 and os.path.exists(parent))
    except (OSError, ValueError):
        return False


def _memorable(value: str, name: str) -> bool:
    """Is this secret distinctive enough to be masked wherever it appears?

    Masking a common word everywhere would hide real differences.
    """
    size = len(value)
    if not 6 <= size <= 8192 or value.lower() in _COMMON_VALUES:
        return False
    words = [w.lower() for w in _WORDS.findall(name[:200])]
    if words and words[-1] in _ABOUT_WORDS:
        return False
    if words == ["token"] and size < 16 and not any(c.isdigit() for c in value):
        return False  # a parser's token, such as "identifier"
    if value.isalpha() or value.isdigit():
        return size >= 8
    if " " in value and size < 12:
        return False
    return not _is_path(value)


def _environment_secrets() -> set[str]:
    found = set()
    for name, value in list(os.environ.items()):
        if name in ("PWD", "OLDPWD"):
            continue
        if (is_secret_name(name) or name.upper().endswith("_PASS")) and _memorable(value, name):
            found.add(value)
        elif "://" in value:
            for match in _SHAPES.finditer(value):
                password = (match["login"] or "").partition(":")[2]
                if _memorable(password, ""):
                    found.add(password)
    return found


def _by_length(secrets) -> tuple[str, ...]:
    # Longest first, in case one secret contains another.
    return tuple(sorted(secrets, key=lambda s: (-len(s), s)))


def _plain(value: str) -> str:
    return MASK


def _mask_shape(match: re.Match, hide=_plain) -> str:
    text, start = match[0], match.start()
    if match["login"] is not None:
        return text if _PLACEHOLDER.search(text) else "://" + hide(match["login"])
    if start and match.string[start - 1].isalnum() and text[0] != "-":
        # After "\\n" in escaped text the "n" is not part of a word.
        if match.string[max(start - 2, 0):start] not in ("\\n", "\\r", "\\t"):
            return text
    return hide(text) + "\n" * text.count("\n")


def _mask_pair(match: re.Match, hide=_plain) -> str:
    name = match["name"]
    secret, count = _classify_name(name)
    if not secret:
        return match[0]
    value = match["bare"] if match["quoted"] is None else match["quoted"]
    if (value.lower() in _LITERALS or _MASKED.fullmatch(value) or value == name or _CALL.match(value)
            or (count and _NUMERIC.fullmatch(value))):
        return match[0]
    if not match["key_quote"]:
        # Prose such as "unexpected token: foo" or "password: too short".
        doubtful = name.lower() == "token" or (":" in match["sep"] and match["quoted"] is None)
        if doubtful and not _memorable(value, name):
            return match[0]
    quote = match["quote"] or ""
    return f"{name}{match['key_quote'] or ''}{match['sep']}{quote}{hide(value)}{quote}"


def _mask_known(text: str, known, hide=_plain) -> str:
    for secret in known:
        if secret in text:
            text = text.replace(secret, hide(secret) + "\n" * secret.count("\n"))
    return text


def _mask_text(text: str, known, hide=_plain, shape=_mask_shape, pair=_mask_pair) -> str:
    """Known secrets, token shapes, key=value pairs and memory addresses.

    `shape` and `pair` are the callbacks bound to `hide`, prepared by the caller.
    """
    text = _mask_known(text, known, hide)
    if len(text) > 7:
        text = _SHAPES.sub(shape, text)
        if "=" in text or ":" in text:
            lower = text.lower()
            if any([hint in lower for hint in _PAIR_HINTS]):
                text = _PAIR.sub(pair, text)
        if " at 0x" in text:
            text = _ADDRESS.sub("0x...", text)
    return text


def _mask_source(text: str, known) -> str:
    """For source code: keeps the line count and leaves ordinary code alone."""
    return _SHAPES.sub(_mask_shape, _mask_known(text, known))


def scrub(text: str) -> str:
    """Mask likely secrets and memory addresses in arbitrary text.

    Knows the values of secret-looking environment variables of this process.
    The number of lines does not change.
    """
    return _mask_text(text, _by_length(_environment_secrets()))


# --------------------------------------------------------------- rendering


def _digest(text: str) -> str:
    return hashlib.blake2b(text.encode("utf-8", "surrogatepass"), digest_size=4).hexdigest()


def _head(text: str, size: int) -> str:
    """The start of `text`, without cutting a mask in half."""
    start = text.rfind("<masked", max(size - 17, 0), size)
    if start >= 0 and text.find(">", start, size) < 0:
        size = start
    return text[:size]


def _path_regex(path: str) -> str:
    # Matches either separator, doubled or not, so escaped text works too.
    parts = [re.escape(p) for p in re.split(r"[\\/]+", path.rstrip("\\/"))]
    return r"[\\/]+".join(parts)


_NUMBERS = frozenset({int, float, bool, type(None)})
_PLAIN = frozenset({float, bool, type(None), type(...), type(NotImplemented), complex, range})
# Immutable and self-contained: the same object always has the same text.
_ATOMS = _PLAIN | {int, str, bytes}
# Compared by name, so that recording does not import modules the test did not.
_REPR_SAFE = frozenset(
    {("decimal", "Decimal"), ("fractions", "Fraction"), ("uuid", "UUID"),
     ("zoneinfo", "ZoneInfo"), ("datetime", "date"), ("datetime", "timedelta"),
     ("datetime", "timezone"), ("re", "Pattern")}
)
_PATHS = (pathlib.PurePosixPath, pathlib.PureWindowsPath)
_ATTR_TYPES = (types.SimpleNamespace, collections.UserDict, collections.UserList,
               collections.UserString)
_FUNCTIONS = (types.FunctionType, types.BuiltinFunctionType, types.MethodDescriptorType,
              types.WrapperDescriptorType, types.MethodWrapperType)
_FRAMED = (types.GeneratorType, types.CoroutineType, types.AsyncGeneratorType)
_OPAQUE_ROOTS = frozenset({"_pytest", "pytest", "pluggy", "whenbroke"})
_TESTCASE_NOISE = frozenset(
    {"_testMethodName", "_testMethodDoc", "_outcome", "_result", "_cleanups", "_subtest",
     "_type_equality_funcs"}
)
_HEAP_TYPE = 1 << 9


def _named(kind: type) -> tuple[str, str]:
    return kind.__module__, kind.__name__


class Renderer:
    """Bounded, deterministic text for arbitrary objects."""

    def __init__(self, roots=(), tmp_dirs=(), is_project_file=lambda path: False,
                 mask_key: str = ""):
        self._is_project_file = is_project_file
        self._subs: list[tuple[re.Pattern, str]] = []
        flags = re.IGNORECASE if os.name == "nt" else 0

        def sub(pattern: str, replacement: str) -> None:
            self._subs.append((re.compile(pattern, flags), replacement))

        def usable(paths):
            unique = {os.path.abspath(p) for p in paths} | {os.path.realpath(p) for p in paths}
            return sorted((p for p in unique if len(p.strip("\\/")) > 2), key=len, reverse=True)

        for path in usable(roots):
            sub(_path_regex(path) + r"(?![\w\-])", "<root>")
        for path in usable(tmp_dirs):
            sub(_path_regex(path) + r"(?![\w\-])", "<tmp>")
        for path in usable([tempfile.gettempdir()]):
            base = _path_regex(path) + r"[\\/]+"
            sub(base + r"pytest-of-[^\\/]+[\\/]+pytest-\d+", "<tmp>")
            sub(base + r"tmp[a-z0-9_]{8}(?![\w\-])", "<tmp>/tmp*")
        self._key = mask_key.encode()
        self._shape = functools.partial(_mask_shape, hide=self.hide)
        self._pair = functools.partial(_mask_pair, hide=self.hide)
        self._raw = False  # rendering a value that will only be digested
        self._masks: dict[str, str] = {}
        self._secrets: set[str] = set()
        self._known: tuple[str, ...] = ()
        self._long: dict[str, str] = {}
        self._strings: dict[str, str] = {}
        self._handlers: dict[int, tuple[type, object]] = {}
        self._layouts: dict[int, tuple[type, tuple]] = {}
        self._budget = 0
        self._active: set[int] = set()
        self.read_environment()

    # -- entry points

    def value(self, obj, name: str | None = None) -> str:
        """Text for `obj`. Never raises an ordinary exception."""
        try:
            if name is not None:
                masked = self._masked(name, obj)
                if masked is not None:
                    return masked
            self._budget = MAX_NODES
            self._active.clear()
            return self._fit(self._render(obj, 0))
        except Exception:
            return f"<unreadable {type(obj).__name__}>"

    def exception(self, exc: BaseException) -> str:
        """"Type: message", or just "Type" when there is no message."""
        name = type(exc).__name__
        try:
            message = self.message(exc)
        except Exception:
            message = "<unreadable message>"
        return f"{name}: {message}" if message else name

    def message(self, exc: BaseException, limit: int = MAX_TEXT) -> str:
        args = BaseException.args.__get__(exc)
        method = next(vars(t)["__str__"] for t in type(exc).__mro__ if "__str__" in vars(t))
        # Only the __str__ of the interpreter, stdlib or pytest is called, and
        # only when it cannot reach a user object through args.
        trusted = not isinstance(method, types.FunctionType) or (
            method.__module__.partition(".")[0] in _OPAQUE_ROOTS | sys.stdlib_module_names)
        if trusted and all(type(a) in _ATOMS for a in args):
            text = self.clean(str(exc)[:DIGEST_CHARS])
        else:
            self._budget = MAX_NODES
            self._active.clear()
            attrs = self._attributes(exc, type(exc))
            text = ", ".join([self._render(a, 1) for a in islice(args, MAX_ITEMS)]
                             + self._pairs(attrs, 1))
        return self._fit(text, limit)

    def clean(self, text: str) -> str:
        """Mask secrets and replace text that differs between identical runs."""
        if not self._raw:
            text = _mask_text(text, self._known, self.hide, self._shape, self._pair)
        elif " at 0x" in text:
            text = _ADDRESS.sub("0x...", text)
        return self._shorten_paths(text)

    def _shorten_paths(self, text: str) -> str:
        if len(text) > 7 and ("/" in text or "\\" in text):
            for pattern, replacement in self._subs:
                text = pattern.sub(replacement, text)
        return text

    # -- secrets

    def hide(self, value: str) -> str:
        """The mask for a secret string.

        With a key it carries a keyed digest, so that two runs with the same
        key show whether they had the same value without showing the value.
        """
        if not self._key:
            return MASK
        known = self._masks.get(value)
        if known is None:
            text = value
            if len(text) > DIGEST_CHARS:
                text = f"{len(text)}:{text[:DIGEST_CHARS]}{text[-1000:]}"
            text = self._shorten_paths(text)
            mark = hmac.digest(self._key, text.encode("utf-8", "surrogatepass"), "sha256")
            known = f"<masked#{mark.hex()[:8]}>"
            if len(value) <= 8192:
                if len(self._masks) > 1000:
                    self._masks.clear()
                self._masks[value] = known
        return known

    def _hide_object(self, obj) -> str:
        """Like hide(), for anything. Digests the same bounded text we would show."""
        kind = type(obj)
        if not self._key:
            return MASK
        if kind is str:
            return self.hide(obj)
        if kind is bytes and len(obj) <= 8192:
            return self.hide(obj.decode("latin-1"))
        # Start afresh, so that the digest does not depend on the surroundings.
        budget, active = self._budget, self._active
        self._budget, self._active, self._raw = MAX_NODES, set(), True
        try:
            text = self._render(obj, 0)
        except Exception:
            text = f"<unreadable {kind.__name__}>"
        finally:
            used = MAX_NODES - max(self._budget, 0)
            self._budget, self._active, self._raw = budget - used, active, False
        return self.hide("\0" + text)

    def _secret_type(self, inner, obj, kind, depth) -> str:
        return inner(obj, kind, depth) if self._raw else self._hide_object(obj)

    @property
    def known_secrets(self) -> tuple[str, ...]:
        return self._known

    def read_environment(self) -> None:
        """Learn secrets from the environment, which a test may have changed."""
        self._add_secrets(_environment_secrets())

    def _learn(self, value: str, name: str) -> None:
        if value not in self._secrets and len(self._secrets) < 200 and _memorable(value, name):
            self._add_secrets({value})

    def _add_secrets(self, values: set[str]) -> None:
        if not values <= self._secrets:
            self._secrets |= values
            self._known = _by_length(self._secrets)
            self._strings.clear()
            self._long.clear()

    # -- helpers

    @staticmethod
    def _fit(text: str, limit: int = MAX_TEXT) -> str:
        if len(text) <= limit:
            return text
        return f"{_head(text, limit - 40)}...(len={len(text)}, #{_digest(text)})"

    def _masked(self, name: str, obj) -> str | None:
        secret, count = _classify_name(name)
        if not secret or obj is None or self._raw:
            return None
        kind = type(obj)
        if kind is bool or (count and kind in (int, float)):
            return None
        # Also hide it where it shows up under another name.
        if kind is str:
            self._learn(obj, name)
        elif kind is bytes and len(obj) <= 8192:
            self._learn(obj.decode("latin-1"), name)
        return self._hide_object(obj)

    def _render(self, obj, depth: int) -> str:
        kind = type(obj)
        if kind is str:
            return self._str(obj)
        if kind is int:
            return self._int(obj)
        if kind in _PLAIN:
            return repr(obj)
        self._budget -= 1
        if self._budget < 0:
            return "..."
        known = self._handlers.get(id(kind))
        if known is None:
            known = self._handlers[id(kind)] = (kind, self._pick(kind))
        key = id(obj)
        if key in self._active:
            return f"<cycle {kind.__name__}>"
        self._active.add(key)
        try:
            return known[1](obj, kind, depth)
        finally:
            self._active.discard(key)

    def _pick(self, kind: type, check_name: bool = True):
        """Choose how to render a type. Decided once per type."""
        if _named(kind) in _REPR_SAFE:
            return lambda o, k, d: self._fit(self.clean(repr(o)))
        if kind in (datetime.datetime, datetime.time):
            return self._datetime
        if kind.__module__ in ("pathlib", "pathlib._local") and issubclass(kind, _PATHS):
            return lambda o, k, d: f"{k.__name__}({self._str(str(o))})"
        if kind in (io.StringIO, io.BytesIO):
            return lambda o, k, d: f"{k.__name__}({self._render(o.getvalue(), d + 1)})"
        if kind is functools.partial:
            return self._partial
        if check_name and "Secret" in _WORDS.findall(kind.__name__):
            return functools.partial(self._secret_type, self._pick(kind, False))
        mro = kind.__mro__
        if enum.Enum in mro:
            return self._enum
        if type in mro:
            return lambda o, k, d: self.clean(f"<class {o.__module__}.{o.__qualname__}>")
        if types.ModuleType in mro:
            return lambda o, k, d: f"<module {vars(o).get('__name__')}>"
        if kind in _FUNCTIONS:
            return lambda o, k, d: f"<function {o.__qualname__}>"
        if kind is types.MethodType:
            return lambda o, k, d: f"<method {getattr(o.__func__, '__qualname__', '?')}>"
        if kind in _FRAMED:
            return lambda o, k, d: f"<{k.__name__} {o.__qualname__}>"
        if ("unittest.mock", "NonCallableMock") in map(_named, mro):
            return self._mock
        if BaseException in mro:
            return lambda o, k, d: f"{k.__name__}({self.message(o)})"
        for base, handler in (
            (str, self._scalar), (int, self._scalar), (float, self._scalar),
            (bytes, self._bytes), (bytearray, self._bytes),
            (tuple, self._tuple), (list, self._list), (collections.deque, self._list),
            (set, self._set), (frozenset, self._set), (dict, self._dict),
        ):
            if base in mro:
                return functools.partial(handler, base)
        if kind in (type({}.keys()), type({}.values()), type({}.items())):
            return lambda o, k, d: self._sequence(
                k.__name__ + "([", list(islice(o, DIGEST_ITEMS)), len(o), "])", d)
        if self._is_opaque(kind):
            return lambda o, k, d: f"<{k.__module__}.{k.__name__}>"
        if issubclass(kind, _ATTR_TYPES):
            return self._object
        if kind is array.array or not kind.__flags__ & _HEAP_TYPE or kind.__module__.partition(".")[0] == "numpy":
            return self._native
        return self._object

    def _is_opaque(self, kind: type) -> bool:
        """Library internals (loggers, sockets, pytest objects) are noise."""
        if kind is array.array or issubclass(kind, _ATTR_TYPES):
            return False
        module = kind.__module__
        root = module.partition(".")[0]
        if kind.__name__ == "Namespace" and module == "argparse":
            return False
        if root in _OPAQUE_ROOTS:
            return True
        if root not in sys.stdlib_module_names or root == "builtins":
            return False
        # A project may have its own module called e.g. "queue".
        file = getattr(sys.modules.get(module), "__dict__", {}).get("__file__")
        return not (isinstance(file, str) and self._is_project_file(file))

    # -- one method per family of types

    def _str(self, obj: str) -> str:
        known = None if self._raw else (
            self._strings if len(obj) <= MAX_STR else self._long).get(obj)
        if known is not None:
            return known
        if len(obj) <= DIGEST_CHARS:
            text = self.clean(obj)
            size = len(text)
        else:
            text = self.clean(obj[:DIGEST_CHARS]) + obj[-1000:]
            size = len(obj)
        if len(text) > MAX_STR:
            text = f"{_head(text, MAX_STR - 40)!r}...(len={size}, #{_digest(text)})"
        else:
            text = repr(text)
        if self._raw:
            return text
        if len(obj) <= MAX_STR:
            if len(self._strings) > 4096:
                self._strings.clear()
            self._strings[obj] = text
        elif len(obj) <= 1_000_000:
            if len(self._long) > 64:
                self._long.clear()
            self._long[obj] = text
        return text

    @staticmethod
    def _int(obj: int) -> str:
        bits = obj.bit_length()
        if bits <= 512:
            return repr(obj)
        return f"<int bits={bits} #{_digest(hex(obj))}>"

    def _scalar(self, base, obj, kind, depth) -> str:
        return f"{kind.__name__}({self._render(base.__getnewargs__(obj)[0], depth + 1)})"

    def _bytes(self, base, obj, kind, depth) -> str:
        size = base.__len__(obj)
        raw = bytes(base.__getitem__(obj, slice(0, DIGEST_CHARS)))
        # latin-1 maps bytes to characters one to one, so masking works.
        text = repr(self.clean(raw.decode("latin-1")).encode("latin-1", "replace"))
        if len(text) > MAX_STR:
            text = f"{_head(text, MAX_STR - 40)}'...(len={size}, #{_digest(text)})"
        return text if kind is bytes else f"{kind.__name__}({text})"

    def _datetime(self, obj, kind, depth) -> str:
        zone = obj.tzinfo
        if zone is None or _named(type(zone)) in _REPR_SAFE:
            return repr(obj)
        return f"{obj.replace(tzinfo=None)!r} tz=<{type(zone).__name__}>"

    def _enum(self, obj, kind, depth) -> str:
        attrs = object.__getattribute__(obj, "__dict__")
        name = attrs.get("_name_")
        if type(name) is str:
            return f"{kind.__name__}.{name}"
        return f"{kind.__name__}({self._render(attrs.get('_value_'), depth + 1)})"

    def _mock(self, obj, kind, depth) -> str:
        attrs = object.__getattribute__(obj, "__dict__")
        shown = [(label, attrs[key]) for label, key in
                 (("name", "_mock_name"), ("call_count", "_mock_call_count"))
                 if attrs.get(key)]
        returned = attrs.get("_mock_return_value")
        if type(returned) in _ATOMS and returned is not None:
            shown.append(("return_value", returned))
        return f"{kind.__name__}({', '.join(self._pairs(shown, depth))})"

    def _partial(self, obj, kind, depth) -> str:
        parts = [self._render(item, depth + 1) for item in (obj.func, *obj.args[:MAX_ITEMS])]
        return f"partial({', '.join(parts + self._pairs(list(obj.keywords.items()), depth))})"

    def _sequence(self, start: str, items: list, size: int, end: str, depth: int) -> str:
        """`items` may be only the first DIGEST_ITEMS of `size`."""
        if depth >= MAX_DEPTH and size:
            return f"{start}...(len={size}){end}"
        parts = []
        for item in items[:MAX_ITEMS]:
            if self._budget <= 0:
                break
            parts.append(self._render(item, depth + 1))
        rest = size - len(parts)
        if not rest:
            return f"{start}{', '.join(parts)}{end}"
        tail = items[len(parts):]
        if set(map(type, tail)) <= _NUMBERS:
            try:
                mark = _digest(repr(tail))
            except ValueError:  # an int too long for repr
                mark = ""
        else:
            mark = _digest(", ".join(
                self._render(item, depth + 1) for item in tail[: max(self._budget, 0)]))
        parts.append(f"...(len={size}, #{mark})")
        return f"{start}{', '.join(parts)}{end}"

    def _list(self, base, obj, kind, depth) -> str:
        size = base.__len__(obj)
        if base is list:
            items = list.__getitem__(obj, slice(0, DIGEST_ITEMS))
        else:
            items = list(islice(base.__iter__(obj), DIGEST_ITEMS))
        if kind is list:
            return self._sequence("[", items, size, "]", depth)
        text = self._sequence(f"{kind.__name__}([", items, size, "])", depth)
        return text + self._extra(obj, kind, depth)

    def _tuple(self, base, obj, kind, depth) -> str:
        size = tuple.__len__(obj)
        items = list(tuple.__getitem__(obj, slice(0, DIGEST_ITEMS)))
        if kind is not tuple:
            fields = next((vars(t)["_fields"] for t in kind.__mro__ if "_fields" in vars(t)), None)
            if type(fields) is tuple and len(fields) == size:
                pairs = self._pairs(list(zip(fields, items)), depth)
                return f"{kind.__name__}({', '.join(pairs)})"
            return self._sequence(f"{kind.__name__}((", items, size, "))", depth)
        if size == 2 and type(items[0]) is str:  # a ("password", "...") pair
            masked = self._masked(items[0], items[1])
            if masked is not None:
                return f"({self._str(items[0])}, {masked})"
        return self._sequence("(", items, size, ",)" if size == 1 else ")", depth)

    def _set(self, base, obj, kind, depth) -> str:
        size = base.__len__(obj)
        start, end = ("{", "}") if kind is set and size else (f"{kind.__name__}({{", "})")
        if size <= DIGEST_ITEMS:
            items = list(base.__iter__(obj))
            kinds = set(map(type, items))
            if len(kinds) <= 1 and kinds <= {int, str}:
                return self._sequence(start, sorted(items), size, end, depth)
            if size <= MAX_SET and depth < MAX_DEPTH:
                # Iteration order may vary, so every item gets the same budget.
                left, texts = self._budget, []
                for item in items:
                    self._budget = 20
                    texts.append(self._render(item, depth + 1))
                self._budget = left - size
                texts.sort()
                if size > MAX_ITEMS:
                    texts[MAX_ITEMS:] = [f"...(len={size}, #{_digest(', '.join(texts))})"]
                return f"{start}{', '.join(texts)}{end}"
        return f"{start}...(len={size}){end}"

    def _dict(self, base, obj, kind, depth) -> str:
        base = collections.OrderedDict if collections.OrderedDict in kind.__mro__ else dict
        size = dict.__len__(obj)
        start, end = ("{", "}") if kind is dict else (f"{kind.__name__}({{", "})")
        if depth >= MAX_DEPTH and size:
            return f"{start}...(len={size}){end}"
        parts, shown = [], 0
        for key, item in list(islice(base.items(obj), MAX_DICT)):
            if self._budget <= 0:
                break
            masked = self._masked(key, item) if type(key) is str else None
            text = masked if masked is not None else self._render(item, depth + 1)
            parts.append(f"{self._render(key, depth + 1)}: {text}")
            shown += 1
        if shown > MAX_ITEMS or shown < size:
            mark = _digest(", ".join(parts))
            parts[MAX_ITEMS:] = [f"...(len={size}, #{mark})"]
        text = f"{start}{', '.join(parts)}{end}"
        return text if kind is dict else text + self._extra(obj, kind, depth)

    def _native(self, obj, kind, depth) -> str:
        """C types: use the buffer protocol (arrays) or just name the type."""
        try:
            view = memoryview(obj)
        except (TypeError, ValueError, BufferError):
            return f"<{kind.__name__}>"
        with view:
            head = f"{kind.__name__}(shape={view.shape}, format={view.format!r}"
            if view.nbytes <= DIGEST_CHARS:
                mark = hashlib.blake2b(view.tobytes(), digest_size=4).hexdigest()
                if view.nbytes <= 1024:
                    try:
                        return f"{head}, {view.tolist()!r})"
                    except (NotImplementedError, ValueError):
                        pass
                return f"{head}, #{mark})"
            return f"{head})"

    def _object(self, obj, kind, depth) -> str:
        attrs = self._attributes(obj, kind)
        if depth >= MAX_DEPTH and attrs:
            return f"{kind.__name__}(...)"
        return self.clean(kind.__name__) + f"({', '.join(self._pairs(attrs, depth))})"

    def _extra(self, obj, kind, depth) -> str:
        """Attributes that a subclass of a builtin container adds."""
        if kind in (collections.OrderedDict, collections.defaultdict, collections.Counter,
                    collections.deque):
            return ""
        attrs = self._attributes(obj, kind)
        return f" with {', '.join(self._pairs(attrs, depth))}" if attrs and depth < MAX_DEPTH else ""

    def _layout(self, kind) -> tuple:
        """What is fixed per class: slots, attributes to drop, attributes to hide."""
        slots = [(n, d) for t in reversed(kind.__mro__) for n, d in vars(t).items()
                 if type(d) is types.MemberDescriptorType and t.__flags__ & _HEAP_TYPE
                 and not _is_hidden(n)]
        drop = quiet = frozenset()
        if ("unittest.case", "TestCase") in map(_named, kind.__mro__):
            drop = _TESTCASE_NOISE
        fields = next((vars(t)["__dataclass_fields__"] for t in kind.__mro__
                       if "__dataclass_fields__" in vars(t)), None)
        if type(fields) is dict:
            # repr=False is how authors say "do not print this".
            quiet = {n for n, f in fields.items() if getattr(f, "repr", True) is False}
        return slots, drop, quiet

    def _attributes(self, obj, kind) -> list[tuple[str, object]]:
        known = self._layouts.get(id(kind))
        if known is None:
            known = self._layouts[id(kind)] = (kind, self._layout(kind))
        slots, drop, quiet = known[1]
        found = []
        for name, descriptor in slots:
            try:
                found.append((name, descriptor.__get__(obj)))
            except AttributeError:
                pass
        try:
            attrs = object.__getattribute__(obj, "__dict__")
        except AttributeError:
            attrs = None
        if type(attrs) is dict:
            found += [(n, v) for n, v in list(attrs.items())
                      if type(n) is str and n[:2] != "__" and n not in drop]
        if quiet and not self._raw:
            found = [(n, _HIDDEN if n in quiet else v) for n, v in found]
        return found

    def _pairs(self, pairs: list, depth: int) -> list[str]:
        parts = []
        for name, item in pairs[:MAX_ITEMS]:
            if self._budget <= 0:
                break
            text = "<hidden>" if item is _HIDDEN else self._masked(name, item)
            parts.append(f"{name}={self._render(item, depth + 1) if text is None else text}")
        if len(parts) < len(pairs):
            parts.append(f"...(+{len(pairs) - len(parts)})")
        return parts


_HIDDEN = object()

# --------------------------------------------------------------- recording

_SKIP_DIRS = frozenset(
    {"site-packages", "dist-packages", ".venv", "venv", ".tox", ".nox", ".eggs",
     "node_modules", "__pypackages__"}
)
_HERE = os.path.dirname(os.path.abspath(__file__))
_clock = time.perf_counter  # bound now, in case a test replaces it
_GENERATORS = inspect.CO_GENERATOR
_IMPORTERS = frozenset({"exec_module", "_call_with_frames_removed"})
_MISSING = object()  # stands in for objects we must not keep alive


class _Frame:
    __slots__ = ("code", "id", "file", "func", "seen", "secret")

    def __init__(self, code, id, file):
        self.code = code
        self.id = id
        self.file = file
        self.func = code.co_qualname
        self.seen = {}  # local name -> (object if atomic, text)
        self.secret = is_secret_name(self.func.rpartition(".")[2])


def _is_hidden(name: str) -> bool:
    # "@py_assert1" comes from pytest's assertion rewriting, ".0" from genexprs.
    return name[:1] in ".@" or (name[:2] == "__" and name[-2:] == "__")


class Recorder:
    """Records events of project code on the thread that calls start().

    start() and stop() may be called repeatedly; frame ids stay unique.
    """

    def __init__(self, root, max_events: int = DEFAULT_MAX_EVENTS, tmp_dirs=(),
                 mask_key: str = ""):
        self.root = os.path.abspath(root)
        self.max_events = max_events
        self.events: list[Event] = []
        self.sources: dict[str, str] = {}
        self.warnings: list[str] = []
        self.truncated = False
        self.timed_out = False
        self._spent = 0.0
        self._deadline = 0.0
        self.running = False
        self._roots = {os.path.normcase(p) for p in (self.root, os.path.realpath(root))}
        self._stdlib = os.path.normcase(sysconfig.get_path("stdlib"))
        self._files: dict[str, str | None] = {}
        # Code objects are keyed by id: hashing one is slow, and equal code in
        # two files compares equal. The stored reference keeps the id valid.
        self._codes: dict[int, tuple[types.CodeType, str]] = {}
        self._enabled: list[types.CodeType] = []
        self._enabled_ids: set[int] = set()
        self._frames: dict[int, _Frame] = {}
        self._stack: list[int] = []
        self._muted: list[int] = []
        self._next_id = 0
        self._tool: int | None = None
        self._thread = 0
        self._other_threads = False
        self._swept: tuple[str, ...] = ()
        self.renderer, self._plain_renderer = (
            Renderer([root], tmp_dirs, lambda path: self.relative(path) is not None, key)
            for key in (mask_key, ""))

    @property
    def plain_renderer(self) -> Renderer:
        """For text outside event vars: knows the same secrets, adds no digests."""
        self._plain_renderer._add_secrets(set(self.renderer.known_secrets))
        return self._plain_renderer

    # -- which files count

    def relative(self, filename: str) -> str | None:
        """Path relative to the root, or None when the file is not project code."""
        try:
            return self._files[filename]
        except KeyError:
            result = self._files[filename] = self._relative(filename)
            return result

    def _relative(self, filename: str) -> str | None:
        if not filename or filename[0] == "<":
            return None
        try:
            for path in (os.path.abspath(filename), os.path.realpath(filename)):
                folded = os.path.normcase(path)
                for root in self._roots:
                    prefix = root if root.endswith(os.sep) else root + os.sep
                    if not folded.startswith(prefix):
                        continue
                    parts = path[len(prefix):].split(os.sep)
                    if not _SKIP_DIRS.isdisjoint(parts[:-1]) or not os.path.isfile(path):
                        return None
                    if folded.startswith((self._stdlib + os.sep,
                                          os.path.normcase(_HERE) + os.sep)):
                        return None
                    folder = path[:len(prefix)]
                    for part in parts[:-1]:
                        folder = os.path.join(folder, part)
                        if os.path.isfile(os.path.join(folder, "pyvenv.cfg")):
                            return None
                    return "/".join(parts)
        except (OSError, ValueError):
            pass
        return None

    def _load_source(self, rel: str) -> None:
        path = os.path.join(self.root, *rel.split("/"))
        try:
            with open(path, "rb") as handle:
                encoding = tokenize.detect_encoding(handle.readline)[0]
            with open(path, encoding=encoding, errors="replace") as handle:
                self.sources[rel] = handle.read()
        except (OSError, SyntaxError, LookupError):
            self.sources[rel] = ""

    # -- start and stop

    def start(self) -> bool:
        if self.running or self.truncated:
            return self.running
        monitoring = sys.monitoring
        for tool in (4, 3, 5, 2, 1, 0):
            try:
                monitoring.use_tool_id(tool, "whenbroke")
            except ValueError:
                continue
            break
        else:
            self._warn("No free sys.monitoring slot, so nothing was recorded.")
            return False
        self._tool = tool
        self._thread = threading.get_ident()
        self.renderer.read_environment()
        self._deadline = _clock() + MAX_SECONDS - self._spent
        self._stack.clear()
        self._muted.clear()
        self.running = True
        events = monitoring.events
        try:
            for event, callback in (
                (events.PY_START, self._on_start), (events.PY_RESUME, self._on_resume),
                (events.PY_THROW, self._on_throw), (events.LINE, self._on_line),
                (events.PY_RETURN, self._on_return), (events.PY_YIELD, self._on_yield),
                (events.RAISE, self._on_raise), (events.PY_UNWIND, self._on_unwind),
            ):
                monitoring.register_callback(tool, event, callback)
            # DISABLE is remembered per tool id; an earlier session may have used it.
            monitoring.restart_events()
            monitoring.set_events(
                tool, events.PY_START | events.PY_RESUME | events.PY_THROW
                | events.RAISE | events.PY_UNWIND)
        except BaseException:
            self.stop()
            raise
        return True

    def stop(self) -> None:
        if not self.running:
            return
        self.running = False
        self._spent = MAX_SECONDS - (self._deadline - _clock())
        monitoring, tool = sys.monitoring, self._tool
        events = monitoring.events
        try:
            monitoring.set_events(tool, 0)
            for code in self._enabled:
                monitoring.set_local_events(tool, code, 0)
            for event in (events.PY_START, events.PY_RESUME, events.PY_THROW, events.LINE,
                          events.PY_RETURN, events.PY_YIELD, events.RAISE, events.PY_UNWIND):
                monitoring.register_callback(tool, event, None)
        finally:
            self._enabled.clear()
            self._enabled_ids.clear()
            self._tool = None
            monitoring.free_tool_id(tool)
        if self._other_threads:
            self._warn("Project code also ran in other threads. Only the test's own "
                       "thread was recorded.")

        self._sweep()

    def _sweep(self) -> None:
        """Apply secrets learned late to what was recorded before."""
        self.renderer.read_environment()
        known = self.renderer.known_secrets
        for rel, text in self.sources.items():
            self.sources[rel] = _mask_source(text, _by_length(_environment_secrets()))
        new = [s for s in known if s not in self._swept]
        self._swept = known
        # Recorded text is a repr, in which some characters are escaped.
        forms = {form: s for s in new for form in (repr(s)[1:-1], s)}
        if not forms:
            return
        hide = self.renderer.hide
        ordered = _by_length(forms)
        latest: dict[tuple[int, str], str] = {}
        for event in self.events:
            for name in event.gone:
                latest.pop((event.frame, name), None)
            for name, text in list(event.vars.items()):
                if len(text) > 5:
                    text = _mask_known(text, ordered, lambda form: hide(forms[form]))
                    event.vars[name] = text
                if name[0] != "<":
                    # Learning a secret changed how an unchanged value looks.
                    key = event.frame, name
                    if latest.get(key) == text:
                        del event.vars[name]
                    latest[key] = text

    def __enter__(self) -> Recorder:
        self.start()
        return self

    def __exit__(self, *exc) -> None:
        self.stop()

    def _warn(self, text: str) -> None:
        if text not in self.warnings:
            self.warnings.append(text)

    def _trouble(self, error: Exception) -> None:
        self._warn(f"The recorder missed some steps ({type(error).__name__}).")

    # -- callbacks. An exception here would surface in the user's code, so each
    #    one catches everything. The interpreter does not deliver events for
    #    code that runs inside a callback.

    def _enable(self, code, events) -> None:
        if id(code) not in self._enabled_ids:
            self._enabled_ids.add(id(code))
            self._enabled.append(code)
            sys.monitoring.set_local_events(self._tool, code, events)

    def _enter(self, code):
        """Return the _Frame to push for a starting frame, or None."""
        key = id(code)
        known = self._codes.get(key)
        if known is None:
            rel = self.relative(code.co_filename)
            if rel is None:
                return None
            known = self._codes[key] = (code, rel)
        events = sys.monitoring.events
        self._enable(code, events.LINE | events.PY_RETURN | events.PY_YIELD)
        rel = known[1]
        if rel not in self.sources:
            self._load_source(rel)
        self._next_id += 1
        return _Frame(code, self._next_id, rel)

    def _on_start(self, code, offset):
        if self.truncated or self.relative(code.co_filename) is None:
            return sys.monitoring.DISABLE
        if threading.get_ident() != self._thread:
            self._other_threads = True
            return None
        try:
            frame = sys._getframe(1)
            key = id(frame)
            name = code.co_name
            if name == "__del__" or (name == "<module>" and self._is_import(frame)):
                # Imports are not recorded, nor is anything they call. The same
                # goes for finalizers: the garbage collector runs them at
                # unpredictable moments, inside whatever happens to be running.
                self._muted.append(key)
                self._enable(code, sys.monitoring.events.PY_RETURN)
                self._frames.pop(key, None)
                return None
            if self._muted:
                self._frames.pop(key, None)
                return None
            state = self._enter(code)
            self._frames[key] = state
            self._stack.append(key)
            count = code.co_argcount + code.co_kwonlyargcount
            count += bool(code.co_flags & inspect.CO_VARARGS)
            count += bool(code.co_flags & inspect.CO_VARKEYWORDS)
            values = frame.f_locals
            changed = {}
            for name in code.co_varnames[:count]:
                if name in values and not _is_hidden(name):
                    self._note(state, name, values[name], changed)
            self._emit("call", code.co_firstlineno, state, changed)
        except Exception as error:
            self._trouble(error)

    @staticmethod
    def _is_import(frame) -> bool:
        caller = frame.f_back
        return caller is not None and caller.f_code.co_name in _IMPORTERS

    def _on_resume(self, code, offset):
        if self.truncated or self.relative(code.co_filename) is None:
            return sys.monitoring.DISABLE
        self._reenter(code, sys._getframe(1))

    def _on_throw(self, code, offset, exc):
        if not self.truncated and self.relative(code.co_filename) is not None:
            self._reenter(code, sys._getframe(1))

    def _reenter(self, code, frame):
        if threading.get_ident() != self._thread:
            self._other_threads = True
            return
        if self._muted:
            return
        try:
            key = id(frame)
            state = self._frames.get(key)
            if state is None or state.code is not code:
                # Started before recording began: pick it up from here.
                state = self._frames[key] = self._enter(code)
            elif id(code) not in self._enabled_ids:
                self._enter(code)
            self._stack.append(key)
        except Exception as error:
            self._trouble(error)

    def _on_line(self, code, line):
        if self.truncated:
            return sys.monitoring.DISABLE
        if threading.get_ident() != self._thread:
            return None
        frame = sys._getframe(1)
        state = self._frames.get(id(frame))
        if state is None or state.code is not code:
            return None
        try:
            changed = {}
            gone = self._diff(state, frame.f_locals, changed)
            self._emit("line", line, state, changed, gone)
        except Exception as error:
            self._trouble(error)

    def _on_return(self, code, offset, value):
        if self.truncated:
            return sys.monitoring.DISABLE
        if threading.get_ident() != self._thread:
            return None
        frame = sys._getframe(1)
        self._finish(code, frame, "return", "<return>", value)
        self._pop(id(frame), drop=True)

    def _on_yield(self, code, offset, value):
        if self.truncated:
            return sys.monitoring.DISABLE
        if threading.get_ident() != self._thread:
            return None
        frame = sys._getframe(1)
        # Coroutines yield event loop plumbing, which is noise.
        if code.co_flags & _GENERATORS:
            self._finish(code, frame, "line", "<yield>", value)
        self._pop(id(frame), drop=False)

    def _finish(self, code, frame, kind, label, value):
        state = self._frames.get(id(frame))
        if state is None or state.code is not code:
            return
        try:
            changed = {}
            gone = self._diff(state, frame.f_locals, changed)
            render = self.renderer
            changed[label] = (render.value(value, "secret") if state.secret
                              else render.value(value))
            self._emit(kind, frame.f_lineno, state, changed, gone)
        except Exception as error:
            self._trouble(error)

    def _on_raise(self, code, offset, exc):
        # Cannot be disabled and fires for every foreign exception: leave fast.
        if self.truncated or id(code) not in self._enabled_ids:
            return
        if threading.get_ident() != self._thread:
            return
        frame = sys._getframe(1)
        state = self._frames.get(id(frame))
        if state is None or state.code is not code or type(exc) is GeneratorExit:
            return
        try:
            changed = {}
            gone = self._diff(state, frame.f_locals, changed)
            changed["<exception>"] = self.renderer.exception(exc)
            self._emit("raise", frame.f_lineno, state, changed, gone)
        except Exception as error:
            self._trouble(error)

    def _on_unwind(self, code, offset, exc):
        if threading.get_ident() != self._thread:
            return
        if self._muted or id(code) in self._enabled_ids:
            self._pop(id(sys._getframe(1)), drop=True)

    def _pop(self, key: int, drop: bool) -> None:
        if self._muted:
            if self._muted[-1] == key:
                self._muted.pop()
            return
        stack = self._stack
        if key in stack:
            while stack.pop() != key:
                pass
        if drop:
            self._frames.pop(key, None)

    # -- values

    def _note(self, state, name, value, changed) -> None:
        text = self.renderer.value(value, name)
        old = state.seen.get(name)
        if old is None or old[1] != text:
            changed[name] = text
        # Holding a mutable object would change when the program frees it.
        state.seen[name] = (value if type(value) in _ATOMS else _MISSING, text)

    def _diff(self, state, values, changed) -> list[str]:
        """Fill `changed` with new or different locals; return deleted ones."""
        seen = state.seen
        count = 0
        for name, value in list(values.items()):
            if _is_hidden(name):
                continue
            count += 1
            old = seen.get(name)
            if old is not None and old[0] is value:
                continue
            self._note(state, name, value, changed)
        if count == len(seen):
            return []
        gone = [name for name in seen if name not in values]
        for name in gone:
            del seen[name]
        return gone

    def _emit(self, kind, line, state, changed, gone=()) -> None:
        size = len(self.events)
        if size >= self.max_events:
            self.truncated = True
            return
        if not size % 256 and _clock() > self._deadline:
            self.truncated = self.timed_out = True
            self._warn(f"Recording stopped after {MAX_SECONDS:.0f} seconds.")
            return
        self.events.append(Event(kind, state.file, line, state.func, state.id,
                                 max(len(self._stack) - 1, 0), changed, list(gone)))
