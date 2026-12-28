"""Find the first meaningful difference between a passing and a failing trace.

The two traces come from different versions of the code, so the comparison works
in layers:

1. Files, functions and lines are mapped between versions from their sources.
2. Frame activations are aligned as a tree. Within a pair of frames, executed
   lines and calls form one token sequence, aligned with a bounded diff. Calls
   to functions that exist on one side only (extracted helpers) are inlined.
3. Walking the aligned pairs in execution order yields candidate differences.
   Each gets a rank, so refactoring and noise never outrank a real difference.
   The earliest candidate of the best rank is reported.
"""

from __future__ import annotations

import ast
import re
from bisect import bisect_left, bisect_right
from collections import Counter
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Container, Iterator, NamedTuple

from .model import Comparison, Divergence, Event, Trace

MAX_OTHERS = 20
_MAX_CANDIDATES = 5000
_MAX_EDITS = 80  # edit distance explored before the diff commits and restarts

# Candidate ranks, best first.
_REAL = 0
_EDITED = 1  # different route or calls, but through edited code
_SYMPTOM = 2  # only the test's own assertion failing
_CONTAINED = 3  # differs inside a function that still returned the same value
_STRUCTURAL = 4  # code that exists in one version only
_NOISE = 5  # looks nondeterministic

Loc = tuple[str, int]


# --- sequence alignment ----------------------------------------------------


def _match(a: list, b: list) -> list[tuple[int, int]]:
    """Increasing index pairs of equal tokens; near-linear, not always optimal."""
    out: list[tuple[int, int]] = []
    work = [(list(range(len(a))), list(range(len(b))), 0)]
    while work:
        ia, ib, level = work.pop()
        # Tokens the other side lacks are dropped before trimming, so inserted
        # code cannot shift which loop iteration the first mismatch lands on.
        for _ in range(6):
            seen_a, seen_b = {a[i] for i in ia}, {b[j] for j in ib}
            ia = [i for i in ia if a[i] in seen_b]
            ib = [j for j in ib if b[j] in seen_a]
            n = min(len(ia), len(ib))
            k = 0
            while k < n and a[ia[k]] == b[ib[k]]:
                out.append((ia[k], ib[k]))
                k += 1
            if not k:
                break
            ia, ib = ia[k:], ib[k:]
        k = 0
        n = min(len(ia), len(ib))
        while k < n and a[ia[-1 - k]] == b[ib[-1 - k]]:
            out.append((ia[-1 - k], ib[-1 - k]))
            k += 1
        if k:
            ia, ib = ia[:-k], ib[:-k]
        if not ia or not ib:
            continue
        anchors = _anchors(a, b, ia, ib) if level < 8 else []
        if not anchors:
            _bounded_diff(a, b, ia, ib, out)
            continue
        pa = pb = 0
        for x, y in anchors:
            out.append((ia[x], ib[y]))
            work.append((ia[pa:x], ib[pb:y], level + 1))
            pa, pb = x + 1, y + 1
        work.append((ia[pa:], ib[pb:], level + 1))
    out.sort()
    return out


def _anchors(a: list, b: list, ia: list[int], ib: list[int]) -> list[tuple[int, int]]:
    """Longest increasing chain of tokens that occur exactly once per side."""
    count_a = Counter(a[i] for i in ia)
    count_b = Counter(b[j] for j in ib)
    where = {b[j]: y for y, j in enumerate(ib) if count_b[b[j]] == 1}
    pairs = [
        (x, where[a[i]])
        for x, i in enumerate(ia)
        if count_a[a[i]] == 1 and a[i] in where
    ]
    tails: list[int] = []
    tail_at: list[int] = []
    back = [-1] * len(pairs)
    for p, (_, y) in enumerate(pairs):
        t = bisect_left(tails, y)
        if t == len(tails):
            tails.append(y)
            tail_at.append(p)
        else:
            tails[t] = y
            tail_at[t] = p
        back[p] = tail_at[t - 1] if t else -1
    chain = []
    p = tail_at[-1] if tail_at else -1
    while p >= 0:
        chain.append(pairs[p])
        p = back[p]
    chain.reverse()
    return chain


def _bounded_diff(
    a: list, b: list, ia: list[int], ib: list[int], out: list[tuple[int, int]]
) -> None:
    """Myers' greedy diff, committing to the best prefix every _MAX_EDITS edits."""
    sa, sb = [a[i] for i in ia], [b[j] for j in ib]
    n, m = len(sa), len(sb)
    x0 = y0 = 0
    while x0 < n and y0 < m:
        v = {1: 0}
        history: list[dict[int, int]] = []
        best = (-1, 0, 0)  # progress, k, d
        done = False
        for d in range(_MAX_EDITS + 1):
            history.append(dict(v))
            for k in range(-d, d + 1, 2):
                if k == -d or (k != d and v.get(k - 1, -1) < v.get(k + 1, -1)):
                    x = v.get(k + 1, -1)
                else:
                    x = v.get(k - 1, -1) + 1
                y = x - k
                if x < 0 or y < 0 or x0 + x > n or y0 + y > m:
                    v[k] = -(10**9)
                    continue
                while x0 + x < n and y0 + y < m and sa[x0 + x] == sb[y0 + y]:
                    x += 1
                    y += 1
                v[k] = x
                if x + y > best[0]:
                    best = (x + y, k, d)
                if x0 + x == n and y0 + y == m:
                    best = (x + y, k, d)
                    done = True
                    break
            if done:
                break
        progress, k, d = best
        x = (progress + k) // 2
        y = x - k
        end = (x, y)
        while d >= 0:
            v = history[d]
            if d == 0:
                px, py = 0, 0
            else:
                if k == -d or (k != d and v.get(k - 1, -1) < v.get(k + 1, -1)):
                    k += 1
                else:
                    k -= 1
                px = v[k]
                py = px - k
            while x > px and y > py:
                x -= 1
                y -= 1
                out.append((ia[x0 + x], ib[y0 + y]))
            x, y = px, py
            d -= 1
        if done or end == (0, 0):
            return
        x0 += end[0]
        y0 += end[1]


# --- source code -----------------------------------------------------------


@dataclass
class _Function:
    file: str
    name: str
    start: int
    end: int
    node: ast.AST | None = None


class _Statement:
    """A simple statement, or the header of a compound one, with its lines."""

    __slots__ = ("start", "end", "nodes", "_dump", "_reads")

    def __init__(self, start: int, end: int, node: ast.AST):
        self.start = start
        self.end = end
        self.nodes = [node]  # several when a line holds "a = 1; b = 2"
        self._dump: tuple | None = None
        self._reads: set[tuple[str, str | None]] | None = None

    def _parts(self) -> Iterator[tuple[str, object]]:
        for node in self.nodes:
            inline = isinstance(getattr(node, "body", None), list) and node.body[0].lineno == node.lineno
            yield "", type(node).__name__
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and not inline:
                groups = (node.args.posonlyargs, node.args.args, [node.args.vararg], node.args.kwonlyargs, [node.args.kwarg])
                yield "args", [[a.arg for a in group if a] for group in groups]
                yield "defaults", [*node.args.defaults, None, *node.args.kw_defaults]
                yield "decorators", node.decorator_list
                continue
            for name, value in ast.iter_fields(node):
                if inline or name not in _BLOCKS:
                    yield name, value

    def dump(self) -> tuple:
        if self._dump is None:
            out = []
            for name, value in self._parts():
                values = value if isinstance(value, list) else [value]
                out.append((name, *(ast.dump(v) if isinstance(v, ast.AST) else repr(v) for v in values)))
            self._dump = tuple(out)
        return self._dump

    def reads(self) -> set[tuple[str, str | None]]:
        """Names the statement reads, with the constant key or attribute if any.

        What it updates in place (`x += 1`, `x["a"] = 1`) is not included.
        """
        if self._reads is None:
            self._reads = set()
            stack = []
            for _, value in self._parts():
                stack.extend(v for v in (value if isinstance(value, list) else [value]) if isinstance(v, ast.AST))
            while stack:
                n = stack.pop()
                if isinstance(n, ast.Name):
                    if isinstance(n.ctx, ast.Load):
                        self._reads.add((n.id, None))
                    continue
                if isinstance(n, (ast.Attribute, ast.Subscript)):
                    if not isinstance(n.ctx, ast.Load):
                        if isinstance(n, ast.Subscript):
                            stack.append(n.slice)
                        if not isinstance(n.value, ast.Name):
                            stack.append(n.value)
                        continue
                    if isinstance(n.value, ast.Name):
                        if isinstance(n, ast.Attribute):
                            self._reads.add((n.value.id, n.attr))
                            continue
                        if isinstance(n.slice, ast.Constant):
                            self._reads.add((n.value.id, repr(n.slice.value)))
                            continue
                stack.extend(ast.iter_child_nodes(n))
        return self._reads


_BLOCKS = frozenset({"body", "orelse", "finalbody", "handlers", "cases"})
_SPACE = re.compile(r"""("(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')|\s+""")
_WORD = re.compile(r"[A-Za-z_]\w*")
_TOKEN = re.compile(r"\w+|[^\w\s]")
_TARGET = re.compile(r"^(return|yield|raise|if|elif|while|for|with|assert|[\w.]+(?=\s*[-+*/|&]?=[^=]))")
_BRANCH = re.compile(r"^(async\s+)?(if|elif|while|for|match|case|try|except)\b")
_PREFIX = re.compile(r"^(return\s+|[\w.]+\s*=(?!=)\s*)")
_MUTATORS = frozenset(
    "append add update pop popitem remove clear insert extend setdefault discard "
    "sort reverse appendleft popleft write".split()
)


def _clean(line: str) -> str:
    line = line.strip()
    if line.startswith("#"):
        return ""
    if "#" in line and '"' not in line and "'" not in line:
        line = line.split("#", 1)[0].rstrip()
    return _SPACE.sub(lambda m: m.group(1) or " ", line)


