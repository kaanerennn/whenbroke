"""Command line entry point."""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from pathlib import Path

from . import __version__, report_md
from .gitops import GitError
from .model import Report
from .report_md import answer, clip, place, source_line
from .search import UsageError, investigate


def summary(report: Report) -> str:
    result = answer(report, 100)
    lines = ["", clip("".join(text for _, text in result.sentence), 500)]
    comparison = report.comparison
    first = comparison.first if comparison and report.status == "found" else None
    if report.good and report.bad:
        lines += [
            f"  first failing  {report.bad.sha[:8]}  {clip(report.bad.subject, 100)}",
            f"  last passing   {report.good.sha[:8]}  {clip(report.good.subject, 100)}",
        ]
    if first:
        lines += ["", f"First observed difference: {clip(result.label, 100)}"]
        for side, value, file, line, trace in (
            ("good", result.good, first.good_file, first.good_line, report.good_trace),
            ("bad", result.bad, first.bad_file, first.bad_line, report.bad_trace),
        ):
            lines.append(f"  {side:<4}  {clip(value or '', 100)}")
            if where := place(file, line):
                code = source_line(trace, file, line)
                lines.append(f"        {clip(where, 200)}" + (f"  {clip(code, 100)}" if code else ""))
        lines += ["  This is where the runs part, which is not always where the mistake is.",
                  f"  confidence: {comparison.confidence}"]
        lines += [f"    - {clip(reason, 300)}" for reason in comparison.reasons]
    elif result.detail:
        lines.append(f"  {result.detail}")
    failure = report.bad_trace.failure if report.bad_trace else None
    if failure:
        message = failure.message.strip().split("\n")[0]
        at = place(failure.file, failure.line)
        lines += ["", f"The test fails with {clip(f'{failure.type}: {message}', 200)}"
                  + (f"  ({clip(at, 200)})" if at else "")]
    lines += [f"  note: {clip(note, 300)}" for note in report.notes]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="whenbroke",
        description="Find the commit that broke a test and the first value that went wrong.",
        epilog="Extra pytest options go after --. Only run this on code you trust.",
    )
    parser.add_argument("nodeid", help="for example tests/test_cart.py::test_total")
    parser.add_argument("--good", metavar="REV", help="a commit where the test passed")
    parser.add_argument("--bad", metavar="REV", default="HEAD", help="default: HEAD")
    parser.add_argument("--html", metavar="FILE", help="write the interactive report")
    parser.add_argument("--md", metavar="FILE", help="write a pull request comment")
    parser.add_argument("--json", metavar="FILE", help="write all data")
    parser.add_argument("--timeout", type=float, default=300, help="seconds per test run")
    parser.add_argument("--max-events", type=int, help="recording limit")
    parser.add_argument("--version", action="version", version=f"whenbroke {__version__}")
    argv = list(sys.argv[1:] if argv is None else argv)
    extra: list[str] = []
    if "--" in argv:
        split = argv.index("--")
        argv, extra = argv[:split], argv[split + 1:]
    args = parser.parse_args(argv)

    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    try:
        for file in filter(None, (args.html, args.md, args.json)):
            Path(file).parent.mkdir(parents=True, exist_ok=True)
        report = investigate(
            args.nodeid, path=Path.cwd(), good=args.good, bad=args.bad,
            timeout=args.timeout, max_events=args.max_events, pytest_args=extra,
            say=lambda text: print(text, file=sys.stderr, flush=True),
        )
    except (UsageError, GitError, OSError) as error:
        print(f"whenbroke: {error}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130

    print(summary(report))
    try:
        if args.json:
            Path(args.json).write_text(json.dumps(asdict(report)), encoding="utf-8")
        if args.md:
            Path(args.md).write_text(report_md.render(report), encoding="utf-8")
        if args.html:
            from . import report_html

            Path(args.html).write_text(report_html.render(report), encoding="utf-8")
            print(f"\nReport: {args.html}")
    except OSError as error:
        print(f"whenbroke: cannot write the report: {error}", file=sys.stderr)
        return 2
    return 0 if report.status in ("found", "no_divergence") else 1


if __name__ == "__main__":
    sys.exit(main())
