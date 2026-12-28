"""Shared data model. Every other module talks through these types."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path

SCHEMA = 1
UNCOMMITTED = "uncommitted"  # the sha of the user's working copy in a report


@dataclass
class Event:
    """One observed step.

    kind: "call" | "line" | "return" | "raise"
    A "line" event is observed BEFORE the line executes. `vars` holds only the
    locals that are new or changed since the previous event of the same frame,
    so a change seen at event N was caused by that frame's previous line.
    A "call" event carries the arguments. "return" stores the value under
    "<return>"; "raise" stores "Type: message" under "<exception>".
    A generator or coroutine that yields is a "line" event with the value under
    "<yield>"; resuming keeps the frame id and has no "call" event.
    `gone` lists locals deleted since the frame's previous event.
    """

    kind: str
    file: str  # posix path relative to the project root
    line: int
    func: str  # code.co_qualname
    frame: int  # unique id of the frame activation within the trace
    depth: int
    vars: dict[str, str] = field(default_factory=dict)
    gone: list[str] = field(default_factory=list)


@dataclass
class Failure:
    type: str
    message: str
    file: str | None = None
    line: int | None = None


@dataclass
class Trace:
    nodeid: str
    outcome: str  # "passed" | "failed" | "error" | "skipped" | "missing"
    events: list[Event] = field(default_factory=list)
    sources: dict[str, str] = field(default_factory=dict)  # file -> text
    failure: Failure | None = None
    truncated: bool = False
    python: str = ""
    duration: float = 0.0
    warnings: list[str] = field(default_factory=list)
    schema: int = SCHEMA

    def save(self, path: str | Path) -> None:
        Path(path).write_text(json.dumps(asdict(self)), encoding="utf-8")

    @classmethod
    def load(cls, path: str | Path) -> "Trace":
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        if data.get("schema") != SCHEMA:
            raise ValueError(f"unsupported trace schema: {data.get('schema')!r}")
        data["events"] = [Event(**e) for e in data["events"]]
        if data["failure"] is not None:
            data["failure"] = Failure(**data["failure"])
        return cls(**data)


@dataclass
class Divergence:
    """The first meaningful difference between the good and the bad run.

    kind: "value" (same step, different value), "path" (different next step)
    or "exception" (only one side raised, or a different exception).
    good_index/bad_index point into Trace.events (where it was observed).
    *_file/*_line name the line that CAUSED it where known (for a value: the
    frame's previous line, or the caller's line for an argument). They are None
    when no recorded line caused it, such as a fixture value passed to the test.
    `func` contains the bad causing line; for an argument that is the caller,
    while `name` is the parameter. `name` can also be "<return>", "<yield>" or
    "<exception>".
    """

    kind: str
    good_index: int | None
    bad_index: int | None
    good_file: str | None
    good_line: int | None
    bad_file: str | None
    bad_line: int | None
    func: str
    name: str | None = None  # variable name for "value"
    good_value: str | None = None
    bad_value: str | None = None


@dataclass
class Comparison:
    """aligned: (good_index, bad_index) pairs; either side None when unmatched.

    edited: when the line of `first` is itself unchanged, the edited statements
    that ran or were used, as [good place, bad place]. A place is [file, line]
    or None if the statement does not exist on that side.
    """

    first: Divergence | None
    others: list[Divergence] = field(default_factory=list)  # later ones, capped
    aligned: list[tuple[int | None, int | None]] = field(default_factory=list)
    confidence: str = "low"  # "high" | "medium" | "low"
    reasons: list[str] = field(default_factory=list)  # caveats: doubts and what was ignored
    edited: list[list[list | None]] = field(default_factory=list)


@dataclass
class Commit:
    sha: str
    subject: str
    author: str  # name only, never an email
    date: str  # ISO 8601

    @property
    def short(self) -> str:
        return self.sha if self.sha == UNCOMMITTED else self.sha[:8]


@dataclass
class Report:
    """status:
    "found"          culprit and first divergence known
    "no_divergence"  culprit known, traces show no observable difference
    "flaky"          the test does not behave consistently; no culprit claimed
    "no_good_commit" no passing commit in the searched range
    "not_failing"    the test passes at the bad revision
    "incomplete"     something prevented an answer; see notes
    """

    status: str
    nodeid: str
    good: Commit | None = None  # last passing commit
    bad: Commit | None = None  # first failing commit (the culprit)
    comparison: Comparison | None = None
    good_trace: Trace | None = None
    bad_trace: Trace | None = None
    diff: str = ""  # unified git diff good..bad
    tested: int = 0  # number of commits tested
    skipped: int = 0  # commits that could not be tested
    notes: list[str] = field(default_factory=list)