class _Code:
    """Source text, function table and lookups for one version."""

    def __init__(self, trace: Trace):
        self.lines = {f: [_clean(x) for x in t.splitlines()] for f, t in trace.sources.items()}
        self.functions: dict[tuple[str, str], _Function] = {}
        self.by_file: dict[str, list[_Function]] = {f: [] for f in trace.sources}
        self._span: dict[tuple[str, str, int], _Function] = {}
        self._impure: dict[tuple[str, str], bool] = {}
        self.trees: dict[str, ast.Module] = {}
        self._statements: dict[str, dict[int, _Statement]] = {}
        self._inside: dict[str, dict[int, _Function]] = {}
        self._reads: dict[tuple[str, int], tuple[set[str], set[str]]] = {}
        for file, text in trace.sources.items():
            try:
                tree = ast.parse(text)
            except (SyntaxError, ValueError, RecursionError):
                continue
            self.trees[file] = tree
            self._collect(file, tree)
        self.observed = {(e.file, e.func) for e in trace.events}

    def _collect(self, file: str, tree: ast.AST) -> None:
        stack: list[tuple[ast.AST, str]] = [(tree, "")]
        while stack:
            node, prefix = stack.pop()
            for child in ast.iter_child_nodes(node):
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    name = prefix + child.name
                    start = min([child.lineno, *(d.lineno for d in child.decorator_list)])
                    fn = _Function(file, name, start, child.end_lineno or child.lineno, child)
                    self.functions[file, name] = fn
                    self.by_file[file].append(fn)
                    is_class = isinstance(child, ast.ClassDef)
                    stack.append((child, name + ("." if is_class else ".<locals>.")))
                else:
                    stack.append((child, prefix))

    def text(self, loc: Loc | None) -> str:
        if loc is None:
            return ""
        lines = self.lines.get(loc[0], ())
        return lines[loc[1] - 1] if 0 < loc[1] <= len(lines) else ""

    def statement(self, loc: Loc | None) -> _Statement | None:
        if loc is None or loc[0] not in self.trees:
            return None
        table = self._statements.get(loc[0])
        if table is None:
            table = self._statements[loc[0]] = {}
            for node in ast.walk(self.trees[loc[0]]):
                if isinstance(node, ast.match_case):
                    start = node.pattern.lineno
                elif isinstance(node, (ast.stmt, ast.ExceptHandler)):
                    start = min([node.lineno, *(d.lineno for d in getattr(node, "decorator_list", ()))])
                else:
                    continue
                end = getattr(node, "end_lineno", None) or start
                body = getattr(node, "body", None)
                if isinstance(body, list) and body:
                    first = min([body[0].lineno, *(d.lineno for d in getattr(body[0], "decorator_list", ()))])
                    if first > getattr(node, "lineno", start):
                        end = first - 1
                there = table.get(start)
                if there is not None:
                    if there.end <= start and isinstance(node, ast.stmt):
                        there.nodes.append(node)
                        there.end = max(there.end, end)
                    continue
                statement = _Statement(start, end, node)
                for line in range(start, end + 1):
                    table[line] = statement
        return table.get(loc[1])

    def enclosing(self, loc: Loc) -> _Function | None:
        """The innermost function or class whose body holds a line."""
        table = self._inside.get(loc[0])
        if table is None:
            table = self._inside[loc[0]] = {}
            for fn in sorted(self.by_file.get(loc[0], ()), key=lambda f: f.start - f.end):
                table.update(dict.fromkeys(range(fn.start + 1, fn.end + 1), fn))
        return table.get(loc[1])

    def reads_in(self, fn: _Function) -> tuple[set[str], set[str]]:
        """Names a function loads, and names it declares global or nonlocal."""
        key = (fn.file, fn.start)
        if key not in self._reads:
            loads: set[str] = set()
            shared: set[str] = set()
            for n in ast.walk(fn.node):
                if isinstance(n, (ast.Global, ast.Nonlocal)):
                    shared |= set(n.names)
                elif isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load):
                    loads.add(n.id)
            self._reads[key] = loads, shared
        return self._reads[key]

    def full_text(self, loc: Loc) -> str:
        found = self.statement(loc)
        if found is None:
            return self.text(loc)
        return " ".join(self.lines[loc[0]][found.start - 1 : found.end])

    def span(self, file: str, func: str, line: int) -> _Function:
        """The function's own source range, or that of whatever encloses it."""
        key = (file, func, line)
        found = self._span.get(key)
        if found is None:
            exact = self.functions.get((file, func))
            if exact and exact.start <= line <= exact.end:
                found = exact
            else:
                around = [
                    f
                    for f in self.by_file.get(file, ())
                    if f.start <= line <= f.end and not isinstance(f.node, ast.ClassDef)
                ]
                if around and func != "<module>":
                    found = min(around, key=lambda f: f.end - f.start)
                else:
                    found = _Function(file, func, 1, max(1, len(self.lines.get(file, ()))))
            self._span[key] = found
        return found

    def tokens(self, fn: _Function) -> Counter:
        text = "\n".join(self.lines.get(fn.file, [])[fn.start - 1 : fn.end])
        counts = Counter(_TOKEN.findall(text))
        del counts[fn.name.rsplit(".", 1)[-1]]
        return counts

    def impure(self, key: tuple[str, str]) -> bool:
        """Whether the function may leave effects that its return value hides."""
        if key not in self._impure:
            fn = self.functions.get(key)
            self._impure[key] = fn is None or _has_effects(fn.node)
        return self._impure[key]


def _same_code(a: _Code, la: Loc | None, b: _Code, lb: Loc | None) -> bool:
    """Whether two lines belong to equal statements, whatever their formatting."""
    sa, sb = a.statement(la), b.statement(lb)
    if sa is None or sb is None:
        return a.text(la) == b.text(lb)
    return sa.dump() == sb.dump()


def _has_effects(node: ast.AST | None) -> bool:
    if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return True
    names = {a.arg for a in ast.walk(node.args) if isinstance(a, ast.arg)}
    nodes = list(ast.walk(node))
    names |= {n.id for n in nodes if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}

    def outside(target: ast.AST) -> bool:
        dotted = False
        while isinstance(target, (ast.Attribute, ast.Subscript)):
            dotted |= isinstance(target, ast.Attribute)
            target = target.value
        return dotted or not (isinstance(target, ast.Name) and target.id in names)

    for n in nodes:
        if isinstance(n, (ast.Global, ast.Nonlocal, ast.Yield, ast.YieldFrom)):
            return True
        if isinstance(n, (ast.Attribute, ast.Subscript)) and not isinstance(n.ctx, ast.Load):
            if isinstance(n, ast.Attribute) or outside(n):
                return True
        if (
            isinstance(n, ast.Call)
            and isinstance(n.func, ast.Attribute)
            and n.func.attr in _MUTATORS
            and outside(n.func.value)
        ):
            return True
    return False


def _dice(a: Counter, b: Counter) -> float:
    total = sum(a.values()) + sum(b.values())
    return 2 * sum((a & b).values()) / total if total else 0.0


def _pair_best(scores: list[tuple[float, object, object]]) -> dict:
    """Greedy one-to-one pairing, best score first."""
    pairs: dict = {}
    used = set()
    for _, a, b in sorted(scores, key=lambda s: -s[0]):
        if a not in pairs and b not in used:
            pairs[a] = b
            used.add(b)
    return pairs


def _map_files(a: _Code, b: _Code) -> dict[str, str]:
    mapping = {f: f for f in a.lines if f in b.lines}
    left = [f for f in a.lines if f not in b.lines]
    right = [f for f in b.lines if f not in a.lines]
    if left and right and len(left) * len(right) <= 10_000:
        bags_a = {f: Counter(x for x in a.lines[f] if x) for f in left}
        bags_b = {f: Counter(x for x in b.lines[f] if x) for f in right}
        scores = []
        for f in left:
            for g in right:
                same_name = f.rsplit("/", 1)[-1] == g.rsplit("/", 1)[-1]
                score = _dice(bags_a[f], bags_b[g]) + 0.2 * same_name
                if score >= 0.5:
                    scores.append((score, f, g))
        mapping.update(_pair_best(scores))
    return mapping


def _map_functions(a: _Code, b: _Code) -> dict[tuple[str, str], tuple[str, str]]:
    files = _map_files(a, b)
    known_a = set(a.functions) | a.observed
    known_b = set(b.functions) | b.observed
    mapping = {}
    for file, name in known_a:
        other = (files.get(file, file), name)
        if other in known_b:
            mapping[file, name] = other
    taken = set(mapping.values())
    left = [k for k in a.functions if k not in mapping]
    right = [k for k in b.functions if k not in taken]
    if left and right and len(left) * len(right) <= 40_000:
        bags_a = {k: a.tokens(a.functions[k]) for k in left}
        bags_b = {k: b.tokens(b.functions[k]) for k in right}
        scores = []
        for k in left:
            for q in right:
                if type(a.functions[k].node) is not type(b.functions[q].node):
                    continue
                same_name = k[1].rsplit(".", 1)[-1] == q[1].rsplit(".", 1)[-1]
                score = _dice(bags_a[k], bags_b[q])
                if score >= (0.4 if same_name else 0.7):
                    scores.append((score + same_name, k, q))
        mapping.update(_pair_best(scores))
    # Lambdas and generator expressions follow the function that contains them.
    for file, name in a.observed:
        if (file, name) in mapping or ".<locals>.<" not in name:
            continue
        outer, _, inner = name.rpartition(".<locals>.")
        target = mapping.get((file, outer))
        if target and (target[0], f"{target[1]}.<locals>.{inner}") in b.observed:
            mapping[file, name] = (target[0], f"{target[1]}.<locals>.{inner}")
    return mapping


@dataclass(eq=False)
class _Edit:
    """A statement that was changed, added or removed (then one side is None)."""

    good: Loc | None
    bad: Loc | None
    names: frozenset[str] = frozenset()  # what it binds, outside functions
    always: bool = False  # outside functions, and not a plain binding

    def label(self) -> str:
        return f"{self.bad[0]}:{self.bad[1]}" if self.bad else f"{self.good[0]}:{self.good[1]} (removed)"


class _Row(NamedTuple):
    loc: Loc
    statement: _Statement
    token: object
    parent: int | None  # row of the enclosing statement
    block: str  # which of its blocks


_JUMPS = (ast.Continue, ast.Break, ast.Pass, ast.Raise, ast.Return)


