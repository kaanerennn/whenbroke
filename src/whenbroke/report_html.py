"""Render a Report as one offline HTML file. Recorded text is untrusted."""

from __future__ import annotations

import base64
import hashlib
import json
import re
from html import escape

from .model import Commit, Report, Trace
from .report_md import Answer, answer, clean, clip, edited_lines, place

DIFF_LINES = 3000
DIFF_CHARS = 400_000
KINDS = {"call": 0, "line": 1, "return": 2, "raise": 3}
HEADLINE_LIMIT = 60


# Data for the replay -----------------------------------------------------

class _Strings:
    """Every distinct string is stored once; long traces repeat most values."""

    def __init__(self) -> None:
        self.items: list[str] = []
        self.index: dict[str, int] = {}

    def add(self, text: object) -> int:
        text = str(text)
        found = self.index.get(text)
        if found is None:
            found = self.index[text] = len(self.items)
            self.items.append(text)
        return found


def _changed_lines(diff: str) -> tuple[dict[str, list[int]], dict[str, list[int]]]:
    """Line numbers removed from the old and added to the new version, per file."""
    old: dict[str, list[int]] = {}
    new: dict[str, list[int]] = {}
    old_file = new_file = None
    old_line = new_line = old_left = new_left = 0
    for line in diff.split("\n"):
        if old_left > 0 or new_left > 0:  # inside a hunk, "--- x" is a removed line
            if line.startswith("-"):
                if old_file:
                    old.setdefault(old_file, []).append(old_line)
                old_line, old_left = old_line + 1, old_left - 1
            elif line.startswith("+"):
                if new_file:
                    new.setdefault(new_file, []).append(new_line)
                new_line, new_left = new_line + 1, new_left - 1
            elif not line.startswith("\\"):
                old_line, new_line = old_line + 1, new_line + 1
                old_left, new_left = old_left - 1, new_left - 1
        elif line.startswith("--- "):
            old_file = line[6:].rstrip("\t\r") if line.startswith("--- a/") else None
        elif line.startswith("+++ "):
            new_file = line[6:].rstrip("\t\r") if line.startswith("+++ b/") else None
        elif match := re.match(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", line):
            old_line, new_line = int(match[1]), int(match[3])
            old_left = 1 if match[2] is None else int(match[2])
            new_left = 1 if match[4] is None else int(match[4])
    return old, new


def _side(trace: Trace | None, commit: Commit | None, changed: dict[str, list[int]],
          cause: tuple[str | None, int | None], strings: _Strings) -> dict:
    side: dict = {"sha": commit.short if commit else "", "events": [], "files": {},
                  "outcome": trace.outcome if trace else "", "cause": None}
    if trace is None:
        return side
    frames: dict[int, int] = {}
    for e in trace.events:
        frame = frames.setdefault(e.frame, len(frames))
        values: list[int] = []
        for name, value in e.vars.items():
            values += [strings.add(name), strings.add(value)]
        row: list = [KINDS.get(e.kind, 1), strings.add(e.file), e.line, strings.add(e.func),
                     frame, e.depth]
        if values or e.gone:
            row.append(values)
        if e.gone:
            row.append([strings.add(name) for name in e.gone])
        side["events"].append(row)
    for file in dict.fromkeys(e.file for e in trace.events):
        side["files"][strings.add(file)] = [
            strings.add(trace.sources[file]) if file in trace.sources else -1,
            changed.get(file, []),
        ]
    if cause[0] and cause[1]:
        side["cause"] = [strings.add(cause[0]), cause[1]]
    return side


def _find(pairs: list[tuple[int | None, int | None]], good: int | None, bad: int | None) -> int | None:
    """The replay step that shows good and bad, or the closest one."""
    if good is None and bad is None:
        return None
    partial = None
    for i, (g, b) in enumerate(pairs):
        if (g, b) == (good, bad):
            return i
        hit = (good is not None and g == good) or (bad is not None and b == bad)
        if hit and partial is None:
            partial = i
    if partial is not None:
        return partial
    for i, (g, b) in enumerate(pairs):
        if (good is not None and g is not None and g >= good) or (
            bad is not None and b is not None and b >= bad
        ):
            return i
    return None


def _join_split(pairs: list[tuple[int | None, int | None]], good: int | None, bad: int | None) -> None:
    """After a split the two next steps are unmatched and may be listed apart.
    Show them together, because their contrast is the answer."""
    if (good, None) in pairs and (None, bad) in pairs:
        a, b = sorted((pairs.index((good, None)), pairs.index((None, bad))))
        pairs[a] = (good, bad)
        del pairs[b]


def _data(report: Report) -> dict | None:
    """None when there is nothing trustworthy to replay."""
    if report.status not in ("found", "no_divergence"):
        return None
    good, bad = report.good_trace, report.bad_trace
    n_good, n_bad = len(good.events) if good else 0, len(bad.events) if bad else 0
    if not n_good and not n_bad:
        return None
    comparison = report.comparison
    first = comparison.first if comparison and report.status == "found" else None

    def index(value: int | None, size: int) -> int | None:
        return value if value is not None and 0 <= value < size else None

    pairs = [(index(g, n_good), index(b, n_bad)) for g, b in (comparison.aligned if comparison else [])]
    pairs = [p for p in pairs if p != (None, None)]
    paired = bool(pairs)
    if not pairs:
        pairs = [(index(i, n_good), index(i, n_bad)) for i in range(max(n_good, n_bad))]

    if first and first.good_index is not None and first.bad_index is not None:
        _join_split(pairs, first.good_index, first.bad_index)

    strings = _Strings()
    removed, added = _changed_lines(report.diff)
    others = []
    for d in comparison.others if comparison else []:
        step = _find(pairs, d.good_index, d.bad_index)
        name = {"<return>": "return value", "<yield>": "yielded value", None: {"path": "different path", "exception": "exception"}
                .get(d.kind, "value")}.get(d.name, d.name)
        if step is not None:
            others.append([step, f"{name} in {d.func}", place(d.bad_file or d.good_file,
                                                             d.bad_line or d.good_line) or ""])
    return {
        "good": _side(good, report.good, removed,
                      (first.good_file, first.good_line) if first else (None, None), strings),
        "bad": _side(bad, report.bad, added,
                     (first.bad_file, first.bad_line) if first else (None, None), strings),
        "pairs": [-1 if i is None else i for pair in pairs for i in pair],
        "paired": paired,
        "jump": _find(pairs, first.good_index, first.bad_index) if first else None,
        "kind": first.kind if first else None,
        "others": others,
        "strings": strings.items,
    }


def embed(data: object) -> str:
    """JSON that cannot end its script element. ASCII output covers U+2028."""
    text = json.dumps(data, ensure_ascii=True, separators=(",", ":"))
    return text.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


# Static parts ------------------------------------------------------------

def _t(text: object) -> str:
    return escape(clean(text))


def _segments(result: Answer) -> str:
    return "".join(
        _t(text) if style == "text"
        else f'<code class="{"name" if style == "code" else style}">{_t(text)}</code>'
        for style, text in result.sentence
    )


def _byline(report: Report) -> str:
    """Directly under the headline: what the commit was and how sure this is."""
    if report.bad is None:
        return ""
    commit = report.bad
    text = (f'<strong>{_t(clip(commit.subject, 160))}</strong> '
            f'<span class="muted">by {_t(clip(commit.author, 80))}, {_date(commit.date)}</span>')
    if report.comparison and report.status == "found":
        text += f' <span class="sure">Confidence: {_t(report.comparison.confidence)}</span>'
    return f'<p class="byline">{text}</p>'


def _date(text: str) -> str:
    match = re.match(r"(\d{4}-\d\d-\d\d)[T ](\d\d:\d\d)", text or "")
    return f"{match[1]} {match[2]}" if match else _t(clip(text or "", 40))


def _commit(title: str, commit: Commit | None) -> str:
    if commit is None:
        return ""
    return (f'<div><dt>{title}</dt><dd><code>{_t(commit.sha[:12])}</code> '
            f'<strong>{_t(clip(commit.subject, 200))}</strong>'
            f'<span class="muted">{_t(clip(commit.author, 80))}, {_date(commit.date)}</span></dd></div>')


def _items(items: list[str], tag: str = "ul") -> str:
    return f"<{tag}>" + "".join(f"<li>{_t(clip(i, 1000))}</li>" for i in items) + f"</{tag}>"


def _facts(report: Report) -> str:
    out = [_commit("First failing commit", report.bad), _commit("Last passing commit", report.good)]
    comparison = report.comparison
    title, edits = edited_lines(report)
    if edits:
        rows = "".join(f"<li><code>{_t(clip(at, 200))}</code> <code>{_t(clip(code, 160))}</code></li>"
                       for at, code in edits)
        out.append(f'<div><dt>Edited lines</dt><dd><span class="muted">{_t(title)}:</span><ul>{rows}</ul></dd></div>')
    if comparison and report.status == "found":
        level = comparison.confidence
        bars = {"high": 3, "medium": 2, "low": 1}.get(level, 0)
        meter = "".join(f'<i class="{"on" if i < bars else ""}"></i>' for i in range(3))
        why = _items(comparison.reasons) if comparison.reasons else (
            '<span class="muted">Nothing in the recordings weakens this result.</span>'
            if level == "high" else "")
        out.append(f'<div><dt>Confidence</dt><dd><strong class="level">{_t(level.capitalize())}'
                   f'<span class="meter" aria-hidden="true">{meter}</span></strong>{why}</dd></div>')
    if report.tested:
        skipped = (f'<span class="muted">{report.skipped} could not be tested</span>'
                   if report.skipped else "")
        noun = "commit" if report.tested == 1 else "commits"
        out.append(f"<div><dt>Search</dt><dd><strong>{report.tested} {noun} tested</strong>{skipped}</dd></div>")
    body = "".join(out)
    return f'<dl class="facts">{body}</dl>' if body else ""


def _strip(result: Answer) -> str:
    if result.good is None or result.bad is None:
        return ""

    def value(text: str, words: bool, side: str) -> str:
        return f'<em>{_t(text)}</em>' if words else f'<code class="{side}">{_t(text)}</code>'

    return (
        '<section class="first" aria-label="First observed difference">'
        f'<h2>First observed difference<code>{_t(result.label)}</code></h2>'
        f'<p><span class="tag good">Passing</span>{value(result.good, result.good_words, "good")}</p>'
        '<p class="arrow" aria-hidden="true">&rarr;</p>'
        f'<p><span class="tag bad">Failing</span>{value(result.bad, result.bad_words, "bad")}</p></section>'
    )


def _diff(report: Report) -> str:
    if not report.diff.strip():
        return ""
    text = report.diff[:DIFF_CHARS]
    lines = text.split("\n")
    cut = len(lines) > DIFF_LINES or len(text) < len(report.diff)
    out, left = [], [0, 0]
    for line in lines[:DIFF_LINES]:
        style = ""
        if left[0] > 0 or left[1] > 0:
            if line.startswith("-"):
                style, left[0] = "del", left[0] - 1
            elif line.startswith("+"):
                style, left[1] = "ins", left[1] - 1
            elif not line.startswith("\\"):
                left = [left[0] - 1, left[1] - 1]
        elif match := re.match(r"@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@", line):
            style = "hunk"
            left = [1 if n is None else int(n) for n in match.groups()]
        elif line.startswith("diff --git "):
            style = "file"
        elif line:
            style = "meta"
        shown = "\t".join(_t(part) for part in line.rstrip("\r").split("\t"))
        out.append(f'<span class="{style}">{shown}\n</span>' if style else f"<span>{shown}\n</span>")
    note = '<p class="muted">The diff is too long to show in full. Use git diff to see the rest.</p>' if cut else ""
    return (f'<section><h2>Changes in this commit</h2><p class="diff-key">'
            f'<span>&minus; passing version</span><span>+ failing version</span></p>'
            f'<pre class="diff" tabindex="0" aria-label="Git diff">{"".join(out)}</pre>{note}</section>')


def _failure(report: Report) -> str:
    failure = report.bad_trace.failure if report.bad_trace else None
    if failure is None:
        return ""
    at = place(failure.file, failure.line)
    where = f'<p class="muted">at <code>{_t(at)}</code></p>' if at else ""
    lines = "\n".join(_t(x) for x in f"{failure.type}: {failure.message}"[:5000].splitlines())
    return f'<section><h2>How the test fails</h2><pre class="failure" tabindex="0" aria-label="Test failure">{lines}</pre>{where}</section>'


def _notes(report: Report) -> str:
    notes = list(report.notes)
    for side, trace in (("passing", report.good_trace), ("failing", report.bad_trace)):
        if trace and trace.truncated:
            notes.append(f"The {side} recording reached its size limit; later steps are missing.")
    return f"<section><h2>Notes</h2>{_items(notes)}</section>" if notes else ""


def _pane(side: str, title: str, commit: Commit | None) -> str:
    sha = f" <code>{_t(commit.short)}</code>" if commit else ""
    return f"""<section class="pane {side}" aria-label="{title} run">
<header><h3><span class="tag {side}">{title}</span>{sha}</h3><p id="{side}-at" class="at"></p></header>
<div id="{side}-code" class="code" tabindex="0" role="region" aria-label="Source, {title.lower()} run"><div class="rows"></div></div>
<p id="{side}-state" class="state"></p>
</section>"""


def _replay(report: Report, jump: int | None) -> str:
    button = ('<button id="jump" type="button" class="main" title="Key: D">Go to first difference</button>'
              if jump is not None else "")
    return f"""<section class="replay" id="replay" aria-label="Replay of both runs" hidden>
<div class="controls">
<button id="prev" type="button" title="Key: left arrow">Back</button>
<button id="play" type="button" title="Key: space" aria-pressed="false">Play</button>
<button id="next" type="button" title="Key: right arrow">Next</button>
{button}
<label>Speed <select id="speed"><option value="1">1×</option><option value="10">10×</option><option value="100">100×</option></select></label>
<output id="where" aria-live="polite"></output>
</div>
<div class="timeline" id="timeline">
<div id="flag" class="flag" hidden>runs split</div>
<div class="track"><canvas id="lanes" aria-hidden="true"></canvas><div id="head" class="head" aria-hidden="true"></div>
<input id="scrub" type="range" min="0" value="0" step="1" aria-label="Step"></div>
<p class="legend muted"><span>Call depth: passing run above, failing run below</span><span class="keys"><kbd>←</kbd> <kbd>→</kbd> step <kbd>Shift</kbd> ×10 <kbd>Space</kbd> play{' <kbd>D</kbd> first difference' if jump is not None else ''}</span></p>
</div>
<div class="panes">{_pane("good", "Passing", report.good)}{_pane("bad", "Failing", report.bad)}</div>
<div class="state-grid">
<section aria-labelledby="locals-title"><h2 id="locals-title">Local variables</h2><p id="locals-note" class="muted" hidden></p>
<div class="scroll"><table id="locals"><thead><tr><th scope="col">Name</th><th scope="col">Passing</th><th scope="col">Failing</th></tr></thead><tbody></tbody></table></div></section>
<section aria-labelledby="stack-title"><h2 id="stack-title">Call stack</h2><div class="stacks"><div><h3>Passing</h3><ol id="good-stack"></ol></div><div><h3>Failing</h3><ol id="bad-stack"></ol></div></div></section>
<section id="others" hidden><h2>Later differences</h2><ol></ol></section>
</div></section>
<noscript><p class="lead">The step-by-step replay needs JavaScript. Everything else is on this page.</p></noscript>"""


def _digest(text: str) -> str:
    return "sha256-" + base64.b64encode(hashlib.sha256(text.encode("utf-8")).digest()).decode("ascii")


def render(report: Report) -> str:
    result = answer(report, HEADLINE_LIMIT)
    data = _data(report)
    explained = report.status == "found" and result.good is not None
    lead = f'<p class="lead">{_t(result.detail)}</p>' if result.detail else ""
    if result.next_steps:
        lead += f'<section class="todo"><h2>What to do next</h2>{_items(result.next_steps)}</section>'
    if data is None and report.status in ("found", "no_divergence"):
        lead += '<p class="lead">There is no recording to replay.</p>'
    caveat = ('<p class="muted caveat">This is where the two runs were first seen to differ. '
              "The mistake itself can be earlier or elsewhere.</p>" if explained else "")
    csp = (f"default-src 'none'; script-src '{_digest(JS)}'; style-src '{_digest(CSS)}'; "
           "base-uri 'none'; form-action 'none'")
    parts = [
        '<!DOCTYPE html>\n<html lang="en"><head><meta charset="utf-8">',
        f'<meta http-equiv="Content-Security-Policy" content="{csp}">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        '<meta name="referrer" content="no-referrer"><meta name="color-scheme" content="light dark">',
        f"<title>{_t(clip(report.nodeid, 120))} - whenbroke</title>",
        f"<style>{CSS}</style></head><body>",
        f'<header class="top"><span class="brand">whenbroke</span><code>{_t(report.nodeid)}</code>'
        '<button id="theme" type="button" hidden>Dark theme</button></header><main>',
        f'<div class="head-line"><h1>{_segments(result)}</h1>{_byline(report)}</div>', lead, _strip(result), caveat,
        _replay(report, data["jump"]) if data else "",
        _facts(report), _failure(report), _diff(report), _notes(report),
        "</main><footer>Made by whenbroke. This file works offline and sends nothing. "
        "It contains values from the test run; check them before you share it.</footer>",
        f'<script type="application/json" id="data">{embed(data)}</script>',
        f"<script>{JS}</script></body></html>\n",
    ]
    return "".join(parts).encode("utf-8", "backslashreplace").decode("utf-8")


# Page assets -------------------------------------------------------------

_DARK = """--bg:#101416;--panel:#161b1e;--ink:#e3e8ea;--muted:#9aa5ab;--line:#2c3438;--cur:#29323a;
--good:#5fcdb9;--good-bg:#12352f;--bad:#ff9170;--bad-bg:#45231a;--focus:#8ab8ff;--str:#a9c18a;--kw:#9db7e0;--com:#87939a;--bar:#56636a;color-scheme:dark"""

CSS = """
:root{--bg:#f4f6f6;--panel:#fff;--ink:#14191c;--muted:#58636a;--line:#d3dadd;--cur:#e2e9ee;
--good:#00695c;--good-bg:#d9f0ea;--bad:#b0330c;--bad-bg:#fde4da;--focus:#1a5fc4;--str:#4b6b1c;--kw:#2d4f8e;--com:#667278;--bar:#a5b1b7;color-scheme:light;
--mono:ui-monospace,"Cascadia Code","SF Mono",Menlo,Consolas,"DejaVu Sans Mono",monospace}
@media (prefers-color-scheme:dark){:root:not([data-theme=light]){%DARK%}}
:root[data-theme=dark]{%DARK%}
*{box-sizing:border-box}
[hidden]{display:none!important}
body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.5 system-ui,"Segoe UI",sans-serif;-webkit-text-size-adjust:100%}
code,pre,kbd,.code,table{font-family:var(--mono);font-size:13px;font-variant-ligatures:none}
h1,h2,h3,p,dl,dd,ol,ul{margin:0}
h2{font-size:15px;font-weight:650}
h3{font-size:13px;font-weight:600}
.muted{color:var(--muted)}
.top{display:flex;gap:16px;align-items:center;padding:10px 24px;border-bottom:1px solid var(--line)}
.top code{color:var(--muted);overflow-wrap:anywhere;flex:1;min-width:0}
.brand{font-weight:700;letter-spacing:-.01em}
main{max-width:1360px;margin:0 auto;padding:28px 24px 8px;display:grid;gap:24px}
main>*{min-width:0}
h1{font-size:clamp(21px,2.6vw,32px);line-height:1.35;font-weight:600;letter-spacing:-.015em;text-wrap:pretty;overflow-wrap:anywhere;max-width:44em}
h1 code{font-size:.88em;font-weight:600;letter-spacing:0}
code.good,code.bad{padding:.06em .3em;border-bottom:2px solid}
.good code.good,code.good{color:var(--good);background:var(--good-bg)}
code.bad{color:var(--bad);background:var(--bad-bg)}
.byline{margin-top:8px;display:flex;flex-wrap:wrap;gap:2px 12px;font-size:16px;overflow-wrap:anywhere}
.byline .sure{border-left:1px solid var(--line);padding-left:12px}
.lead{font-size:17px;max-width:44em}
.todo ul{margin-top:6px;padding-left:20px}
.first{display:grid;grid-template-columns:minmax(150px,auto) 1fr auto 1fr;border:1px solid var(--line);background:var(--panel);align-items:stretch}
.first>*{padding:14px 18px;min-width:0}
.first h2{font-size:13px;color:var(--muted);font-weight:500;border-right:1px solid var(--line)}
.first h2 code{display:block;color:var(--ink);font-size:17px;font-weight:600;overflow-wrap:anywhere}
.first p{display:grid;gap:4px;justify-items:start;align-content:start}
.first p>code,.first em{font-size:17px;overflow-wrap:anywhere}
.first .arrow{align-content:center;font-size:22px;color:var(--muted);padding:0}
.tag{font-size:13px;font-weight:600}
.tag.good{color:var(--good)}.tag.bad{color:var(--bad)}
.tag::before{display:inline-block;width:1.25em;font-weight:700}
.tag.good::before{content:"\\2713"}.tag.bad::before{content:"\\2717"}
.caveat{margin-top:-14px}
button,select{font:inherit;font-size:14px;color:var(--ink);background:var(--panel);border:1px solid var(--line);border-radius:3px;padding:5px 12px;min-height:34px;cursor:pointer}
button:hover,select:hover{border-color:var(--muted)}
button:disabled{color:var(--muted);cursor:default}
button.main{background:var(--ink);color:var(--bg);border-color:var(--ink)}
:focus-visible{outline:2px solid var(--focus);outline-offset:2px}
.replay{display:grid;gap:14px}
.replay>*{min-width:0}
.controls{display:flex;flex-wrap:wrap;gap:8px;align-items:center}
.controls label{color:var(--muted);font-size:14px}
#play{min-width:70px}
output{margin-left:auto;font-variant-numeric:tabular-nums}
.timeline{position:relative;padding-top:22px}
.track{position:relative;height:64px;border:1px solid var(--line);background:var(--panel)}
.track:focus-within{outline:2px solid var(--focus);outline-offset:2px}
.track canvas{position:absolute;inset:0;width:100%;height:100%}
.head{position:absolute;top:-4px;bottom:-4px;width:2px;margin-left:-1px;background:var(--ink);pointer-events:none}
.track input{position:absolute;inset:0;width:100%;height:100%;margin:0;opacity:0;cursor:ew-resize;-webkit-appearance:none;appearance:none}
.track input::-webkit-slider-thumb{-webkit-appearance:none;width:1px;height:64px}
.track input::-moz-range-thumb{width:1px;height:64px;border:0}
.flag{position:absolute;top:0;font-size:13px;line-height:18px;font-weight:600;color:var(--bad);white-space:nowrap;border-left:2px solid;padding-left:5px;height:22px}
.flag.left{border-left:0;border-right:2px solid;padding:0 5px 0 0;transform:translateX(-100%)}
.legend{display:flex;flex-wrap:wrap;justify-content:space-between;gap:4px 16px;font-size:13px;margin-top:8px}
kbd{border:1px solid var(--line);background:var(--panel);padding:0 5px;border-radius:3px;font-size:12px}
.panes{display:grid;grid-template-columns:1fr 1fr;gap:0;border:1px solid var(--line);background:var(--panel)}
.pane{min-width:0;display:flex;flex-direction:column}
.pane.bad{border-left:1px solid var(--line)}
.pane header{display:flex;flex-wrap:wrap;justify-content:space-between;gap:2px 12px;padding:8px 12px;border-bottom:1px solid var(--line)}
.pane.good header{box-shadow:inset 0 3px var(--good)}.pane.bad header{box-shadow:inset 0 3px var(--bad)}
.at{font:13px/1.6 var(--mono);color:var(--muted);overflow-wrap:anywhere}
.code{height:302px;overflow:auto;position:relative}
.code:focus-visible{outline-offset:-2px}
.rows{position:relative;min-width:100%;width:max-content}
.row{position:absolute;left:0;min-width:100%;height:20px;line-height:20px;white-space:pre;tab-size:4;padding-right:16px}
.row .n{display:inline-block;width:5.5ch;text-align:right;color:var(--muted);user-select:none}
.row .m{display:inline-block;width:3ch;text-align:center;font-weight:700;user-select:none}
.good .row.edit .m{color:var(--good)}.bad .row.edit .m{color:var(--bad)}
.row.cur{background:var(--cur)}
.row.cur .n{color:var(--ink);font-weight:700}
.good .row.cause{background:var(--good-bg)}.bad .row.cause{background:var(--bad-bg)}
.row .why{font:600 12px/20px system-ui,"Segoe UI",sans-serif;margin-left:2ch}
.good .why{color:var(--good)}.bad .why{color:var(--bad)}
.s{color:var(--str)}.k{color:var(--kw)}.c{color:var(--com);font-style:italic}
.pane.idle .code{opacity:.6}
.state{padding:7px 12px;border-top:1px solid var(--line);font-size:13px;color:var(--muted);min-height:34px;overflow-wrap:anywhere}
.state-grid{display:grid;grid-template-columns:minmax(0,1.9fr) minmax(0,1fr);gap:20px 28px;align-items:start}
.scroll{overflow:auto;max-height:440px;margin-top:8px;border:1px solid var(--line);background:var(--panel)}
table{width:100%;border-collapse:collapse;table-layout:fixed}
th,td{text-align:left;vertical-align:top;padding:6px 12px;border-bottom:1px solid var(--line);overflow-wrap:anywhere}
tbody tr:last-child>*{border-bottom:0}
thead th{font:600 13px/1.5 system-ui,"Segoe UI",sans-serif;color:var(--muted);position:sticky;top:0;background:var(--panel)}
th:first-child{width:27%}
tbody th{font-weight:600}
tbody th small{display:block;font:500 12px/1.5 system-ui,"Segoe UI",sans-serif;color:var(--muted)}
tr.differs th{box-shadow:inset 3px 0 var(--bad)}
tr.differs small.d{color:var(--bad);font-weight:600}
td{white-space:pre-wrap}
td mark{color:inherit;background:none}
.differs td mark{font-weight:700}
.differs td.good mark{background:var(--good-bg);color:var(--good)}
.differs td.bad mark{background:var(--bad-bg);color:var(--bad)}
td.none{color:var(--muted);font-family:system-ui,"Segoe UI",sans-serif}
.stacks{display:grid;grid-template-columns:1fr 1fr;gap:16px;margin-top:8px}
.stacks h3{color:var(--muted)}
.stacks ol,#others ol{list-style:none;padding:0}
.stacks>div{min-width:0}
.stacks button,#others button{display:block;width:100%;text-align:left;border:0;border-left:2px solid var(--line);border-radius:0;background:none;padding:5px 10px;font:13px/1.4 var(--mono);overflow-wrap:anywhere}
.stacks button:hover,#others button:hover{background:var(--cur)}
.stacks button[aria-current=true]{border-left-color:var(--ink);background:var(--cur)}
.stacks small,#others small{display:block;color:var(--muted);font-size:12px}
.stacks li.more{color:var(--muted);font-size:13px;padding:4px 10px}
#others{grid-column:1/-1}
#others ol{display:flex;flex-wrap:wrap;gap:8px;margin-top:8px}
#others li{max-width:100%}
.facts{display:grid;grid-template-columns:repeat(auto-fit,minmax(230px,1fr));gap:18px 28px;border-top:1px solid var(--line);padding-top:18px}
.facts dt{font-size:13px;color:var(--muted)}
.facts dd{overflow-wrap:anywhere}
.facts dd>strong{font-weight:600}
.facts .muted{display:block;font-size:14px}
.facts ul{padding-left:18px;font-size:14px;margin-top:2px}
.level{display:flex;align-items:center;gap:8px}
.meter{display:inline-flex;gap:2px}
.meter i{width:12px;height:6px;border:1px solid var(--ink)}
.meter i.on{background:var(--ink)}
pre{margin:8px 0 0;padding:12px 0;background:var(--panel);border:1px solid var(--line);overflow:auto;line-height:20px;tab-size:4}
.failure{padding:12px;white-space:pre-wrap;overflow-wrap:anywhere;max-height:300px}
.diff{max-height:560px}
.diff{display:grid;grid-template-columns:minmax(100%,max-content)}
.diff span{display:block;padding:0 12px}
.diff .del{background:var(--good-bg)}.diff .ins{background:var(--bad-bg)}
.diff-key{display:flex;flex-wrap:wrap;gap:0 16px;font-size:14px;color:var(--muted)}
.diff .hunk,.diff .meta{color:var(--muted)}
.diff .file{font-weight:700}
main>section>ul{margin-top:6px;padding-left:20px;overflow-wrap:anywhere}
footer{max-width:1360px;margin:0 auto;padding:20px 24px 32px;font-size:13px;color:var(--muted)}
@media (max-width:760px){
.top{padding:10px 16px;flex-wrap:wrap;gap:6px 12px}.top code{order:3;flex-basis:100%}#theme{margin-left:auto}
main{padding:18px 16px 8px;gap:20px}footer{padding:16px 16px 28px}
.byline .sure{border:0;padding:0;flex-basis:100%}
.first{grid-template-columns:1fr}.first>*{padding:10px 14px}.first h2{border-right:0;border-bottom:1px solid var(--line)}.first .arrow{display:none}
.caveat{margin-top:-10px}
.panes,.state-grid{grid-template-columns:minmax(0,1fr)}
.pane.bad{border-left:0;border-top:1px solid var(--line)}
.code{height:182px}
.row .n{width:4.5ch}.row .m{width:2ch}
.controls button,.controls select{min-height:44px;flex:1 1 auto}.controls label{display:none}
output{margin:0;flex-basis:100%}
.keys{display:none}
th,td{padding:6px 8px}
}
@media (prefers-reduced-motion:no-preference){.head{transition:left .08s linear}.playing .head{transition:none}}
@media (forced-colors:active){.row.cur,.head,tr.differs th{outline:1px solid}}
""".replace("%DARK%", _DARK)

JS = r"""
"use strict";
(function () {
  const $ = (id) => document.getElementById(id);
  const root = document.documentElement;
  const media = matchMedia("(prefers-color-scheme: dark)");
  const isDark = () => root.dataset.theme ? root.dataset.theme === "dark" : media.matches;
  let redraw = () => {};
  const themeButton = $("theme");
  const nameTheme = () => { themeButton.textContent = isDark() ? "Light theme" : "Dark theme"; redraw(); };
  themeButton.hidden = false;
  themeButton.addEventListener("click", () => { root.dataset.theme = isDark() ? "light" : "dark"; nameTheme(); });
  media.addEventListener("change", nameTheme);
  nameTheme();

  const data = JSON.parse($("data").textContent);
  if (!data) return;
  const S = data.strings, pairs = data.pairs, total = pairs.length / 2, jump = data.jump;
  const KIND = 0, FILE = 1, LINE = 2, FUNC = 3, FRAME = 4, DEPTH = 5, VARS = 6, GONE = 7;
  const RETURN = "<return>", RAISE = "<exception>";
  const ROW = 20, EVERY = 256, MAX_ROWS = 200, MAX_STACK = 40;
  const SIDES = ["good", "bad"];

  // Recorded text only ever reaches the page through textContent.
  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }
  // Spell out characters that could hide or reorder text.
  const visible = (text) => text.replace(/[^\P{C}\t\n]/gu, (c) => "\\u{" + c.codePointAt(0).toString(16) + "}");

  // One run. Nothing is rebuilt from the start: each frame keeps the list of
  // its events and a snapshot of its locals every EVERY events.
  function makeRun(raw) {
    const events = raw.events, n = events.length;
    const parent = new Int32Array(n), position = new Int32Array(n);
    const frames = [];
    const open = [];
    for (let i = 0; i < n; i++) {
      const e = events[i];
      while (open.length && events[open[open.length - 1]][DEPTH] >= e[DEPTH]) open.pop();
      parent[i] = open.length ? open[open.length - 1] : -1;
      open.push(i);
      const frame = frames[e[FRAME]] || (frames[e[FRAME]] = { events: [], snapshots: [], live: new Map() });
      position[i] = frame.events.length;
      frame.events.push(i);
      apply(frame.live, e);
      if (frame.events.length % EVERY === 0) frame.snapshots.push(new Map(frame.live));
    }
    for (const frame of frames) frame.live = null;
    function apply(map, e) {
      if (e[VARS]) for (let k = 0; k < e[VARS].length; k += 2) {
        const name = S[e[VARS][k]];
        if (name !== RETURN && name !== RAISE) map.set(name, e[VARS][k + 1]);
      }
      if (e[GONE]) for (const name of e[GONE]) map.delete(S[name]);
    }
    return {
      raw, events,
      locals(i) {
        const e = events[i], frame = frames[e[FRAME]], end = position[i] + 1;
        const at = Math.floor(end / EVERY);
        const map = at ? new Map(frame.snapshots[at - 1]) : new Map();
        for (let k = at * EVERY; k < end; k++) apply(map, events[frame.events[k]]);
        const changed = new Set();
        if (e[VARS]) for (let k = 0; k < e[VARS].length; k += 2) {
          const name = S[e[VARS][k]];
          changed.add(name);
          if (name === RETURN || name === RAISE) map.set(name, e[VARS][k + 1]);
        }
        return { map, changed };
      },
      stack(i) {
        const out = [];
        for (let k = i; k >= 0; k = parent[k]) out.push(k);
        return out; // innermost first
      }
    };
  }
  const runs = { good: makeRun(data.good), bad: makeRun(data.bad) };

  // The latest event of each run at or before every step.
  const last = { good: new Int32Array(total), bad: new Int32Array(total) };
  SIDES.forEach((side, s) => {
    let seen = -1;
    for (let i = 0; i < total; i++) {
      if (pairs[2 * i + s] >= 0) seen = pairs[2 * i + s];
      last[side][i] = seen;
    }
  });

  // Addresses differ between any two processes and mean nothing.
  const address = /\bat 0x[0-9a-fA-F]+/g;
  const same = (a, b) => a === b || S[a].replace(address, "") === S[b].replace(address, "");

  function stepDiffers(i) {
    const g = pairs[2 * i], b = pairs[2 * i + 1];
    if (g < 0 || b < 0) return true;
    const x = runs.good.events[g], y = runs.bad.events[b];
    if (x[KIND] !== y[KIND] || x[FUNC] !== y[FUNC]) return true;
    const p = x[VARS] || [], q = y[VARS] || [];
    if (p.length !== q.length) return true;
    for (let k = 0; k < p.length; k += 2) if (p[k] !== q[k] || !same(p[k + 1], q[k + 1])) return true;
    return false;
  }

  // Source panes: only the rows in view exist.
  const words = "False None True and as assert async await break class continue def del elif else except finally for from global if import in is lambda nonlocal not or pass raise return try while with yield match case".split(" ");
  const token = new RegExp("(#[^\\n]*)|([rRbBfFuU]{0,2}(?:\"\"\"[^]*?(?:\"\"\"|$)|'''[^]*?(?:'''|$)|\"(?:\\\\.|[^\"\\\\\\n])*\"?|'(?:\\\\.|[^'\\\\\\n])*'?))|\\b(" + words.join("|") + ")\\b|[A-Za-z_]\\w*", "g");
  const parsed = new Map();
  function linesOf(index) {
    if (parsed.has(index)) return parsed.get(index);
    const text = S[index].replace(/\r\n?/g, "\n");
    const lines = [[]];
    const add = (style, part) => part.split("\n").forEach((piece, k) => {
      if (k) lines.push([]);
      if (piece) lines[lines.length - 1].push([style, visible(piece)]);
    });
    let from = 0;
    for (const m of text.matchAll(token)) {
      const style = m[1] ? "c" : m[2] ? "s" : m[3] ? "k" : "";
      if (!style) continue;
      add("", text.slice(from, m.index));
      add(style, m[0]);
      from = m.index + m[0].length;
    }
    add("", text.slice(from));
    parsed.set(index, lines);
    return lines;
  }

  function makePane(side) {
    const box = $(side + "-code"), rows = box.firstElementChild;
    const sign = side === "good" ? "−" : "+";
    let file = -1, line = 0, atJump = false, lines = [], edits = new Set(), drawn = "";
    const changed = new Map();
    function paint(force) {
      const from = Math.max(0, Math.floor(box.scrollTop / ROW) - 4);
      const to = Math.min(lines.length, from + Math.ceil(box.clientHeight / ROW) + 9);
      const key = from + ":" + to;
      if (!force && key === drawn) return;
      drawn = key;
      const cause = runs[side].raw.cause;
      const list = document.createDocumentFragment();
      for (let k = from; k < to; k++) {
        const row = el("div", "row"), number = k + 1;
        row.style.top = k * ROW + "px";
        const current = number === line, causing = cause && atJump && cause[0] === file && cause[1] === number;
        const edited = edits.has(number);
        if (current) row.classList.add("cur");
        if (causing) row.classList.add("cause");
        if (edited) row.classList.add("edit");
        row.append(el("span", "n", String(number)), el("span", "m", current ? "▸" : edited ? sign : " "));
        for (const [style, text] of lines[k]) row.append(style ? el("span", style, text) : text);
        if (causing) row.append(el("span", "why", data.kind === "value" ? "◂ value comes from here" : "◂ runs part here"));
        list.append(row);
      }
      rows.replaceChildren(list);
    }
    box.addEventListener("scroll", () => paint(false), { passive: true });
    return {
      paint,
      show(newFile, newLine, jumping) {
        const entry = newFile < 0 ? null : data[side].files[newFile];
        if (newFile !== file) {
          file = newFile;
          lines = entry && entry[0] >= 0 ? linesOf(entry[0]) : [[["c", newFile < 0 ? "This run has not started yet." : "The source was not recorded."]]];
          if (!changed.has(file)) changed.set(file, new Set(entry ? entry[1] : []));
          edits = changed.get(file);
          rows.style.height = lines.length * ROW + "px";
          box.scrollLeft = 0;
        }
        line = entry && entry[0] >= 0 ? newLine : 0;
        atJump = jumping;
        const top = (line - 1) * ROW, height = box.clientHeight;
        if (line && (top < box.scrollTop + 2 * ROW || top > box.scrollTop + height - 4 * ROW)) {
          box.scrollTop = Math.max(0, top - height * 0.45);
        }
        paint(true);
      }
    };
  }
  $("replay").hidden = false; // measurements below need layout
  const panes = { good: makePane("good"), bad: makePane("bad") };

  // Mark the part of a value that is not shared with the other side.
  function valueCell(side, own, other, missing) {
    if (own === undefined) return el("td", side + " none", missing);
    const cell = el("td", side), text = S[own];
    if (other === undefined || other === own) { cell.textContent = visible(text); return cell; }
    const with_ = S[other], limit = Math.min(text.length, with_.length);
    let a = 0, z = 0;
    while (a < limit && text[a] === with_[a]) a++;
    while (z < limit - a && text[text.length - 1 - z] === with_[with_.length - 1 - z]) z++;
    // Never cut a surrogate pair in half.
    if (a && /[\uD800-\uDBFF]/.test(text[a - 1])) a--;
    if (z && /[\uDC00-\uDFFF]/.test(text[text.length - z])) z--;
    cell.append(visible(text.slice(0, a)), el("mark", "", visible(text.slice(a, text.length - z))), visible(text.slice(text.length - z)));
    return cell;
  }

  const LABEL = { [RETURN]: "return value", [RAISE]: "exception", "<yield>": "yielded value" };
  function showLocals(at, i) {
    const none = { map: new Map(), changed: new Set() };
    const good = at.good >= 0 ? runs.good.locals(at.good) : none;
    const bad = at.bad >= 0 ? runs.bad.locals(at.bad) : none;
    const both = at.good >= 0 && at.bad >= 0;
    const comparable = both && runs.good.events[at.good][FUNC] === runs.bad.events[at.bad][FUNC];
    const names = new Set([...good.map.keys(), ...bad.map.keys()]);
    const rows = [];
    for (const name of names) {
      const g = good.map.get(name), b = bad.map.get(name);
      const differs = comparable && (g === undefined || b === undefined || !same(g, b));
      rows.push({ name, g, b, differs, changed: good.changed.has(name) || bad.changed.has(name) });
    }
    rows.sort((x, y) => y.differs - x.differs);
    const body = document.createDocumentFragment();
    const early = jump === null || i < jump;
    const missing = comparable ? "not set" : "–";
    for (const r of rows.slice(0, MAX_ROWS)) {
      const row = el("tr", r.differs && !early ? "differs" : "");
      const head = el("th", "", visible(LABEL[r.name] || r.name));
      head.scope = "row";
      if (r.differs) head.append(el("small", "d", early ? "≠ varies, not counted" : "≠ differs"));
      if (r.changed) head.append(el("small", "", "● new or changed"));
      row.append(head, valueCell("good", r.g, r.differs ? r.b : undefined, missing), valueCell("bad", r.b, r.differs ? r.g : undefined, missing));
      body.append(row);
    }
    if (!rows.length) {
      const row = el("tr"), cell = el("td", "none", "No local variables at this step.");
      cell.colSpan = 3;
      row.append(cell);
      body.append(row);
    }
    $("locals").tBodies[0].replaceChildren(body);
    const note = $("locals-note");
    const text = both && !comparable ? "The runs are in different functions here, so the names are not compared."
      : rows.length > MAX_ROWS ? "Showing " + MAX_ROWS + " of " + rows.length + " variables." : "";
    note.textContent = text;
    note.hidden = !text;
  }

  // Which stack level is shown, counted from the innermost frame.
  const level = { good: 0, bad: 0 };
  function showStack(side, stack) {
    const list = document.createDocumentFragment(), run = runs[side];
    stack.slice(0, MAX_STACK).forEach((index, k) => {
      const e = run.events[index], item = el("li"), button = el("button", "", visible(S[e[FUNC]]));
      button.type = "button";
      button.append(el("small", "", visible(S[e[FILE]]) + ":" + e[LINE]));
      button.setAttribute("aria-current", String(k === level[side]));
      button.addEventListener("click", () => {
        stop();
        level[side] = k;
        const other = side === "good" ? "bad" : "good";
        const twin = stacks[other][k];
        level[other] = twin === undefined ? level[other] : k;
        update(true);
        $(side + "-stack").querySelectorAll("button")[k].focus();
      });
      item.append(button);
      list.append(item);
    });
    if (stack.length > MAX_STACK) list.append(el("li", "more", stack.length - MAX_STACK + " more"));
    if (!stack.length) list.append(el("li", "more", "not started"));
    $(side + "-stack").replaceChildren(list);
  }

  let step = 0, timer = 0;
  const stacks = { good: [], bad: [] };
  const scrub = $("scrub"), head = $("head"), where = $("where");
  scrub.max = String(Math.max(0, total - 1));
  const percent = (i) => total > 1 ? 100 * i / (total - 1) : 0;

  function describe(side, e, idle) {
    if (!e) return "No step recorded yet.";
    const text = ["Called.", "About to run this line.", "Returning.", "Raising an exception."][e[KIND]];
    return idle ? "No matching step in this run. It stays at its last one." : text;
  }

  function update(keepLevel) {
    if (!keepLevel) level.good = level.bad = 0;
    const at = {};
    SIDES.forEach((side, s) => {
      const run = runs[side], index = last[side][step], idle = pairs[2 * step + s] < 0;
      stacks[side] = index < 0 ? [] : run.stack(index);
      if (level[side] >= stacks[side].length) level[side] = 0;
      at[side] = index < 0 ? -1 : stacks[side][level[side]];
      const e = at[side] < 0 ? null : run.events[at[side]];
      panes[side].show(e ? e[FILE] : -1, e ? e[LINE] : 0, step === jump);
      $(side + "-at").textContent = e ? visible(S[e[FILE]]) + ":" + e[LINE] : "";
      const status = $(side + "-state");
      status.textContent = level[side] ? "Showing a caller of the current step." : describe(side, e, idle);
      status.closest(".pane").classList.toggle("idle", idle);
      showStack(side, stacks[side]);
    });
    showLocals(at, step);
    scrub.value = String(step);
    head.style.left = percent(step) + "%";
    let text = "Step " + (step + 1).toLocaleString("en") + " of " + total.toLocaleString("en");
    if (step === jump) text += ", first difference";
    else if (jump !== null) text += step < jump ? ", before the split" : ", after the split";
    scrub.setAttribute("aria-valuetext", text);
    where.setAttribute("aria-live", timer ? "off" : "polite");
    where.textContent = text;
    $("prev").disabled = step === 0;
    $("next").disabled = step === total - 1;
  }

  // Many input events can arrive per frame; draw once.
  let queued = false;
  function go(to) {
    to = Math.min(total - 1, Math.max(0, to));
    if (to === step) return;
    step = to;
    if (queued) return;
    queued = true;
    requestAnimationFrame(() => { queued = false; update(false); });
  }

  const play = $("play");
  function stop() {
    if (!timer) return;
    clearInterval(timer);
    timer = 0;
    play.textContent = "Play";
    play.setAttribute("aria-pressed", "false");
    $("timeline").classList.remove("playing");
  }
  function start() {
    if (step === total - 1) go(0);
    play.textContent = "Pause";
    play.setAttribute("aria-pressed", "true");
    $("timeline").classList.add("playing");
    timer = setInterval(() => {
      const speed = Number($("speed").value);
      let to = step + Math.max(1, speed / 10);
      if (jump !== null && step < jump && to >= jump) { to = jump; stop(); }
      if (to >= total - 1) stop();
      go(to);
    }, Number($("speed").value) === 1 ? 500 : 50);
  }
  const toggle = () => timer ? stop() : start();
  $("speed").addEventListener("change", () => { if (timer) { stop(); start(); } });
  const move = (by) => { stop(); go(step + by); };
  const toJump = () => { if (jump !== null) { stop(); go(jump); if (step === jump) update(false); } };
  $("prev").addEventListener("click", () => move(-1));
  $("next").addEventListener("click", () => move(1));
  play.addEventListener("click", toggle);
  if ($("jump")) $("jump").addEventListener("click", toJump);
  scrub.addEventListener("input", () => { stop(); go(Number(scrub.value)); });
  document.addEventListener("keydown", (event) => {
    if (event.ctrlKey || event.metaKey || event.altKey) return;
    const target = event.target;
    if (target.closest("select")) return;
    const far = event.shiftKey ? 10 : 1;
    let done = true;
    if (event.key === "ArrowRight") move(far);
    else if (event.key === "ArrowLeft") move(-far);
    else if (event.key === "d" || event.key === "D") toJump();
    else if (event.key === " " && !target.closest("button")) toggle();
    else if (event.key === "Home" && target === scrub) move(-total);
    else if (event.key === "End" && target === scrub) move(total);
    else done = false;
    if (done) event.preventDefault();
  });

  if (data.others.length) {
    const list = document.createDocumentFragment();
    for (const [to, text, place] of data.others) {
      const item = el("li"), button = el("button", "", visible(text));
      button.type = "button";
      button.append(el("small", "", visible(place)));
      button.addEventListener("click", () => {
        stop();
        go(to);
        $("replay").scrollIntoView({ block: "start" });
      });
      item.append(button);
      list.append(item);
    }
    $("others").lastElementChild.append(list);
    $("others").hidden = false;
  }

  // Timeline: call depth of the passing run above the axis and of the failing
  // run below it. The two halves mirror each other until the runs split.
  const canvas = $("lanes"), flag = $("flag");
  const depths = { good: new Int32Array(total), bad: new Int32Array(total) };
  const odd = new Uint8Array(total);
  let deepest = 1;
  for (let i = 0; i < total; i++) {
    odd[i] = jump !== null && i >= jump && (i === jump || stepDiffers(i)) ? 1 : 0;
    SIDES.forEach((side, s) => {
      const index = pairs[2 * i + s];
      const depth = index < 0 ? 0 : runs[side].events[index][DEPTH] + 1;
      depths[side][i] = depth;
      if (depth > deepest) deepest = depth;
    });
  }
  redraw = () => {
    const width = canvas.clientWidth, height = canvas.clientHeight, ratio = devicePixelRatio || 1;
    if (!width) return;
    canvas.width = Math.round(width * ratio);
    canvas.height = Math.round(height * ratio);
    const ctx = canvas.getContext("2d"), css = getComputedStyle(root);
    const color = (name) => css.getPropertyValue(name).trim();
    ctx.scale(ratio, ratio);
    const middle = height / 2, room = middle - 5, size = Math.min(width, total);
    const plain = color("--bar"), tint = { good: color("--good"), bad: color("--bad") };
    if (jump !== null) {
      ctx.fillStyle = color("--cur");
      ctx.fillRect(percent(jump) / 100 * width, 0, width, height);
    }
    for (let bucket = 0; bucket < size; bucket++) {
      const from = Math.floor(bucket * total / size), to = Math.floor((bucket + 1) * total / size);
      let good = 0, bad = 0, differs = 0;
      for (let i = from; i < to; i++) {
        good = Math.max(good, depths.good[i]);
        bad = Math.max(bad, depths.bad[i]);
        differs |= odd[i];
      }
      const unit = width / Math.max(1, total - 1);
      const x = total > size ? bucket : from * unit - unit / 2;
      const wide = total > size ? 1 : Math.max(1, unit - (unit > 4 ? 1 : 0));
      const up = room * good / deepest, down = room * bad / deepest;
      ctx.fillStyle = differs ? tint.good : plain;
      ctx.fillRect(x, middle - 1 - up, wide, up);
      ctx.fillStyle = differs ? tint.bad : plain;
      ctx.fillRect(x, middle + 1, wide, down);
    }
    if (jump !== null) {
      ctx.fillStyle = tint.bad;
      ctx.fillRect(percent(jump) / 100 * width - 1, 0, 2, height);
      flag.hidden = false;
      flag.style.left = percent(jump) + "%";
      flag.classList.toggle("left", percent(jump) / 100 * width > width - 90);
    }
  };
  new ResizeObserver(() => { redraw(); panes.good.paint(true); panes.bad.paint(true); }).observe(canvas);

  step = jump !== null ? jump : total - 1;
  update(false);
  redraw();
})();
"""
