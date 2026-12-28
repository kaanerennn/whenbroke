"""Render a Report as a GitHub comment. Recorded text is untrusted."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from urllib.parse import quote

from .model import UNCOMMITTED, Commit, Report, Trace

MAX_LENGTH = 20_000  # GitHub rejects comments over 65,536 characters
VALUE_LIMIT = 160
LIST_LIMIT = 10


# Wording shared by the Markdown and the HTML report. ---------------------

@dataclass
class Answer:
    """The result in words. A segment is (style, text) and style is one of
    "text", "code", "good" or "bad"; every text still has to be escaped."""

    sentence: list[tuple[str, str]]
    detail: str = ""
    label: str = ""  # what differs, for example a variable name
    good: str | None = None
    bad: str | None = None
    good_words: bool = False  # the side is our own wording, not a recorded value
    bad_words: bool = False
    next_steps: list[str] = field(default_factory=list)


def clean(text: object) -> str:
    """One printable line: control, bidi and surrogate characters are spelled out."""
    return "".join(
        c if c.isprintable() else c.encode("unicode_escape", "surrogatepass").decode("ascii")
        for c in str(text)
    )


def clip(text: object, limit: int = VALUE_LIMIT) -> str:
    text = clean(text)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def clip_pair(good: str, bad: str, limit: int = VALUE_LIMIT) -> tuple[str, str]:
    """Shorten two values so that the place where they differ stays visible."""
    good, bad = clean(good), clean(bad)
    if max(len(good), len(bad)) <= limit:
        return good, bad
    same = 0
    for a, b in zip(good, bad):
        if a != b:
            break
        same += 1
    start = max(0, same - limit // 3)
    if start < 4:
        start = 0

    def cut(text: str) -> str:
        head = "…" if start else ""
        room = limit - len(head)
        part = text[start:]
        return head + (part if len(part) <= room else part[: room - 1] + "…")

    return cut(good), cut(bad)


def split_lines(source: str) -> list[str]:
    """Split like Python counts lines (str.splitlines also splits on \\f)."""
    return re.split(r"\r\n|\r|\n", source)


def source_line(trace: Trace | None, file: str | None, line: int | None) -> str | None:
    if trace is None or not file or not line or line < 1:
        return None
    lines = split_lines(trace.sources.get(file, ""))
    return (lines[line - 1].strip() or None) if line <= len(lines) else None


def place(file: str | None, line: int | None) -> str | None:
    if not file:
        return None
    return f"{file}:{line}" if line else file


def _event_place(trace: Trace | None, index: int | None) -> str | None:
    if trace is None or index is None or not 0 <= index < len(trace.events):
        return None
    return place(trace.events[index].file, trace.events[index].line)


def edited_lines(report: Report, limit: int = 3) -> tuple[str, list[tuple[str, str]]]:
    """A title and (place, source) for the edits that may explain a difference
    on an unchanged line. The list is empty if that is not the situation."""
    if report.status != "found" or not report.comparison:
        return "", []
    edits, rows = report.comparison.edited, []
    for good, bad in edits[:limit]:
        trace, (file, line) = (report.bad_trace, bad) if bad else (report.good_trace, good)
        rows.append((place(file, line) + ("" if bad else " (removed)"), source_line(trace, file, line) or ""))
    title = "That line did not change. " + (
        "This edited line ran or was used" if len(edits) == 1 else "These edited lines ran or were used")
    if len(edits) > limit:
        title += f" (first {limit} of {len(edits)})"
    return title, rows


def answer(report: Report, limit: int = VALUE_LIMIT) -> Answer:
    sha = report.bad.short if report.bad else None
    since = [("text", "Since "), ("code", sha), ("text", ", ")] if sha else []
    fails = [("text", "The test first fails at "), ("code", sha or "an unknown commit")]
    if sha == UNCOMMITTED:
        since = [("text", "With your uncommitted changes, ")]
        fails = [("text", "The test first fails with your uncommitted changes")]
    first = report.comparison.first if report.comparison else None

    if report.status == "found" and first is None:
        return Answer(
            fails + [("text", ".")],
            "No details about the first observed difference are available.",
        )
    if report.status == "found":
        where = place(first.bad_file, first.bad_line) or place(first.good_file, first.good_line)
        at = [("text", " at "), ("code", where)] if where else []
        func = clip(first.func or "the test", 80)
        end = [("text", ".")]
        good, bad = first.good_value, first.bad_value
        if good is not None and bad is not None:
            good, bad = clip_pair(good, bad, limit)
        else:
            good = None if good is None else clip(good, limit)
            bad = None if bad is None else clip(bad, limit)

        if first.kind == "exception":
            words = [("code", func)]
            if bad is not None and good is not None:
                words += [("text", " raises "), ("bad", bad), ("text", " instead of "), ("good", good)]
            elif good is not None:
                words += [("text", " no longer raises "), ("good", good)]
            else:
                words += [("text", " raises ")]
                words += [("bad", bad)] if bad is not None else [("text", "an exception")]
            both = good is None and bad is None
            return Answer(
                since + words + at + end, label=f"exception in {func}",
                good=good or "no exception",
                bad=bad or ("an exception" if both else "no exception"),
                good_words=good is None, bad_words=bad is None,
            )
        if first.kind == "path":
            good_to = good or _event_place(report.good_trace, first.good_index)
            bad_to = bad or _event_place(report.bad_trace, first.bad_index)
            words = [("text", "the test takes a different path in "), ("code", func)] + at
            if good_to and bad_to and good_to != bad_to:
                words += [("text", ": it goes to "), ("bad", bad_to),
                          ("text", " instead of "), ("good", good_to)]
            return Answer(
                since + words + end, label=f"next step in {func}",
                good=good_to or "no matching step", bad=bad_to or "no matching step",
                good_words=not good_to, bad_words=not bad_to,
            )
        name = first.name or "a value"
        if name == "<return>":
            subject = [("code", func), ("text", " returns ")]
            label = f"return value of {func}"
        elif name == "<yield>":
            subject = [("code", func), ("text", " yields ")]
            label = f"yielded value of {func}"
        else:
            subject = [("code", clip(name, 80)), ("text", " is ")]
            label = clip(name, 80)
        words = subject + ([("bad", bad)] if bad is not None else [("text", "not set")])
        words += [("text", " instead of ")]
        words += [("good", good)] if good is not None else [("text", "not being set")]
        return Answer(
            since + words + at + end, label=label, good=good or "not set", bad=bad or "not set",
            good_words=good is None, bad_words=bad is None,
        )
    if report.status == "no_divergence":
        return Answer(
            fails + [("text", ", but the recorded runs show no difference.")],
            "The cause may be outside the recorded project code: a dependency, a data file, "
            "the environment, or a value that was not recorded.",
            next_steps=["Read the diff of the commit, including files that are not Python."],
        )
    if report.status == "flaky":
        return Answer(
            [("text", "The test does not give the same result every time, so no commit is blamed.")],
            "Bisecting an inconsistent test would point at an arbitrary commit.",
            next_steps=["Look for time, randomness, ordering, network or shared state in the test.",
                        "Make the test consistent, then run whenbroke again."],
        )
    if report.status == "no_good_commit":
        return Answer(
            [("text", "No commit was found where this test passes.")],
            "The test may never have passed, or the passing commit is outside the searched range.",
            next_steps=["Pass a commit where it did pass with --good.",
                        "In CI, check out the full history (fetch-depth: 0)."],
        )
    if report.status == "not_failing":
        return Answer(
            [("text", "The test passes at the checked commit, so there is nothing to explain.")],
            "If it fails elsewhere, the difference is probably in the environment.",
            next_steps=["Run the test with pytest here and check that it still fails."],
        )
    return Answer(
        [("text", "No answer could be found.")],
        "The search stopped before it reached a result. The notes say what is known.",
    )


# Markdown ----------------------------------------------------------------

def marker(nodeid: str) -> str:
    """Hidden first line that identifies the comment for this test."""
    encoded = quote(nodeid, safe="/:.[]_", errors="backslashreplace").replace("-", "%2D")
    if len(encoded) > 300:
        digest = hashlib.sha256(encoded.encode()).hexdigest()[:16]
        encoded = f"{encoded[:200].rsplit('%', 1)[0]}~{digest}"
    return f"<!-- whenbroke:{encoded} -->"


def _entities(text: str) -> str:
    return "".join(f"&#{ord(c)};" if c.isascii() and not c.isalnum() and c != " " else c
                   for c in text)


def code(text: object, limit: int = VALUE_LIMIT) -> str:
    text = clip(text, limit)
    if not text.strip():
        return "<code>&nbsp;</code>"
    if text[0] == " " or text[-1] == " " or any(c in text for c in "`|\\"):
        # Backslashes and pipes are ambiguous in table cells, entities are not.
        return f"<code>{_entities(text)}</code>"
    return f"`{text}`"


def plain(text: object, limit: int = 300) -> str:
    """Untrusted prose: no markup, mentions, references or links survive."""
    text = clip(text, limit)
    text = re.sub(r"(?i)(@|#|\bgh-|://|\bwww\.|\bmailto:)", "\\1\u200b", text)
    text = re.sub(r"([0-9a-fA-F]{6})(?=[0-9a-fA-F])", "\\1\u200b", text)  # commit autolinks
    return re.sub(r"[^\w\s,.:;…\u200b]|_", lambda m: _entities(m[0]), text)


def _segments(parts: list[tuple[str, str]]) -> str:
    return "".join(text if style == "text" else code(text) for style, text in parts)


def _commit(commit: Commit | None) -> str:
    return f"{code(commit.short)} {plain(commit.subject, 100)}" if commit else "unknown"


def _bullets(items: list[str]) -> list[str]:
    lines = [f"- {plain(item)}" for item in items[:LIST_LIMIT]]
    if len(items) > LIST_LIMIT:
        lines.append(f"- and {len(items) - LIST_LIMIT} more")
    return lines


def render(report: Report) -> str:
    result = answer(report)
    comparison = report.comparison
    first = comparison.first if comparison and report.status == "found" else None
    out = [marker(report.nodeid), f"**{_segments(result.sentence)}**", "",
           f"Test: {code(report.nodeid, 300)}", ""]
    if result.detail:
        out += [result.detail, ""]

    if report.status in ("found", "no_divergence") and (report.good or report.bad):
        out += ["| | Last passing | First failing |", "|---|---|---|",
                f"| Commit | {_commit(report.good)} | {_commit(report.bad)} |"]
        if first:
            good_at = place(first.good_file, first.good_line)
            bad_at = place(first.bad_file, first.bad_line)
            if good_at or bad_at:
                cells = [code(p) if p else "not reached" for p in (good_at, bad_at)]
                out.append(f"| Where | {cells[0]} | {cells[1]} |")
            good_src = source_line(report.good_trace, first.good_file, first.good_line)
            bad_src = source_line(report.bad_trace, first.bad_file, first.bad_line)
            if good_src or bad_src:
                cells = [code(s, 120) if s else "not recorded" for s in (good_src, bad_src)]
                out.append(f"| Code | {cells[0]} | {cells[1]} |")
            good = result.good if result.good_words else code(result.good)
            bad = result.bad if result.bad_words else code(result.bad)
            out.append(f"| {code(result.label)} | {good} | {bad} |")
        out.append("")

    title, edits = edited_lines(report)
    if edits:
        out += [f"{title}:", ""] + [f"- {code(at)} {code(text, 120) if text else ''}".rstrip() for at, text in edits] + [""]
    if first:
        out += ["This is the first observed difference between the two runs. "
                "It shows where they part, which is not always where the mistake is.", ""]
    if result.next_steps:
        out += [f"- {step}" for step in result.next_steps] + [""]

    details: list[str] = []
    if first:
        details.append(f"Confidence: **{plain(comparison.confidence, 20)}**")
        details += [""] + _bullets(comparison.reasons) if comparison.reasons else []
        details.append("")
    failure = report.bad_trace.failure if report.bad_trace else None
    if failure:
        at = place(failure.file, failure.line)
        details += [f"Test failure: {code(f'{failure.type}: {failure.message}', 300)}"
                    + (f" at {code(at)}" if at else ""), ""]
    if report.tested:
        text = f"Commits tested: {report.tested}"
        if report.skipped:
            text += f", of which {report.skipped} could not be tested"
        details += [text + ".", ""]
    if any(t and t.truncated for t in (report.good_trace, report.bad_trace)):
        details += ["A recording reached its size limit, so later steps are missing.", ""]
    if report.notes:
        details += ["Notes:", ""] + _bullets(report.notes) + [""]
    if details:
        out += ["<details><summary>Details</summary>", "", *details, "</details>", ""]

    text = "\n".join(out).rstrip() + "\n"
    if len(text) > MAX_LENGTH:  # every part is bounded, so this is a safety net
        cut = out[: out.index("<details><summary>Details</summary>")] if details else out[:4]
        text = "\n".join(cut)[:MAX_LENGTH].rstrip() + "\n\nDetails were left out because of their length.\n"
    return text