class _Edits:
    """Statement-level differences between the two versions of the recorded files."""

    def __init__(self, a: _Code, b: _Code, functions: dict):
        self.a, self.b = a, b
        self.functions = functions
        self.at: dict[tuple[bool, Loc], _Edit] = {}  # (is good, statement start) -> edit
        self.unreadable: list[str] = []
        files = _map_files(a, b)
        for old, new in files.items():
            if (old in a.trees) != (new in b.trees) or old not in a.trees and a.lines[old] != b.lines[new]:
                self.unreadable.append(new)
            elif old in a.trees:
                self._scope(old, a.trees[old], new, b.trees[new], outside=True)
        for key, other in functions.items():
            fa, fb = a.functions.get(key), b.functions.get(other)
            if fa is None or fb is None:
                continue
            is_class = isinstance(fa.node, ast.ClassDef)
            la, lb = (fa.file, fa.start), (fb.file, fb.start)
            sa, sb = a.statement(la), b.statement(lb)
            if sa and sb and sa.dump() != sb.dump():
                name = frozenset({key[1].rsplit(".", 1)[-1], other[1].rsplit(".", 1)[-1]})
                self._record(la, lb, name)
            self._scope(fa.file, fa.node, fb.file, fb.node, outside=is_class)
        for side, code, known in ((True, a, functions), (False, b, set(functions.values()))):
            for key, fn in code.functions.items():
                if key not in known and not isinstance(fn.node, ast.ClassDef):
                    for row in self._rows(code, fn.file, fn.node, side):
                        self._record(row.loc if side else None, None if side else row.loc)

    def _rows(self, code: _Code, file: str, scope: ast.AST, good: bool) -> list[_Row]:
        """Statements of a scope in order, without the insides of nested scopes."""
        rows: list[_Row] = []

        def visit(body: list, parent: int | None, block: str) -> None:
            for node in body:
                nested = isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
                    continue  # a docstring
                line = node.pattern.lineno if isinstance(node, ast.match_case) else node.lineno
                if nested:
                    line = min([line, *(d.lineno for d in node.decorator_list)])
                statement = code.statement((file, line))
                if statement is None or rows and rows[-1].statement is statement:
                    continue
                token: object = ("def", node.name) if nested else statement.dump()
                rows.append(_Row((file, statement.start), statement, token, parent, block))
                at = len(rows) - 1
                if not nested:
                    for name in ("body", "handlers", "cases", "orelse", "finalbody"):
                        inner = getattr(node, name, None)
                        if isinstance(inner, list):
                            visit(inner, at, name)

        visit(getattr(scope, "body", []), None, "")
        return rows

    def _record(self, good: Loc | None, bad: Loc | None, names: frozenset = frozenset(), always: bool = False) -> _Edit:
        edit = (self.at.get((True, good)) if good else None) or (self.at.get((False, bad)) if bad else None)
        if edit is None:
            edit = _Edit(good, bad, names, always)
        if good:
            self.at[True, good] = edit
        if bad:
            self.at[False, bad] = edit
        return edit

    def _scope(self, file_a: str, node_a: ast.AST, file_b: str, node_b: ast.AST, outside: bool) -> None:
        rows_a = self._rows(self.a, file_a, node_a, True)
        rows_b = self._rows(self.b, file_b, node_b, False)
        pairs = _match([x.token for x in rows_a], [x.token for x in rows_b])
        same = dict(pairs)
        paired = dict(pairs)
        edited: list[tuple[int | None, int | None]] = []
        pa = pb = 0
        for x, y in [*pairs, (len(rows_a), len(rows_b))]:
            edited += self._replaced(rows_a, range(pa, x), rows_b, range(pb, y))
            pa, pb = x + 1, y + 1
        paired.update((i, j) for i, j in edited if i is not None and j is not None)
        back = {j: i for i, j in paired.items()}

        def home(rows: list[_Row], at: int, known) -> tuple[int | None, str]:
            """The nearest enclosing statement that both versions have."""
            row = rows[at]
            while row.parent is not None and row.parent not in known:
                row = rows[row.parent]
            return row.parent, row.block

        # An unchanged statement that left a loop or changed branch is an edit too.
        for i, j in same.items():
            (parent_a, block_a), (parent_b, block_b) = home(rows_a, i, paired), home(rows_b, j, back)
            if (None if parent_a is None else paired[parent_a]) != parent_b or block_a != block_b:
                edited.append((i, j))
        for i, j in edited:
            row_a, row_b = rows_a[i] if i is not None else None, rows_b[j] if j is not None else None
            names, always = frozenset(), False
            if outside:
                bound_a, bound_b = (_bindings(r.statement) if r else None for r in (row_a, row_b))
                if self._same_import(row_a, row_b) or any(
                    r and isinstance(r.token, tuple) and r.token[:1] == ("def",) for r in (row_a, row_b)
                ):
                    continue  # code that only moved or appeared; what it runs is seen in the trace
                always = (row_a is not None and bound_a is None) or (row_b is not None and bound_b is None)
                names = (bound_a or frozenset()) | (bound_b or frozenset())
            edit = self._record(row_a and row_a.loc, row_b and row_b.loc, names, always)
            for rows, at, good in ((rows_a, i, True), (rows_b, j, False)):
                # A guard that is new or gone as a whole is one edit: "if x: continue".
                if (i is None) != (j is None) and at is not None:
                    node = rows[at].statement.nodes[0]
                    if isinstance(node, ast.If) and not node.orelse and len(node.body) == 1 and isinstance(node.body[0], _JUMPS):
                        inner = at + 1
                        if inner < len(rows) and rows[inner].parent == at:
                            self.at[good, rows[inner].loc] = edit

    def _replaced(self, rows_a, left: range, rows_b, right: range) -> list[tuple[int | None, int | None]]:
        """Pair changed statements with their replacements."""
        out: list[tuple[int | None, int | None]] = []
        if len(left) == len(right) == 1:
            return [(left[0], right[0])]
        free_a, free_b = list(left), list(right)
        if len(free_a) * len(free_b) <= 2500:
            scores = []
            for i in free_a:
                for j in free_b:
                    score = _similarity(self.a.full_text(rows_a[i].loc), self.b.full_text(rows_b[j].loc))
                    if score >= 0.5:
                        scores.append((score, i, j))
            for i, j in _pair_best(scores).items():
                out.append((i, j))
                free_a.remove(i)
                free_b.remove(j)
        return out + [(i, None) for i in free_a] + [(None, j) for j in free_b]

    def _same_import(self, row_a: _Row | None, row_b: _Row | None) -> bool:
        """Imports count only when an imported name now comes from other code."""
        kinds = (ast.Import, ast.ImportFrom)
        nodes = [r.statement.nodes[0] if r else None for r in (row_a, row_b)]
        if not all(n is None or isinstance(n, kinds) for n in nodes):
            return False
        if None in nodes:
            return True

        def targets(node) -> dict[str, tuple[str, str]]:
            module = getattr(node, "module", None) or ""
            return {(x.asname or x.name): (module or x.name, x.name if module else "") for x in node.names}

        def files(code: _Code, module: str) -> set[str]:
            path = module.replace(".", "/")
            return {f for f in code.lines if f"/{f}".endswith((f"/{path}.py", f"/{path}/__init__.py"))}

        old, new = targets(nodes[0]), targets(nodes[1])
        moved = _map_files(self.a, self.b)
        for name in old.keys() & new.keys():
            if old[name] == new[name]:
                continue
            there = {moved.get(f) for f in files(self.a, old[name][0])}
            if old[name][1] != new[name][1] or not there & files(self.b, new[name][0]):
                return False
        return True

    def find(self, code: _Code, loc: Loc | None) -> _Edit | None:
        statement = code.statement(loc)
        return self.at.get((code is self.a, (loc[0], statement.start))) if statement else None

    def active(self, ran_a: set[Loc], ran_b: set[Loc], called: set[str]) -> list[_Edit]:
        """Edits the runs executed, or used through a name, in source order."""
        words = set(called)
        importing: set[str] = set()  # read outside functions, so perhaps never recorded
        for code, ran in ((self.a, ran_a), (self.b, ran_b)):
            for loc in ran:
                words.update(_WORD.findall(code.full_text(loc)))
        # Constants may be computed from other constants, classes from their bases.
        links: list[tuple[set[str], set[str]]] = []
        for code in (self.a, self.b):
            for (_, name), fn in code.functions.items():
                header = code.statement((fn.file, fn.start))
                if header:
                    text = code.full_text((fn.file, fn.start))
                    links.append(({name.rsplit(".", 1)[-1]}, set(_WORD.findall(text))))
            for file, tree in code.trees.items():
                scopes = [tree, *(f.node for f in code.by_file[file] if isinstance(f.node, ast.ClassDef))]
                for scope in scopes:
                    for node in scope.body:
                        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                            loc = (file, node.lineno)
                            names = set(_bindings(code.statement(loc)) or ())
                            if isinstance(scope, ast.ClassDef):
                                names.add(scope.name)
                            links.append((names, set(_WORD.findall(code.full_text(loc)))))
        growing = True
        while growing and links:
            growing = False
            rest = []
            for names, reads in links:
                if names & words:
                    growing = growing or not reads <= words
                    words |= reads
                    importing |= reads
                else:
                    rest.append((names, reads))
            links = rest
        owners = {}
        for good, code in ((True, self.a), (False, self.b)):
            for fn in code.functions.values():
                if isinstance(fn.node, ast.ClassDef):
                    for node in fn.node.body:
                        owners[good, (fn.file, node.lineno)] = fn.node.name
        places: dict[_Edit, list[tuple[bool, Loc]]] = {}
        for place, edit in self.at.items():
            places.setdefault(edit, []).append(place)
            if edit.always:
                importing.update(_WORD.findall((self.a if place[0] else self.b).full_text(place[1])))
        importing -= called
        out = []
        for edit, where in places.items():
            if (
                edit.always
                or edit.names & words
                or any(owners.get(place) in words for place in where if place in owners)
                or any(loc in (ran_a if good else ran_b) for good, loc in where)
                or any(self._around(good, loc) in importing for good, loc in where)
            ):
                out.append(edit)
        return sorted(out, key=lambda e: (e.bad or e.good))

    def _around(self, good: bool, loc: Loc) -> str | None:
        """Name of the function a line is in."""
        fn = (self.a if good else self.b).enclosing(loc)
        return None if fn is None or isinstance(fn.node, ast.ClassDef) else fn.name.rsplit(".", 1)[-1]

    def dead(self, edit: _Edit) -> bool:
        """Whether the statement only computes a local that nothing reads."""
        for code, loc in ((self.a, edit.good), (self.b, edit.bad)):
            if loc is not None and not self._unread(code, loc):
                return False
        return not edit.names and not edit.always

    @staticmethod
    def _unread(code: _Code, loc: Loc) -> bool:
        statement = code.statement(loc)
        fn = code.enclosing(loc)
        if statement is None or fn is None or isinstance(fn.node, ast.ClassDef):
            return False
        stored: set[str] = set()
        for node in statement.nodes:
            if not isinstance(node, (ast.Assign, ast.AnnAssign)) or node.value is None:
                return False
            for target in getattr(node, "targets", None) or [node.target]:
                if not isinstance(target, ast.Name):
                    return False
                stored.add(target.id)
            for n in ast.walk(node.value):
                if isinstance(n, (ast.Await, ast.Yield, ast.YieldFrom, ast.NamedExpr)):
                    return False
                if isinstance(n, ast.Call) and not (isinstance(n.func, ast.Name) and n.func.id in _PURE):
                    return False
        loads, shared = code.reads_in(fn)
        return not stored & shared and not loads & (stored | {"locals", "vars", "eval", "exec"})


_PURE = frozenset("abs bool dict float format int len list max min range repr round set sorted str sum tuple".split())


def _bindings(statement: _Statement | None) -> frozenset[str] | None:
    """Names a statement binds, or None when it does anything else."""
    names = set()
    for node in statement.nodes if statement else ():
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            names |= {(x.asname or x.name).split(".")[0] for x in node.names}
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            for target in getattr(node, "targets", None) or [node.target]:
                for n in ast.walk(target):
                    if isinstance(n, ast.Name):
                        names.add(n.id)
                    elif isinstance(n, ast.Attribute):
                        names.add(n.attr)
        else:
            return None
    return frozenset(names)


def _expression_edits(a: _Statement, b: _Statement) -> list[tuple[ast.AST | None, ast.AST | None]]:
    """The smallest differing expressions of two statements; None where one is missing."""
    out: list[tuple[ast.AST | None, ast.AST | None]] = []

    def one(x, y, near) -> None:
        if isinstance(x, ast.AST) and isinstance(y, ast.AST):
            if ast.dump(x) == ast.dump(y):
                return
            here = (x, y) if hasattr(x, "lineno") and hasattr(y, "lineno") else near
            if type(x) is not type(y):
                out.append(here)
                return
            for name, value in ast.iter_fields(x):
                one(value, getattr(y, name, None), here)
        elif isinstance(x, list) and isinstance(y, list):
            many(x, y, near)
        elif x != y:
            out.append(near)

    def many(x: list, y: list, near) -> None:
        def tokens(items: list) -> list:
            return [ast.dump(v) if isinstance(v, ast.AST) else repr(v) for v in items]

        px = py = 0
        for i, j in [*_match(tokens(x), tokens(y)), (len(x), len(y))]:
            gap_x, gap_y = x[px:i], y[py:j]
            if len(gap_x) == len(gap_y):
                for v, w in zip(gap_x, gap_y):
                    one(v, w, near)
            else:
                placed = [v for v in (*gap_x, *gap_y) if hasattr(v, "lineno")]
                if len(placed) < len(gap_x) + len(gap_y):
                    out.append(near)
                else:
                    out.extend((v, None) for v in gap_x)
                    out.extend((None, w) for w in gap_y)
            px, py = i + 1, j + 1

    near = (a.nodes[0], b.nodes[0])
    parts_a, parts_b = [v for _, v in a._parts()], [v for _, v in b._parts()]
    if len(parts_a) != len(parts_b):
        return [near]
    for x, y in zip(parts_a, parts_b):
        one(x, y, near)
    return out


class _LineMap:
    """Line correspondence for a pair of functions plus their inlined helpers."""

    def __init__(self, a: _Code, b: _Code, fa: _Function, fb: _Function,
                 helpers_a: list[_Function], helpers_b: list[_Function]):
        self.to_b: dict[Loc, Loc] = {}
        self.to_a: dict[Loc, Loc] = {}
        self.strong: set[Loc] = set()  # good-side lines with identical text
        self.renamed: dict[str, str] = {}
        self.a, self.b = a, b
        self._edited: dict[tuple[bool, Loc], bool] = {}
        rows_a, rows_b = self._rows(a, fa), self._rows(b, fb)
        self._diff(rows_a, rows_b)
        self._link((fa.file, fa.start), (fb.file, fb.start), a.text((fa.file, fa.start)) == b.text((fb.file, fb.start)))
        for helper in helpers_b:
            self._claim(rows_a, self._rows(b, helper))
        for helper in helpers_a:
            self._claim(self._rows(a, helper), rows_b)
        for helper in helpers_a:
            rows_a += self._rows(a, helper)
        for helper in helpers_b:
            rows_b += self._rows(b, helper)
        self.words_a = {w for _, t in rows_a for w in _WORD.findall(t)}
        self.words_b = {w for _, t in rows_b for w in _WORD.findall(t)}
        # Same text, but left unmapped by the diff: a statement that moved.
        loose_a = {t for loc, t in rows_a if loc not in self.to_b}
        self.moved = loose_a & {t for loc, t in rows_b if loc not in self.to_a}

    @staticmethod
    def _rows(code: _Code, fn: _Function) -> list[tuple[Loc, str]]:
        lines = code.lines.get(fn.file, [])[fn.start - 1 : fn.end]
        return [((fn.file, fn.start + i), t) for i, t in enumerate(lines) if t]

    def _link(self, la: Loc, lb: Loc, strong: bool) -> None:
        old_b, old_a = self.to_b.pop(la, None), self.to_a.pop(lb, None)
        if old_b is not None:
            self.to_a.pop(old_b, None)
        if old_a is not None:
            self.to_b.pop(old_a, None)
            self.strong.discard(old_a)
        self.to_b[la], self.to_a[lb] = lb, la
        if not strong:  # only reformatted?
            sa, sb = self.a.statement(la), self.b.statement(lb)
            strong = bool(sa and sb) and sa.start == la[1] and sb.start == lb[1] and sa.dump() == sb.dump()
        (self.strong.add if strong else self.strong.discard)(la)

    def edited(self, loc: Loc, good: bool) -> bool:
        """Whether the statement at a line is new, gone or different."""
        key = (good, loc)
        if key not in self._edited:
            other = (self.to_b if good else self.to_a).get(loc)
            if other is None:
                self._edited[key] = (self.a if good else self.b).text(loc) not in self.moved
            else:
                la, lb = (loc, other) if good else (other, loc)
                self._edited[key] = not _same_code(self.a, la, self.b, lb)
        return self._edited[key]

    def _diff(self, rows_a: list, rows_b: list) -> None:
        pairs = _match([t for _, t in rows_a], [t for _, t in rows_b])
        pa = pb = 0
        for x, y in [*pairs, (len(rows_a), len(rows_b))]:
            self._similar(rows_a[pa:x], rows_b[pb:y])
            if x < len(rows_a) and y < len(rows_b):
                self._link(rows_a[x][0], rows_b[y][0], True)
            pa, pb = x + 1, y + 1

    def _similar(self, rows_a: list, rows_b: list) -> None:
        """Map edited lines to their replacements, keeping their order."""
        n, m = len(rows_a), len(rows_b)
        if not n or not m:
            return
        if n * m > 2500:
            if n == m:
                for (la, _), (lb, _) in zip(rows_a, rows_b):
                    self._link(la, lb, False)
            return
        score = [[0.0] * (m + 1) for _ in range(n + 1)]
        ratio = [[_similarity(ta, tb) for _, tb in rows_b] for _, ta in rows_a]
        for i in range(n - 1, -1, -1):
            for j in range(m - 1, -1, -1):
                use = ratio[i][j] + score[i + 1][j + 1] if ratio[i][j] >= 0.5 else 0.0
                score[i][j] = max(use, score[i + 1][j], score[i][j + 1])
        i = j = 0
        while i < n and j < m:
            if ratio[i][j] >= 0.5 and score[i][j] == ratio[i][j] + score[i + 1][j + 1]:
                self._link(rows_a[i][0], rows_b[j][0], False)
                i += 1
                j += 1
            elif score[i][j] == score[i + 1][j]:
                i += 1
            else:
                j += 1

    def _claim(self, rows_a: list, rows_b: list) -> None:
        """Map lines that moved into or out of an extracted helper."""
        free_a = [r for r in rows_a if r[0] not in self.strong]
        free_b = [r for r in rows_b if self.to_a.get(r[0]) not in self.strong]
        for x, y in _match([t for _, t in free_a], [t for _, t in free_b]):
            self._link(free_a[x][0], free_b[y][0], True)
        free_a = [r for r in free_a if r[0] not in self.strong]
        free_b = [r for r in free_b if r[0] not in self.to_a]
        bare_a = [_PREFIX.sub("", t) for _, t in free_a]
        bare_b = [_PREFIX.sub("", t) for _, t in free_b]
        for x, y in _match(bare_a, bare_b):
            if len(bare_a[x]) > 3:
                self._link(free_a[x][0], free_b[y][0], False)
        self._similar(
            [r for r in free_a if r[0] not in self.to_b],
            [r for r in free_b if r[0] not in self.to_a],
        )


def _similarity(a: str, b: str) -> float:
    if a == b:
        return 1.0
    ta, tb = _TARGET.match(a), _TARGET.match(b)
    bonus = 0.25 if ta and tb and ta.group(0) == tb.group(0) else 0.0
    matcher = SequenceMatcher(None, a[:200], b[:200], False)
    if matcher.real_quick_ratio() + bonus < 0.5 or matcher.quick_ratio() + bonus < 0.5:
        return 0.0
    return min(0.99, matcher.ratio() + bonus)


# --- call tree -------------------------------------------------------------


class _Node:
    """One stretch of a frame: from its call (or resumption) until it leaves."""

    __slots__ = ("frame", "key", "start", "end", "parent", "items", "caller", "closed", "impure", "resumed", "result")

    def __init__(self, frame: int, key: tuple[str, str], start: int, parent: "_Node | None"):
        self.frame = frame
        self.key = key
        self.start = start
        self.end = start
        self.parent = parent
        self.items: list = []  # event indices and child nodes, in order
        self.caller: int | None = None  # line event of the calling frame
        self.closed = False
        self.impure = False
        self.resumed = False
        self.result: int | None = None  # index of the return event


class _Item(NamedTuple):
    kind: str  # "start" | "enter" | "line" | "yield" | "raise" | "return" | "unwind" | "call"
    index: int  # event index (of the call event for "call")
    node: _Node  # the frame that executed it; for "call", the callee


class _Side:
    def __init__(self, trace: Trace):
        self.trace = trace
        self.events: list[Event] = trace.events
        self.code = _Code(trace)
        self.prev: list[int | None] = []  # the frame's latest earlier line event
        self.child_before: dict[int, _Node] = {}  # event -> call that just ended
        self.state: dict[int, dict[str, tuple[str, int]]] = {}
        self.known: Container = ()  # functions that the other version has too
        self.frames: dict[str, list[int]] = {}  # qualified name -> frame ids
        self.called: dict[int, list[_Node]] = {}  # line event -> calls it made
        self.root = self._tree()

    def _tree(self) -> _Node:
        root = _Node(-1, ("", ""), 0, None)
        stack = [root]
        active: dict[int, _Node] = {}
        last_line: dict[int, int] = {}
        order: list[_Node] = []

        def leave(end: int) -> None:
            node = stack.pop()
            node.end = end
            active.pop(node.frame, None)

        for i, e in enumerate(self.events):
            node = active.get(e.frame)
            if node is not None and e.kind != "call":
                while stack[-1] is not node:
                    stack[-1].closed = True
                    leave(i)
            else:
                while len(stack) > 1 and (
                    e.frame in active or self.events[stack[-1].start].depth >= e.depth
                ):
                    stack[-1].closed = True
                    leave(i)
                parent = stack[-1]
                node = _Node(e.frame, (e.file, e.func), i, parent)
                node.caller = last_line.get(parent.frame)
                if node.caller is not None:
                    self.called.setdefault(node.caller, []).append(node)
                node.resumed = e.frame in self.state
                if not node.resumed:
                    self.frames.setdefault(e.func, []).append(e.frame)
                self.state.setdefault(e.frame, {})
                if parent.items and isinstance(parent.items[-1], _Node):
                    self.child_before[i] = parent.items[-1]
                parent.items.append(node)
                stack.append(node)
                active[e.frame] = node
                order.append(node)
            if node.items and isinstance(node.items[-1], _Node):
                self.child_before[i] = node.items[-1]
            self.prev.append(last_line.get(e.frame))
            node.items.append(i)
            if e.kind == "line":
                last_line[e.frame] = i
            elif e.kind == "return":
                node.closed = True
                node.result = i
                leave(i + 1)
        while stack:
            leave(len(self.events))
        for node in reversed(order):
            node.impure = node.impure or self.code.impure(node.key)
            if node.parent is not None and node.impure:
                node.parent.impure = True
        return root

    def loc(self, index: int | None) -> Loc | None:
        if index is None:
            return None
        e = self.events[index]
        return e.file, e.line

    def text(self, index: int | None) -> str:
        return self.code.text(self.loc(index))

    def items(self, node: _Node, known) -> list[_Item]:
        """The node's steps, with calls to functions unknown to the other side inlined."""
        out: list[_Item] = []
        stack = [(node, iter(node.items))]
        while stack:
            owner, rest = stack[-1]
            for x in rest:
                if isinstance(x, _Node):
                    if known(x.key):
                        out.append(_Item("call", x.start, x))
                    else:
                        stack.append((x, iter(x.items)))
                        break
                    continue
                kind = self.events[x].kind
                if kind == "line" and "<yield>" in self.events[x].vars:
                    kind = "yield"
                elif kind == "line":
                    pass  # a resumed generator may start with one
                elif x == owner.start:
                    kind = "start" if owner is node else "enter"
                elif kind == "return" and (owner is not node or self._unwinding(x, owner)):
                    kind = "unwind"
                out.append(_Item(kind, x, owner))
            else:
                stack.pop()
        return out

    def setter(self, name: str, at: int, node: _Node) -> int | None:
        """The line event that gave a name the value first seen at event `at`."""
        if self.prev[at] is not None:
            return self.prev[at]
        if self.events[at].kind == "call":
            return node.caller
        # Not a parameter, yet present from the start: a closure variable.
        value = self.state[node.frame].get(name, (None,))[0]
        outer = self.events[at].func.rpartition(".<locals>.")[0]
        for frame in reversed(self.frames.get(outer, [])[-20:]):
            there = self.state[frame].get(name)
            if there and there[0] == value and there[1] < at and self.prev[there[1]] is not None:
                return self.prev[there[1]]
        return node.start

    def is_free(self, at: int) -> bool:
        return self.prev[at] is None and self.events[at].kind != "call"

    def _unwinding(self, index: int, node: _Node) -> bool:
        """A "return" that only marks a frame left by an exception."""
        if index and self.events[index - 1].kind == "raise" and self.events[index - 1].frame == node.frame:
            return True
        if index + 1 == len(self.events) or self.events[index + 1].kind != "raise":
            return False
        # `finally` blocks may run between the exception and the exit.
        error = self.events[index + 1].vars.get("<exception>")
        return any(
            not isinstance(x, _Node)
            and self.events[x].kind == "raise"
            and self.events[x].vars.get("<exception>") == error
            for x in node.items
        )

    def return_line(self, index: int) -> int | None:
        """The line event that produced a returned or yielded value.

        `with` and `finally` run further lines after a return statement.
        """
        last = self.prev[index]
        if self.events[index].vars.get("<return>") == "None":
            return last
        if last is None:
            return index
        at, steps = last, 0
        while at is not None and steps < 50:
            if re.search(r"\b(return|yield|lambda)\b", self.text(at)):
                return at
            at = self.prev[at]
            steps += 1
        return last

    def source_of(self, value: str, cause: int | None, seen_at: int) -> int | None:
        """Follow a value into functions only this version has, to the return line."""
        while True:
            child = self.child_before.get(seen_at)
            if child is None or child.key in self.known or child.result is None:
                return cause
            if self.events[child.result].vars.get("<return>") != value:
                return cause
            seen_at = child.result
            cause = self.return_line(seen_at)


# --- noise -----------------------------------------------------------------

_IGNORED = [
    (re.compile(r"\b0x[0-9a-fA-F]{4,}"), "0x"),
    (re.compile(r"(<[^<>]*?\bline )\d+"), r"\1"),
    (re.compile(r"(?i)([\\/](?:te?mp|T)[\\/]+)[^\\/'\"\s]+"), r"\1"),
    (re.compile(r"\bpytest-\d+\b"), "pytest-"),
]
_VOLATILE = [
    (re.compile(r"\b[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}\b"), "<uuid>"),
    (re.compile(r"datetime\.datetime\(\d+(?:, \d+){6}"), "<now>"),
    (re.compile(r"\b\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d\.\d+"), "<now>"),
]
_CLOCK_NAME = re.compile(
    r"(?i)(^|_)(time|timestamp|ts|now|start|started|end|ended|elapsed|duration|deadline|t0|t1|pid|nonce|uuid)(_|$)"
)
_NOISE_SOURCE = re.compile(
    r"\b(random\.|uuid\d?\b|time\.(time|monotonic|perf_counter|process_time)|"
    r"\w*\.now\(|utcnow\(|urandom|secrets\.|getpid|mkdtemp|mkstemp|tempfile\.|\bid\()"
)
# Also when imported by name, unless the project defines a function called that.
_NOISE_CALL = re.compile(
    r"\b(randint|randrange|getrandbits|choices?|shuffle|sample|uniform|gauss|normalvariate|"
    r"token_(?:hex|bytes|urlsafe)|time(?=\(\))|time_ns|monotonic(?:_ns)?|perf_counter(?:_ns)?|"
    r"process_time|today|strftime(?=\([^,()]*\)))\("
)
_LABELLED = re.compile(r"""(\b\w+=|'[^']*': )('[^']*'|"[^"]*"|[^\s,()\[\]{}]+)""")
_FLOAT = re.compile(r"^-?\d+\.\d+(e-?\d+)?$")


def _sub(value: str, rules: list) -> str:
    for pattern, replacement in rules:
        value = pattern.sub(replacement, value)
    return value


def _hides(masked: str, shown: str) -> bool:
    """Whether one value may be the other with a secret masked."""
    pattern = ".+".join(re.escape(part) for part in masked.split("<masked>"))
    return masked.count("<masked>") <= 3 and "<masked>" in masked and re.fullmatch(pattern, shown, re.S) is not None


def _same_sets(a: str, b: str) -> bool:
    """Equal apart from set ordering, which depends on hash randomization."""
    if "{" not in a or len(a) != len(b) or len(a) > 5000 or sorted(a) != sorted(b):
        return False

    def canonical(node: ast.AST):
        if isinstance(node, ast.Set):
            return "set", frozenset(canonical(x) for x in node.elts)
        if isinstance(node, ast.AST):
            fields = tuple(canonical(x) for _, x in ast.iter_fields(node))
            return type(node).__name__, fields
        if isinstance(node, list):
            return tuple(canonical(x) for x in node)
        return type(node).__name__, repr(node)

    try:
        return canonical(ast.parse(a, mode="eval")) == canonical(ast.parse(b, mode="eval"))
    except (SyntaxError, ValueError, RecursionError):
        return False


def _varies_only_as(good: str, control: str, bad: str) -> bool:
    """Whether good and bad differ only where two runs of the good commit do.

    Fields such as `id=...` or `'at': ...` are judged one by one; any other
    value that varied between the two good runs is not trusted at all.
    """
    fields_a, fields_c = _LABELLED.findall(good), _LABELLED.findall(control)
    if len(fields_a) != len(fields_c):
        return True
    varying = {ka for (ka, va), (_, vc) in zip(fields_a, fields_c) if va != vc}

    def masked(text: str) -> str:
        return _LABELLED.sub(lambda m: m.group(1) if m.group(1) in varying else m.group(0), text)

    return masked(good) != masked(control) or masked(good) == masked(bad)


def _parsed(value: str) -> ast.AST | None:
    if len(value) > 5000:
        return None
    try:
        return ast.parse(value, mode="eval").body
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return None


def _entries(node: ast.AST | None) -> dict[str, ast.AST] | None:
    """Items of a dict display, or fields of an object shown as Name(a=1)."""
    if isinstance(node, ast.Dict):
        return {ast.unparse(k): v for k, v in zip(node.keys, node.values) if k is not None}
    if isinstance(node, ast.Call) and not node.args:
        return {k.arg: k.value for k in node.keywords if k.arg}
    return None


def _harmless(a: ast.AST | None, b: ast.AST | None) -> bool:
    """A list that became a tuple, or a new key next to unchanged ones."""
    if a is None or b is None:
        return False
    if isinstance(a, (ast.List, ast.Tuple)) and isinstance(b, (ast.List, ast.Tuple)):
        return len(a.elts) == len(b.elts) and all(map(_harmless, a.elts, b.elts))
    ea, eb = _entries(a), _entries(b)
    if ea is not None and eb is not None:
        if isinstance(a, ast.Call) and isinstance(b, ast.Call) and ast.dump(a.func) != ast.dump(b.func):
            return False
        return all(k in eb and _harmless(v, eb[k]) for k, v in ea.items())
    return ast.dump(a) == ast.dump(b)


def _looks_like_clock(name: str, a: str, b: str) -> bool:
    if not (_FLOAT.match(a) and _FLOAT.match(b)):
        return False
    x, y = float(a), float(b)
    if 1.0e9 < x < 4.0e9 and abs(x - y) < 86_400:
        return True
    # Many digits: 0.5 vs 1.5 in `duration` is more likely a real difference.
    return bool(_CLOCK_NAME.search(name)) and min(len(a), len(b)) >= 8


# --- comparison ------------------------------------------------------------


class _Candidate(NamedTuple):
    rank: int
    divergence: Divergence
    good_cause: int | None
    bad_cause: int | None
    good_at: int
    bad_at: int
    independent: bool = False  # on an edited statement whose inputs were equal


class _Unstable:
    """What varied between two recordings of the same good commit."""

    def __init__(self) -> None:
        self.values: dict[tuple[int, str], str] = {}  # (good event, name) -> control value
        self.lines: set[tuple[Loc | None, str]] = set()  # (causing line, name)
        self.steps: set[int] = set()  # causing events of different routes
        self.branches: set[Loc | None] = set()


class _Compare:
    def __init__(self, good: Trace, bad: Trace, control: _Unstable | None = None):
        self.control = control
        self.control_hits = 0
        self.unstable = _Unstable()
        self.edits: _Edits | None = None
        self.edited_a: dict[Loc, Loc | None] = {}  # -> the replacement, if any
        self.edited_b: set[Loc] = set()
        self.split: dict[tuple[int, int], dict[str, tuple[str, str]]] = {}
        self.a = _Side(good)
        self.b = _Side(bad)
        self.functions = _map_functions(self.a.code, self.b.code)
        self.a.known = self.functions.keys()
        self.b.known = set(self.functions.values())
        self.maps: dict = {}
        self.pairs: list[tuple[int, int]] = []
        self.found: list[_Candidate] = []
        self.diverged: dict[tuple[int, int], dict[str, bool]] = {}  # name -> is noise
        self.noise_values: dict[tuple[str, str], None] = {}
        self.ignored: set[str] = set()
        self.cut_short = False
        nodeid_file = bad.nodeid.split("::", 1)[0].replace("\\", "/")
        roots = {n.key[0] for n in self.b.root.items}
        self.test_files = {nodeid_file} if nodeid_file in self.b.code.lines else roots

    # -- walking --

    def run(self) -> None:
        stack = [self._frame(self.a.root, self.b.root)]
        while stack:
            child = next(stack[-1], None)
            if child is None:
                stack.pop()
            else:
                stack.append(self._frame(*child))

    def _line_map(self, na: _Node, nb: _Node, xa: list[_Item], xb: list[_Item]) -> _LineMap:
        def spans(side: _Side, items: list[_Item], main: _Node) -> tuple:
            keys = {}
            for item in items:
                if item.kind == "enter":
                    e = side.events[item.index]
                    keys[item.node.key] = side.code.span(e.file, e.func, e.line)
            return tuple(sorted(keys)), list(keys.values())

        ea, eb = self.a.events[na.start], self.b.events[nb.start]
        names_a, helpers_a = spans(self.a, xa, na)
        names_b, helpers_b = spans(self.b, xb, nb)
        key = (na.key, ea.line, nb.key, eb.line, names_a, names_b)
        if key not in self.maps:
            fa = self.a.code.span(ea.file, ea.func, ea.line)
            fb = self.b.code.span(eb.file, eb.func, eb.line)
            self.maps[key] = _LineMap(self.a.code, self.b.code, fa, fb, helpers_a, helpers_b)
        return self.maps[key]

    def _tokens(self, side: _Side, items: list[_Item], lines: _LineMap | None, good: bool) -> list:
        """Tokens in terms of the bad version's lines, so equality means "same step"."""
        out = []
        for kind, index, node in items:
            if kind == "call":
                name = self.functions[node.key] if good else node.key
                site: object = None
                if lines is not None and node.caller is not None:
                    at = side.loc(node.caller)
                    if good:
                        site = lines.to_b.get(at) if at in lines.strong else None
                    else:
                        site = at if lines.to_a.get(at) in lines.strong else None
                out.append(("call", name, site))
            elif kind in ("line", "yield", "raise"):
                at = side.loc(index)
                if good:
                    mapped = lines.to_b.get(at) if lines else at
                    out.append((kind, mapped) if mapped else (kind, "good only", at))
                else:
                    out.append((kind, at))
            elif kind == "enter":
                out.append((kind, good, index))
            else:
                out.append(kind)
        return out

    def _frame(self, na: _Node, nb: _Node) -> Iterator[tuple[_Node, _Node]]:
        a, b = self.a, self.b
        top = na.parent is None
        xa = a.items(na, a.known.__contains__)
        xb = b.items(nb, b.known.__contains__)
        lines = None if top else self._line_map(na, nb, xa, xb)
        pairs = _match(self._tokens(a, xa, lines, True), self._tokens(b, xb, lines, False))
        if lines is not None:
            for item in xa:
                if item.kind == "line" and lines.edited(a.loc(item.index), True):
                    self.edited_a[a.loc(item.index)] = lines.to_b.get(a.loc(item.index))
            for item in xb:
                if item.kind == "line" and lines.edited(b.loc(item.index), False):
                    self.edited_b.add(b.loc(item.index))
        first_candidate = len(self.found)
        dirty_a: dict[str, None] = {}
        dirty_b: dict[str, None] = {}
        pa = pb = 0
        for x, y in [*pairs, (len(xa), len(xb))]:
            if x > pa or y > pb:
                self._apply(a, xa[pa:x], na, dirty_a)
                self._apply(b, xb[pb:y], nb, dirty_b)
                self._gap(na, nb, xa, xb, pa, x, pb, y, lines)
            if x == len(xa) or y == len(xb):
                break
            ia, ib = xa[x], xb[y]
            pa, pb = x + 1, y + 1
            self.pairs.append((ia.index, ib.index))
            if ia.kind == "call":
                yield ia.node, ib.node
                continue
            self._apply(a, [ia], na, dirty_a)
            self._apply(b, [ib], nb, dirty_b)
            if ia.node is na and ib.node is nb:
                self._values(na, nb, ia, ib, dirty_a, dirty_b, lines)
                dirty_a.clear()
                dirty_b.clear()
            else:
                self._inlined_values(ia, ib, lines)
            if ia.kind in ("return", "yield"):
                self._returned(ia, ib)
            elif ia.kind == "raise":
                self._raised(ia, ib)
        if not top:
            self._contain(na, nb, first_candidate)

    @staticmethod
    def _apply(side: _Side, items: list[_Item], main: _Node, dirty: dict[str, None]) -> None:
        for kind, index, node in items:
            if kind == "call":
                continue
            state = side.state[node.frame]
            e = side.events[index]
            for name in e.gone:
                state.pop(name, None)
            for name, value in e.vars.items():
                if not name.startswith("<"):
                    state[name] = (value, index)
                    if node is main:
                        dirty[name] = None

    # -- values --

    def _values(self, na, nb, ia, ib, dirty_a, dirty_b, lines: _LineMap) -> None:
        state_a, state_b = self.a.state[na.frame], self.b.state[nb.frame]
        if not dirty_a and not dirty_b:
            return
        self._learn_renames(ia, state_a, state_b, dirty_a, dirty_b, lines)
        back = {v: k for k, v in lines.renamed.items()}
        names = {(n, lines.renamed.get(n, n)): None for n in dirty_a}
        names.update({(back.get(n, n), n): None for n in dirty_b})
        frames = (na.frame, nb.frame)
        known = self.diverged.setdefault(frames, {})
        split = self.split.setdefault(frames, {})
        fresh = []
        for name_a, name_b in names:
            if name_a not in state_a or name_b not in state_b:
                continue
            (va, at_a), (vb, at_b) = state_a[name_a], state_b[name_b]
            if va == vb:
                known.pop(name_b, None)
                split.pop(name_b, None)
                continue
            cause_a, cause_b = self.a.setter(name_a, at_a, na), self.b.setter(name_b, at_b, nb)
            if self._moved(lines, cause_a, cause_b):
                continue
            if self.a.is_free(at_a) != self.b.is_free(at_b) and self.a.prev[at_a] == self.b.prev[at_b]:
                # A parameter became a closure variable or back: blame the definition.
                cause_a, cause_b = na.start, nb.start
            else:
                # The side that did not touch the name still needs a line: where it was.
                if name_a not in dirty_a and ia.kind != "start":
                    cause_a = self._counterpart(self.b, cause_b, self.a, ia.index, lines.to_a, cause_a)
                if name_b not in dirty_b and ib.kind != "start":
                    cause_b = self._counterpart(self.a, cause_a, self.b, ib.index, lines.to_b, cause_b)
            fresh.append((cause_b if cause_b is not None else -1, name_a, name_b, va, vb, cause_a, cause_b, at_a, at_b))
        fresh.sort(key=lambda f: f[0])
        for _, name_a, name, va, vb, cause_a, cause_b, at_a, at_b in fresh:
            noise = self._noise(name, va, vb, cause_a, cause_b, known, (name_a, at_a))
            if noise is None:
                continue
            split[name] = (va, vb)
            if known.get(name) is False or noise and name in known:
                continue
            cause_a = self.a.source_of(va, cause_a, at_a)
            cause_b = self.b.source_of(vb, cause_b, at_b)
            where = None
            if ia.kind == "start" and not na.resumed:
                where = self._default(na, nb, name, va, vb, cause_a, cause_b)
            self._add(_NOISE if noise else _REAL, "value", ia.index, ib.index, cause_a, cause_b, name, va, vb, where)
            known[name] = noise

    @staticmethod
    def _counterpart(other: _Side, cause: int | None, side: _Side, at: int, table: dict[Loc, Loc], default: int | None) -> int | None:
        """Where a side ran the line that changed a value only on the other side."""
        last = back = side.prev[at]
        target = table.get(other.loc(cause)) if cause is not None else None
        for _ in range(20):
            if back is None or target is None:
                break
            if side.loc(back) == target:
                return back
            back = side.prev[back]
        return last if last is not None else default

    def _moved(self, lines: _LineMap, cause_a: int | None, cause_b: int | None) -> bool:
        """A statement that only changed place: compare again after both ran it."""
        for side, cause, table in ((self.a, cause_a, lines.to_b), (self.b, cause_b, lines.to_a)):
            if cause is not None and side.loc(cause) not in table and side.text(cause) in lines.moved:
                return True
        return False

    def _learn_renames(self, ia, state_a, state_b, dirty_a, dirty_b, lines: _LineMap) -> None:
        only_a = [n for n in dirty_a if n not in state_b and n not in lines.words_b and n not in lines.renamed]
        if not only_a:
            return
        known = set(lines.renamed.values())
        only_b = [n for n in dirty_b if n not in state_a and n not in lines.words_a and n not in known]
        if len(only_a) != len(only_b):
            return
        for old, new in zip(only_a, only_b):
            if ia.kind != "start":
                ta = self.a.text(self.a.prev[state_a[old][1]])
                tb = self.b.text(self.b.prev[state_b[new][1]])
                ta = re.sub(rf"\b{re.escape(old)}\b", new, ta)
                if not ta or _similarity(ta, tb) < 0.8:
                    continue
            lines.renamed[old] = new

    def _inlined_values(self, ia: _Item, ib: _Item, lines: _LineMap) -> None:
        """Compare a line with its copy in an extracted helper.

        The scopes differ, so only names used by this line and by the line before
        it, when that one is paired too, are comparable.
        """
        if ia.kind not in ("line", "raise") or self.a.loc(ia.index) not in lines.strong:
            return
        state_a, state_b = self.a.state[ia.node.frame], self.b.state[ib.node.frame]
        known = self.diverged.setdefault((ia.node.frame, ib.node.frame), {})
        text = self.a.text(ia.index)
        before_a, before_b = self.a.loc(self.a.prev[ia.index]), self.b.loc(self.b.prev[ib.index])
        if before_a and lines.to_b.get(before_a) == before_b:
            text = f"{self.a.code.text(before_a)} {text}"
        for name in dict.fromkeys(_WORD.findall(text)):
            if name not in state_a or name not in state_b:
                continue
            (va, at_a), (vb, at_b) = state_a[name], state_b[name]
            if va == vb:
                known.pop(name, None)
                continue
            cause_a, cause_b = self.a.setter(name, at_a, ia.node), self.b.setter(name, at_b, ib.node)
            noise = self._noise(name, va, vb, cause_a, cause_b, known, (name, at_a))
            if noise is None or name in known:
                continue
            self._add(_NOISE if noise else _REAL, "value", ia.index, ib.index, cause_a, cause_b, name, va, vb)
            known[name] = noise
            self.split.setdefault((ia.node.frame, ib.node.frame), {})[name] = (va, vb)

    def _returned(self, ia: _Item, ib: _Item) -> None:
        a, b = self.a, self.b
        label = f"<{ia.kind}>"
        va, vb = a.events[ia.index].vars.get(label), b.events[ib.index].vars.get(label)
        if va is None or vb is None or va == vb:
            return
        cause_a, cause_b = a.return_line(ia.index), b.return_line(ib.index)
        known = self.diverged.get((ia.node.frame, ib.node.frame), {})
        noise = self._noise(ia.node.key[1], va, vb, cause_a, cause_b, known, (label, ia.index))
        if noise is None:
            return
        cause_a = a.source_of(va, cause_a, ia.index)
        cause_b = b.source_of(vb, cause_b, ib.index)
        self._add(_NOISE if noise else _REAL, "value", ia.index, ib.index, cause_a, cause_b, label, va, vb)

    def _raised(self, ia: _Item, ib: _Item) -> None:
        va = self.a.events[ia.index].vars.get("<exception>", "")
        vb = self.b.events[ib.index].vars.get("<exception>", "")
        if va == vb:
            return
        noise = self._noise("", va, vb, None, None, {}, ("<exception>", ia.index))
        if noise is None:
            return
        self._add(_NOISE if noise else _REAL, "exception", ia.index, ib.index, ia.index, ib.index, None, va, vb)

    def _noise(self, name, va, vb, cause_a, cause_b, known, slot: tuple[str, int]) -> bool | None:
        """None: equal in substance. True: looks nondeterministic. False: real.

        `slot` is the good side's name for the value and the event that showed it.
        """
        na, nb = _sub(va, _IGNORED), _sub(vb, _IGNORED)
        if na == nb:
            self.ignored.add("memory addresses or temporary paths")
            return None
        if "<masked>" in va + vb and (_hides(va, vb) or _hides(vb, va)):
            self.ignored.add("masked secrets")
            return None
        if _same_sets(na, nb):
            self.ignored.add("set ordering")
            return None
        noisy = _sub(na, _VOLATILE) == _sub(nb, _VOLATILE) or _looks_like_clock(name, va, vb)
        if self.control is None:
            self.unstable.values[slot[1], slot[0]] = vb
            self.unstable.lines.add((self.a.loc(cause_a), slot[0]))
        elif not noisy:
            varied = self.control.values.get((slot[1], slot[0]))
            if varied is not None:
                noisy = _varies_only_as(va, varied, vb)
            elif cause_a is not None and (self.a.loc(cause_a), slot[0]) in self.control.lines:
                # Another run of the same line varied; this one may match by luck.
                noisy = self._same_line(cause_a, cause_b)
            self.control_hits += noisy
        if not noisy and self._same_line(cause_a, cause_b):
            words = set(_WORD.findall(self.a.text(cause_a)))
            used = [known[n] for n in words if n in known and n != name]
            noisy = self._draws_noise(cause_a) or bool(used) and all(used)
        if not noisy:
            for x, y in self.noise_values:
                if va == x and vb == y or len(x) > 5 and va.replace(x, y) == vb:
                    noisy = True
                    break
        if noisy and len(self.noise_values) < 50:
            self.noise_values[va, vb] = None
        return noisy

    def _same_line(self, cause_a: int | None, cause_b: int | None) -> bool:
        if cause_a is None or cause_b is None:
            return False
        return _same_code(self.a.code, self.a.loc(cause_a), self.b.code, self.b.loc(cause_b))

    def _draws_noise(self, cause: int) -> bool:
        text = self.a.code.full_text(self.a.loc(cause))
        if _NOISE_SOURCE.search(text):
            return True
        return any(
            not any(name.rsplit(".", 1)[-1] == call for _, name in self.a.code.functions)
            for call in _NOISE_CALL.findall(text)
        )

    def _independent(self, cause_a: int | None, cause_b: int | None, at_b: int) -> bool:
        """Whether an edited statement made a difference out of equal inputs."""
        la, lb = self.a.loc(cause_a), self.b.loc(cause_b)
        if la not in self.edited_a and lb not in self.edited_b:
            return False
        if cause_a is None or cause_b is None:
            return True
        frames = (self.a.events[cause_a].frame, self.b.events[cause_b].frame)
        known, split = self.diverged.get(frames, {}), self.split.get(frames, {})
        statement = self.b.code.statement(lb)
        reads = statement.reads() if statement else {(w, None) for w in _WORD.findall(self.b.text(cause_b))}
        for name, key in reads:
            if known.get(name) is not False or name not in split:
                continue
            x, y = map(_parsed, split[name])
            if key is not None:
                ex, ey = _entries(x), _entries(y)
                if ex and ey and key in ex and key in ey:
                    x, y = ex[key], ey[key]
            if not _harmless(x, y):
                return False
        # A call made by the statement may have returned something different.
        for c in reversed(self.found[-200:]):
            if c.bad_at <= cause_b:
                break
            d = c.divergence
            if c.rank == _REAL and c.bad_at <= at_b and c.bad_cause != cause_b:
                if d.kind != "value" or not _harmless(_parsed(d.good_value), _parsed(d.bad_value)):
                    return False
        return True

    def _default(self, na, nb, name, va, vb, cause_a, cause_b):
        """The parameter line, when an argument changed because its default did."""
        def default(side: _Side, node: _Node) -> ast.expr | None:
            fn = side.code.functions.get(node.key)
            args = getattr(fn.node, "args", None) if fn else None
            if args is None:
                return None
            positional = [*args.posonlyargs, *args.args]
            found = dict(zip([p.arg for p in reversed(positional)], reversed(args.defaults)))
            found.update({p.arg: d for p, d in zip(args.kwonlyargs, args.kw_defaults) if d})
            return found.get(name)

        da, db = default(self.a, na), default(self.b, nb)
        if da is None or db is None or ast.dump(da) == ast.dump(db):
            return None
        if self.a.text(cause_a) != self.b.text(cause_b):
            if ast.unparse(da) != va or ast.unparse(db) != vb:
                return None
        return (na.key[0], da.lineno), (nb.key[0], db.lineno), nb.key[1]

    # -- unmatched steps --

    def _gap(self, na, nb, xa, xb, a0, a1, b0, b1, lines: _LineMap | None) -> None:
        if not xa or not xb:
            return
        at_end = a1 == len(xa) and b1 == len(xb)
        if at_end and (
            a0 == a1 and self.a.trace.truncated and not na.closed
            or b0 == b1 and self.b.trace.truncated and not nb.closed
        ):
            self.cut_short = True
            return
        sa = self._significant(self.a, xa, a0, a1, lines, True)
        sb = self._significant(self.b, xb, b0, b1, lines, False)
        at_a = xa[a0].index if a0 < len(xa) else xa[-1].index
        at_b = xb[b0].index if b0 < len(xb) else xb[-1].index
        raise_a = sa[1] if sa and sa[1].kind == "raise" else None
        raise_b = sb[1] if sb and sb[1].kind == "raise" else None
        if raise_a or raise_b:
            self._raise_gap(raise_a, raise_b, at_a, at_b, xa, xb, a0, b0)
        elif sa or sb:
            rank = min(s[0] for s in (sa, sb) if s)
            good_cause = self._branch(self.a, sa, xa, a0, a1, lines, rank)
            bad_cause = self._branch(self.b, sb, xb, b0, b1, lines, rank)
            if rank < _STRUCTURAL and self._noisy_branch(na, nb, good_cause, bad_cause):
                rank = _NOISE
            self._add(
                rank, "path",
                sa[1].index if sa else at_a, sb[1].index if sb else at_b,
                good_cause, bad_cause,
            )
        # An exception later in the same stretch is a consequence worth listing.
        for side, items, lo, hi, done in ((self.b, xb, b0, b1, raise_b), (self.a, xa, a0, a1, raise_a)):
            if done is None and (sa or sb) and hi > lo:
                last = next((x for x in reversed(items[max(lo, hi - 3):hi]) if x.kind == "raise"), None)
                if last is not None:
                    is_bad = side is self.b
                    self._raise_gap(None if is_bad else last, last if is_bad else None, at_a, at_b, xa, xb, a0, b0)

    def _significant(self, side, items, lo, hi, lines, good) -> tuple[int, _Item] | None:
        """The first step of a gap that the other side could have run but did not.

        Falls back to the first step of code that only one version has.
        """
        fallback = None
        for at in range(lo, hi):
            item = items[at]
            if item.kind == "raise":
                return _REAL, item
            if item.kind not in ("line", "call"):
                continue
            if lines is None:
                return _REAL, item
            if item.kind == "line" and self._continues(side, item.index):
                continue
            loc = side.loc(item.index if item.kind == "line" else item.node.caller)
            mapped = loc in lines.to_b if good else loc in lines.to_a
            strong = (loc if good else lines.to_a.get(loc)) in lines.strong
            if not mapped:
                fallback = fallback or (_STRUCTURAL, item)
                continue
            rank = _REAL if strong else _EDITED
            if item.kind == "line" and item.node is not items[0].node:
                # Inside an inlined helper: only trust it right after a paired step.
                if at != lo or lo == 0 or items[lo - 1].node is not item.node or items[lo - 1].kind != "line":
                    rank = _EDITED
            return rank, item
        return fallback

    @staticmethod
    def _continues(side: _Side, index: int) -> bool:
        """A further line of the statement already running; depends on formatting."""
        previous = side.prev[index]
        if previous is None or side.events[previous].line == side.events[index].line:
            return False
        return side.code.statement(side.loc(index)) is (side.code.statement(side.loc(previous)) or side)

    def _branch(self, side, found, items, lo, hi, lines, gap_rank) -> int | None:
        """The line event that decided where execution went next."""

        def decided(item: _Item) -> int | None:
            if item.kind == "call":
                return item.node.caller
            at = side.prev[item.index]
            # Look past inserted statements that merely ran after the decision.
            while at is not None and lines is not None:
                loc = side.loc(at)
                if loc in (lines.to_b if side is self.a else lines.to_a) or _BRANCH.match(side.text(at)):
                    break
                at = side.prev[at]
            return at if at is not None else item.node.start

        if found and found[0] != _STRUCTURAL:
            return decided(found[1])
        for item in items[lo:hi]:
            if item.kind == "line" and _BRANCH.match(side.text(item.index)):
                return item.index
        if found and gap_rank == _STRUCTURAL:
            return found[1].index
        if lo < len(items):
            return decided(items[lo])
        last = items[-1]
        return last.index if last.kind == "line" else side.prev[last.index]

    def _noisy_branch(self, na, nb, cause_a, cause_b) -> bool:
        if self.control and cause_a in self.control.steps:
            self.control_hits += 1
            return True
        if not self._same_line(cause_a, cause_b):
            return False
        if self.control and self.a.loc(cause_a) in self.control.branches:
            self.control_hits += 1
            return True
        text = self.b.text(cause_b)
        if self._draws_noise(cause_a):
            return True
        known = self.diverged.get((na.frame, nb.frame), {})
        used = [known[n] for n in set(_WORD.findall(text)) if n in known]
        return bool(used) and all(used)

    def _raise_gap(self, ra, rb, at_a, at_b, xa, xb, a0, b0) -> None:
        a, b = self.a, self.b
        va = a.events[ra.index].vars.get("<exception>", "") if ra else None
        vb = b.events[rb.index].vars.get("<exception>", "") if rb else None
        rank = _REAL
        shown = vb or va or ""
        if shown.startswith(("StopIteration", "StopAsyncIteration", "GeneratorExit")):
            rank = _EDITED
        elif rb and shown.startswith(("AssertionError", "Failed")) and b.events[rb.index].file in self.test_files:
            rank = _SYMPTOM

        def cause(side: _Side, raised, items, lo) -> int | None:
            if raised:
                return raised.index
            item = items[min(lo, len(items) - 1)]
            if item.kind == "call":
                return item.node.caller
            previous = side.prev[item.index]
            return previous if previous is not None else item.node.start

        self._add(
            rank, "exception", ra.index if ra else at_a, rb.index if rb else at_b,
            cause(a, ra, xa, a0), cause(b, rb, xb, b0), None, va, vb,
        )

    # -- candidates --

    def _add(self, rank, kind, good_at, bad_at, good_cause, bad_cause, name=None, va=None, vb=None, where=None) -> None:
        if len(self.found) >= _MAX_CANDIDATES:
            return
        if kind == "exception" and any(
            c.divergence.kind == kind and c.divergence.good_value == va and c.divergence.bad_value == vb
            for c in self.found[-50:]
        ):
            return  # the same exception passing through the callers
        la, lb = self.a.loc(good_cause), self.b.loc(bad_cause)
        if bad_cause is not None:
            func = self.b.events[bad_cause].func
        else:
            func = self.b.events[bad_at].func
        if where:
            la, lb, func = where
        if kind != "value":
            self.unstable.steps.add(good_cause)
            self.unstable.branches.add(la)
        independent = rank == _REAL and (where is not None or self._independent(good_cause, bad_cause, bad_at))
        divergence = Divergence(
            kind, good_at, bad_at,
            la[0] if la else None, la[1] if la else None,
            lb[0] if lb else None, lb[1] if lb else None,
            func, name, va, vb,
        )
        self.found.append(_Candidate(rank, divergence, good_cause, bad_cause, good_at, bad_at, independent))

    def _contain(self, na: _Node, nb: _Node, since: int) -> None:
        """Demote differences inside a call that had no visible outside effect."""
        if len(self.found) == since or na.impure or nb.impure or na.result is None or nb.result is None:
            return
        va = self.a.events[na.result].vars.get("<return>")
        vb = self.b.events[nb.result].vars.get("<return>")
        if va != vb or va in (None, "None"):
            return
        known = self.diverged.get((na.frame, nb.frame), {})
        if any(n in known for n in self.b.events[nb.start].vars):
            return  # different or differently mutated arguments
        for i in range(since, len(self.found)):
            if self.found[i].rank < _CONTAINED:
                self.found[i] = self.found[i]._replace(rank=_CONTAINED)

    # -- result --

    def result(self) -> Comparison:
        out = Comparison(first=None, aligned=self._aligned())
        self.suspects: list = []
        level = 0  # 0 high, 1 medium, 2 low

        def because(at_least: int, text: str) -> None:
            nonlocal level
            level = max(level, at_least)
            out.reasons.append(text)

        good, bad = self.a.trace, self.b.trace
        if not good.events or not bad.events:
            because(2, "At least one trace contains no events.")
        first = None
        if self.found:
            at = min(range(len(self.found)), key=lambda i: (self.found[i].rank, i))
            at, passed_over = self._prefer(at)
            first = self.found[at]
            out.others = self._others(at)
            out.first = first.divergence
        if first is None:
            if good.outcome != bad.outcome:
                because(2, "The outcomes differ, but the recorded steps and values do not.")
        elif first.rank == _REAL:
            self._strict(first, passed_over, because)
        else:
            because(*{
                _EDITED: (1, "The runs took different routes through edited code; this may be refactoring."),
                _SYMPTOM: (2, "The failing assertion is the only observed difference; its cause was not visible in the recorded values."),
                _CONTAINED: (2, "The difference is inside a call that returned the same value in both runs."),
                _STRUCTURAL: (2, "Only structural differences were found: code that exists in one version but no different value."),
                _NOISE: (2, "The only differences look nondeterministic, such as times, random values or ids."),
            }[first.rank])

        for d in out.others:
            self._pinpoint(d, None)
        skipped = Counter(c.rank for c in self.found[: self.found.index(first)] if c.rank > first.rank) if first else {}
        if skipped.get(_NOISE):
            because(0, f"Ignored {skipped[_NOISE]} earlier difference(s) that look nondeterministic.")
        soft = sum(n for rank, n in skipped.items() if rank != _NOISE)
        if soft:
            because(0, f"Skipped {soft} earlier difference(s) that look like refactoring.")
        if self.control_hits:
            because(0, f"Ignored {self.control_hits} difference(s) that also vary between two runs of the good commit.")
        if self.ignored:
            hidden = "masked secrets" in self.ignored
            because(int(hidden), f"Ignored differences in {' and '.join(sorted(self.ignored))}.")

        for label, trace in (("good", good), ("bad", bad)):
            if trace.truncated:
                because(1, f"The {label} trace was truncated; differences after its end are not visible.")
        warnings = " ".join([*good.warnings, *bad.warnings])
        if "other threads" in warnings:
            because(1, "Project code also ran in other threads, which were not recorded.")
        if "missed some steps" in warnings:
            because(1, "The recorder missed some steps.")
        if good.python and bad.python and good.python.split(".")[:2] != bad.python.split(".")[:2]:
            because(1, f"The runs used different Python versions ({good.python} and {bad.python}).")
        if (good.outcome, bad.outcome) != ("passed", "failed"):
            because(1, f"Expected a passing and a failing run, got {good.outcome!r} and {bad.outcome!r}.")
        self._alignment_quality(first, because)
        out.confidence = ("high", "medium", "low")[level]
        out.edited = self.suspects
        return out

    def _prefer(self, at: int) -> tuple[int, int | None]:
        """Pass over an early difference that never reaches the failure.

        Only when an independent edited line that does reach it differs later.
        Returns the chosen index and the one passed over, if any.
        """
        first = self.found[at]
        rivals = [
            i for i in range(at + 1, len(self.found))
            if self.found[i].independent and self.found[i].rank == _REAL
            and not self._same_place(self.found[i].divergence, first.divergence)
        ]
        if first.rank != _REAL or first.divergence.kind != "value" or not rivals:
            return at, None
        reached = _reaching(self.b)
        if reached is None or first.bad_cause is None or first.bad_cause in reached:
            return at, None
        for i in rivals:
            c = self.found[i]
            if c.divergence.kind != "value" or c.bad_cause in reached:
                return i, at
        return at, None

    def _same_place(self, d: Divergence, e: Divergence) -> bool:
        return self._key(_place(d, True), _place(d, False)) == self._key(_place(e, True), _place(e, False))

    def _key(self, la: Loc | None, lb: Loc | None):
        """Identifies an edited statement: in the bad version unless it was removed."""
        code, loc = self.b.code, lb
        if la in self.edited_a and lb not in self.edited_b:
            replacement = self.edited_a[la]
            code, loc = (self.b.code, replacement) if replacement else (self.a.code, la)
        if loc is None:
            return None
        found = code.statement(loc)
        return code is self.b.code, loc[0], found.start if found else loc[1]

    def _strict(self, first: _Candidate, passed_over: int | None, because) -> None:
        """Allow "high" only when the blamed statement is the only edit that ran."""
        d = first.divergence
        if passed_over is not None:
            e = self.found[passed_over].divergence
            because(
                0 if self._never_read(e) else 1,
                f"An earlier difference at {e.bad_file}:{e.bad_line} does not visibly reach the failure.",
            )
        elif self._never_read(d):
            because(1, "The changed variable is never read, so it may not explain the failure.")

        edits = self.edits = _Edits(self.a.code, self.b.code, self.functions)
        ran_a, ran_b, called = self._executed()
        la, lb = _place(d, True), _place(d, False)
        blamed = edits.find(self.b.code, lb) or edits.find(self.a.code, la)
        active = [e for e in edits.active(ran_a, ran_b, called) if e is not blamed and not edits.dead(e)]
        if lb is None:
            because(1, "The value came from code that was not recorded.")
        elif blamed is None:
            constants = self._changed_constants(d)
            if constants:
                because(1, f"The line itself did not change, but {', '.join(constants)} did.")
            else:
                because(1, "The line itself did not change; the cause may be data or code that was not recorded.")
        if active:
            if blamed is None:
                self.suspects = [[e.good and list(e.good), e.bad and list(e.bad)] for e in active]
            because(1, f"Other edited lines also ran or were used: {_listed([e.label() for e in active])}.")
        if edits.unreadable:
            because(1, f"Some changed files could not be parsed: {_listed(edits.unreadable)}.")
        missing = {e.file for t in (self.a, self.b) for e in t.events if e.file not in t.code.trees}
        if missing - set(edits.unreadable):
            because(1, f"The source of some recorded files is not usable: {_listed(sorted(missing))}.")
        if self._masked(first, {id(e) for e in (*active, blamed) if e}, edits):
            because(1, "A masked value is involved, and it may differ between the runs.")
        self._pinpoint(d, because, first)

    def _executed(self) -> tuple[set[Loc], set[Loc], set[str]]:
        """Statements either run started before the failure, and functions called."""
        a, b = self.a, self.b
        end_a, end_b = len(a.events), len(b.events)
        # The good run goes on after the point where the bad one failed.
        top = next((n for n in reversed(b.root.items)), None)
        if top is not None and b.trace.outcome != "passed":
            last = next((i for i in range(end_b - 1, -1, -1)
                         if b.events[i].frame == top.frame and b.events[i].kind == "line"), None)
            at = next((i for i, j in reversed(self.pairs) if j == last), None)
            if at is not None:
                frame = a.events[at].frame
                end_a = next((i for i in range(at + 1, end_a)
                              if a.events[i].frame == frame and a.events[i].kind == "line"
                              and a.code.statement(a.loc(i)) is not a.code.statement(a.loc(at))), end_a)
        ran: list[set[Loc]] = []
        called: set[str] = set()
        for side, end in ((a, end_a), (b, end_b)):
            seen = set()
            for e in side.events[:end]:
                if e.kind == "line":
                    seen.add((e.file, e.line))
                elif e.kind == "call":
                    called.update(e.func.split("."))
            starts = set()
            for loc in seen:
                statement = side.code.statement(loc)
                starts.add((loc[0], statement.start) if statement else loc)
            ran.append(starts)
        return ran[0], ran[1], called

    def _masked(self, first: _Candidate, wanted: set[int], edits: _Edits) -> bool:
        """Whether the blamed or an earlier edited line touches a hidden value."""
        for side, until, cause in ((self.a, first.good_at, first.good_cause), (self.b, first.bad_at, first.bad_cause)):
            hidden: dict[int, set[str]] = {}
            touched: dict[Loc, set[str] | None] = {}
            callers = {n.start: n.caller for nodes in side.called.values() for n in nodes}

            def words(i: int | None) -> set[str] | None:
                """Words of an interesting line, or None for other lines."""
                if i is None:
                    return None
                loc = side.loc(i)
                if loc not in touched:
                    edit = edits.find(side.code, loc)
                    ours = edit is not None and id(edit) in wanted or loc == side.loc(cause)
                    touched[loc] = set(_WORD.findall(side.code.full_text(loc))) if ours else None
                    if ours and "<masked>" in side.code.full_text(loc):
                        touched[loc].add("<masked>")
                return touched[loc]

            for i, e in enumerate(side.events[: until + 1]):
                names = hidden.setdefault(e.frame, {"<masked>"})
                for name in e.gone:
                    names.discard(name)
                wrote = False
                for name, value in e.vars.items():
                    if "<masked>" in value:
                        names.add(name)
                        wrote = True
                    else:
                        names.discard(name)
                source = side.prev[i] if side.prev[i] is not None else callers.get(i)
                if wrote and words(source) is not None:
                    return True
                if e.kind == "line" and not names.isdisjoint(words(i) or ()):
                    return True
        return False

    def _never_read(self, d: Divergence) -> bool:
        """A plain local that the function never uses after assigning it."""
        if d.kind != "value" or not d.name or d.name.startswith("<") or d.bad_file is None:
            return False
        fn = self.b.code.functions.get((d.bad_file, d.func))
        statement = self.b.code.statement(_place(d, False))
        if fn is None or statement is None or not isinstance(statement.nodes[0], (ast.Assign, ast.AnnAssign)):
            return False
        names = [n for n in ast.walk(fn.node) if isinstance(n, ast.Name) and n.id == d.name]
        stored = any(isinstance(n.ctx, ast.Store) for n in names)
        return stored and not any(isinstance(n.ctx, ast.Load) for n in names)

    def _pinpoint(self, d: Divergence, because, first: _Candidate | None = None) -> None:
        """Within an edited multi-line statement, name the line that was edited.

        With several edited lines, use the one that explains the differing key
        or argument, or else the first line of the statement.
        """
        la, lb = _place(d, True), _place(d, False)
        a, b = self.a.code, self.b.code
        sa, sb = a.statement(la), b.statement(lb)
        if sa is None or sb is None or sa.dump() == sb.dump() or sa.start == sa.end and sb.start == sb.end:
            return
        if type(sa.nodes[0]) is not type(sb.nodes[0]) or not self._counterparts(la, lb):
            return
        good, bad = set(), set()
        for x, y in _expression_edits(sa, sb):
            if x is None or y is None:
                good |= {x.lineno} if x is not None else set()
                bad |= {y.lineno} if y is not None else set()
                continue
            rows_x = [(i, a.text((la[0], i))) for i in range(x.lineno, x.end_lineno + 1)]
            rows_y = [(i, b.text((lb[0], i))) for i in range(y.lineno, y.end_lineno + 1)]
            pairs = _match([t for _, t in rows_x], [t for _, t in rows_y])
            good |= {i for k, (i, _) in enumerate(rows_x) if k not in {p for p, _ in pairs}}
            bad |= {i for k, (i, _) in enumerate(rows_y) if k not in {q for _, q in pairs}}
        # Compound statements list their body in end_lineno; keep to the header.
        good, bad = {i for i in good if i <= sa.end}, {i for i in bad if i <= sb.end}
        is_def = isinstance(sb.nodes[0], (ast.FunctionDef, ast.AsyncFunctionDef))
        if len(good) <= 1 and len(bad) <= 1:
            d.good_line = min(good, default=d.good_line)
            d.bad_line = min(bad, default=d.bad_line)
            return
        if not is_def:
            d.good_line = self._explaining_line(d, first, self.a, sa, good) or sa.start
            d.bad_line = self._explaining_line(d, first, self.b, sb, bad) or sb.start
        if because:
            names = [f"{lb[0]}:{i}" for i in sorted(bad)] or [f"{la[0]}:{i} (removed)" for i in sorted(good)]
            because(1, f"The statement has several edited lines: {_listed(names)}.")

    def _counterparts(self, la: Loc, lb: Loc) -> bool:
        """Whether two edited places are versions of one statement."""
        sa, sb = self.a.code.statement(la), self.b.code.statement(lb)
        edits = self.edits
        if edits is None:
            edits = self.edits = _Edits(self.a.code, self.b.code, self.functions)
        edit = edits.at.get((True, (la[0], sa.start)))
        return edit is not None and edit is edits.at.get((False, (lb[0], sb.start)))

    def _explaining_line(self, d: Divergence, first, side: _Side, statement: _Statement, lines: set[int]) -> int | None:
        node = statement.nodes[0]
        found: ast.AST | None = None
        before, after = _entries(_parsed(d.good_value or "")), _entries(_parsed(d.bad_value or ""))
        shown = _entries(getattr(node, "value", None))
        if before and after and shown:
            keys = [k for k in before if k in after and ast.dump(before[k]) != ast.dump(after[k])]
            if len(keys) == 1:
                found = shown.get(keys[0])
        elif first is not None and d.kind == "value":
            at = first.good_at if side is self.a else first.bad_at
            event = side.events[at]
            fn = side.code.functions.get((event.file, event.func))
            args = getattr(fn.node, "args", None) if fn and event.kind == "call" else None
            path = event.func.split(".")
            called = path[-2] if path[-1] == "__init__" and len(path) > 1 else path[-1]
            calls = [n for _, part in statement._parts()
                     for top in (part if isinstance(part, list) else [part]) if isinstance(top, ast.AST)
                     for n in ast.walk(top)
                     if isinstance(n, ast.Call) and getattr(n.func, "attr", getattr(n.func, "id", None)) == called]
            if args is not None and len(calls) == 1:
                call = calls[0]
                names = [p.arg for p in (*args.posonlyargs, *args.args)]
                if names[:1] in (["self"], ["cls"]):
                    names = names[1:]
                plain = not any(isinstance(x, ast.Starred) for x in call.args)
                given = dict(zip(names, call.args)) if plain else {}
                given.update({k.arg: k.value for k in call.keywords if k.arg})
                found = given.get(d.name)
        if found is None:
            return None
        return min((i for i in lines if found.lineno <= i <= found.end_lineno), default=None)

    def _changed_constants(self, d: Divergence) -> list[str]:
        """Module or class level names used by the line whose value was edited."""
        def constants(code: _Code, file: str) -> dict[str, str]:
            found = {}
            stack = [code.trees[file]] if file in code.trees else []
            while stack:
                for node in stack.pop().body:
                    if isinstance(node, ast.ClassDef):
                        stack.append(node)
                    elif isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value:
                        for target in getattr(node, "targets", None) or [node.target]:
                            if isinstance(target, ast.Name):
                                found[target.id] = ast.dump(node.value)
            return found

        before, after = constants(self.a.code, d.good_file or ""), constants(self.b.code, d.bad_file or "")
        words = dict.fromkeys(_WORD.findall(self.b.code.full_text((d.bad_file, d.bad_line))))
        return [w for w in words if w in before and w in after and before[w] != after[w]]

    def _alignment_quality(self, first: _Candidate | None, because) -> None:
        total = len(self.a.events) + len(self.b.events)
        if total < 20:
            return
        if first is not None:
            before = first.good_at + first.bad_at
            paired = sum(1 for i, j in self.pairs if i < first.good_at and j < first.bad_at)
            if before >= 20 and 2 * paired < 0.4 * before:
                because(2, "Few steps before the difference could be aligned between the versions.")
                return
        ratio = 2 * len(self.pairs) / total
        if ratio < 0.3:
            because(1, f"Only {ratio:.0%} of the recorded steps could be aligned.")

    def _others(self, at: int) -> list[Divergence]:
        out: list[Divergence] = []
        chosen = self.found[at].divergence
        values = {(chosen.good_value, chosen.bad_value)}
        places = {(chosen.kind, chosen.bad_file, chosen.bad_line, chosen.name)}
        for c in self.found[at + 1 :]:
            d = c.divergence
            place = (d.kind, d.bad_file, d.bad_line, d.name)
            if c.rank >= _STRUCTURAL or place in places:
                continue
            if d.kind == "value" and (d.good_value, d.bad_value) in values:
                continue  # the same wrong value being passed along
            places.add(place)
            values.add((d.good_value, d.bad_value))
            out.append(d)
            if len(out) == MAX_OTHERS:
                break
        return out

    def _aligned(self) -> list[tuple[int | None, int | None]]:
        out: list[tuple[int | None, int | None]] = []
        i = j = 0
        for x, y in [*self.pairs, (len(self.a.events), len(self.b.events))]:
            if x < i or y < j:
                continue
            out.extend((k, None) for k in range(i, x))
            out.extend((None, k) for k in range(j, y))
            if x < len(self.a.events) and y < len(self.b.events):
                out.append((x, y))
            i, j = x + 1, y + 1
        return out


def _listed(names: list[str]) -> str:
    more = f" and {len(names) - 5} more" if len(names) > 5 else ""
    return ", ".join(names[:5]) + more


def _place(d: Divergence, good: bool) -> Loc | None:
    file, line = (d.good_file, d.good_line) if good else (d.bad_file, d.bad_line)
    return (file, line) if file is not None and line is not None else None


def _reaching(side: _Side) -> set[int] | None:
    """Line events whose values may flow into the final exception.

    A backward slice over locals, arguments and return values. It includes too
    much rather than too little, but cannot see globals or unrecorded code.
    """
    events = side.events
    last = next((i for i in range(len(events) - 1, -1, -1) if events[i].kind == "raise"), None)
    if last is None:
        return None
    error = events[last].vars.get("<exception>")
    changes: dict[tuple[int, str], list[int]] = {}
    branches: dict[int, list[int]] = {}
    callers: dict[int, int | None] = {}
    for i, e in enumerate(events):
        for name in e.vars:
            changes.setdefault((e.frame, name), []).append(i)
        if e.kind == "line" and _BRANCH.match(side.text(i)):
            branches.setdefault(e.frame, []).append(i)
    for caller, nodes in side.called.items():
        for node in nodes:
            callers.setdefault(node.frame, caller)

    def origin(i: int) -> int | None:
        return side.prev[i] if side.prev[i] is not None else callers.get(events[i].frame)

    reached: set[int] = set()
    frames: set[int] = set()
    taken: dict[tuple[int, str], int] = {}  # changes of a container followed so far
    words: dict[Loc, set[str]] = {}
    work: list[int | None] = []
    for i in range(last, -1, -1):
        if events[i].kind == "raise" and events[i].vars.get("<exception>") == error:
            work.append(side.prev[i])
    while work:
        i = work.pop()
        if i is None or i in reached:
            continue
        reached.add(i)
        frame = events[i].frame
        if frame not in frames:
            frames.add(frame)
            work.append(callers.get(frame))
            work.extend(branches.get(frame, ()))
        loc = side.loc(i)
        if loc not in words:
            words[loc] = set(_WORD.findall(side.code.full_text(loc)))
        for name in words[loc]:
            seen = changes.get((frame, name))
            if not seen:
                continue
            upto = bisect_right(seen, i)
            value = events[seen[upto - 1]].vars[name] if upto else ""
            # Containers and objects collect parts from every earlier change.
            start = max(0, upto - 1)
            if value[-1:] in (")", "]", "}", ">") or value.endswith("..."):
                start = taken.get((frame, name), 0)
                taken[frame, name] = max(start, upto)
            work.extend(origin(j) for j in seen[start:upto])
        for node in side.called.get(i, ()):
            own = [j for j in node.items if not isinstance(j, _Node)]
            for j in own:
                if events[j].kind == "return":
                    work.append(side.return_line(j))
                elif events[j].kind == "raise" or j == own[-1]:
                    work.append(side.prev[j])
            for name in events[node.start].vars:
                work.extend(origin(j) for j in changes[node.frame, name][1:])
    return reached


def _unstable_parts(good: Trace, control: Trace) -> tuple[_Unstable | None, str | None]:
    """What varied between two good runs, and a caveat about the second one."""
    if not control.events:
        return None, "The second recording of the good commit is empty, so it was not used."
    if any(control.sources[f] != t for f, t in good.sources.items() if f in control.sources):
        return None, "The second recording of the good commit has different code, so it was not used."
    if control.outcome != good.outcome:
        return None, f"The good commit ended as {good.outcome!r} and then as {control.outcome!r}."
    work = _Compare(good, control)
    work.run()
    caveat = "The second recording of the good commit was truncated." if control.truncated and not good.truncated else None
    return work.unstable, caveat


def compare(good: Trace, bad: Trace, control: Trace | None = None) -> Comparison:
    """Compare a passing and a failing recording of the same test.

    `control` is a second recording of the good commit. Whatever differs between
    the two good runs is nondeterministic and never blamed on the bad commit.
    """
    unstable, caveat = _unstable_parts(good, control) if control is not None else (None, None)
    work = _Compare(good, bad, unstable or _Unstable())
    work.run()
    result = work.result()
    if caveat:
        result.reasons.append(caveat)
        if control.outcome != good.outcome and result.confidence == "high":
            result.confidence = "medium"
    return result
