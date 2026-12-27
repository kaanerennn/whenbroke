"""pytest plugin that records one test and writes a Trace.

    python -m pytest -p whenbroke.plugin --whenbroke-record NODEID \\
        --whenbroke-out FILE [--whenbroke-root DIR] [--whenbroke-max-events N] NODEID

With --whenbroke-max-events 0 only the outcome and failure are written, and
sys.monitoring is never touched.
"""

from __future__ import annotations

import functools
import os
import platform
from pathlib import Path

import pytest

from .model import Failure, Trace

_KEY = "whenbroke-session"
# Taken out of the environment before any project code runs. See Renderer.hide.
_MASK_KEY = os.environ.pop("WHENBROKE_MASK_KEY", "")
_MESSAGE_LIMIT = 2000


def pytest_addoption(parser):
    group = parser.getgroup("whenbroke")
    group.addoption("--whenbroke-record", metavar="NODEID", help="record this test")
    group.addoption("--whenbroke-out", metavar="FILE", help="where to write the trace")
    group.addoption("--whenbroke-root", metavar="DIR",
                    help="project root; only code below it is recorded (default: rootdir)")
    group.addoption("--whenbroke-max-events", metavar="N", type=int,
                    help="stop recording after N events; 0 records the outcome only")


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_load_initial_conftests(early_config):
    """A conftest.py that fails to import ends pytest before it is configured."""
    try:
        return (yield)
    except Exception as error:
        options = early_config.known_args_namespace
        if getattr(options, "whenbroke_record", None) and getattr(options, "whenbroke_out", None):
            session = _Session(options, early_config.rootpath, Path.cwd())
            session.fail("error", getattr(error, "cause", None) or error)
            session.save()
        raise


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_cmdline_main(config):
    # pytest-xdist would run the test in another process, out of reach.
    options = config.option
    if getattr(options, "whenbroke_record", None) and hasattr(options, "numprocesses"):
        options.numprocesses = None
        options.dist = "no"
        options.tx = []
    return (yield)


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config):
    options = config.option
    if not options.whenbroke_record:
        return
    if not options.whenbroke_out:
        raise pytest.UsageError("--whenbroke-record needs --whenbroke-out")
    if (options.whenbroke_max_events or 0) < 0:
        raise pytest.UsageError("--whenbroke-max-events must be 0 or more")
    if hasattr(config, "workerinput"):  # an xdist worker
        return
    session = _Session(options, config.rootpath, config.invocation_params.dir)
    # Written now so that a hard crash still leaves a trace behind.
    session.save("The pytest process ended before the test finished.")
    config.pluginmanager.register(session, _KEY)


@pytest.hookimpl(trylast=True)
def pytest_unconfigure(config):
    session = config.pluginmanager.get_plugin(_KEY)
    if session is not None:
        config.pluginmanager.unregister(session)
        session.finish()


class _Session:
    def __init__(self, options, rootpath, cwd):
        self.nodeid = options.whenbroke_record
        self.out = Path(cwd, options.whenbroke_out).absolute()
        self.root = Path(cwd, options.whenbroke_root or rootpath).absolute()
        # The test may change directory, so resolve everything up front.
        self.bases = [self.root, Path(rootpath), Path(cwd)]
        tmp = [Path(cwd, options.basetemp)] if getattr(options, "basetemp", None) else []
        self.tmp_dirs = tmp
        self.max_events = options.whenbroke_max_events
        self.enabled = self.max_events != 0
        if self.enabled:
            self.recorder  # load it before the test can interfere
        self.trace = Trace(self.nodeid, "missing", python=platform.python_version())
        self.decided = False
        self.item = None
        self.deselected = []
        self.setups = 0

    @functools.cached_property
    def recorder(self):
        # Imported late: a bisect step whose test passes never needs it.
        from .recorder import DEFAULT_MAX_EVENTS, Recorder

        limit = DEFAULT_MAX_EVENTS if self.max_events is None else self.max_events
        return Recorder(self.root, limit, self.tmp_dirs, _MASK_KEY)

    # -- finding the test

    def _same_file(self, path) -> bool:
        wanted = self.nodeid.partition("::")[0].replace("\\", "/")
        actual = os.path.normcase(os.path.realpath(path))
        return any(os.path.normcase(os.path.realpath(base / wanted)) == actual
                   for base in self.bases)

    def _choose(self, items):
        wanted = self.nodeid.partition("::")[2]
        near = []
        for item in items:
            name = item.nodeid.partition("::")[2]
            if name != wanted and not name.startswith((wanted + "[", wanted + "::")):
                continue
            if self._same_file(item.path):
                if name == wanted:
                    return item, []
                near.append(item)
        return None, near

    @pytest.hookimpl
    def pytest_deselected(self, items):
        self.deselected.extend(items)

    @pytest.hookimpl(trylast=True)
    def pytest_collection_finish(self, session):
        self.item, near = self._choose(session.items)
        if self.item is None and len(near) == 1:
            self.item = near[0]
            self._warn(f"Recorded {self.item.nodeid}, the only test matching the given id.")
        elif self.item is None and near:
            names = ", ".join(item.nodeid for item in near[:10])
            self._warn(f"The given id matches {len(near)} tests. Name one of: {names}")
        elif self.item is None and any(self._choose(self.deselected)):
            self._warn("The test exists but was deselected by pytest options.")

    # -- things that go wrong before the test runs

    @pytest.hookimpl
    def pytest_collectreport(self, report):
        if self.decided or not report.skipped:
            return
        if self._same_file(self.bases[1] / report.nodeid.partition("::")[0]):
            self.trace.outcome = "skipped"
            self._warn(_skip_reason(report))

    @pytest.hookimpl
    def pytest_exception_interact(self, node, call):
        if isinstance(node, pytest.Collector) and not self.decided:
            error = call.excinfo.value
            # pytest wraps import errors; the original is the cause.
            self.fail("error", error.__cause__ or error)

    @pytest.hookimpl
    def pytest_keyboard_interrupt(self, excinfo):
        if not self.decided:
            self.fail("error", excinfo.value)

    # -- the test itself

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_runtest_setup(self, item):
        if item is self.item:
            self.setups += 1
            if self.setups == 2:
                self._warn("The test was run again by another plugin; "
                           "only the first run was recorded.")
        return (yield from self._record(item))

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_runtest_call(self, item):
        return (yield from self._record(item))

    def _record(self, item):
        if not self.enabled or item is not self.item or self.setups > 1:
            return (yield)
        try:
            self.recorder.start()
        except Exception as error:
            self._warn(f"Recording could not start ({type(error).__name__}).")
        try:
            return (yield)
        finally:
            self.recorder.stop()

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_runtest_makereport(self, item, call):
        report = yield
        if item is self.item and self.setups <= 1:
            self._judge(report, call)
        return report

    def _judge(self, report, call) -> None:
        trace = self.trace
        if report.when != "teardown":
            trace.duration += call.duration
        error = call.excinfo.value if call.excinfo else None
        if trace.outcome == "failed" and report.when == "call":
            return  # a failed subtest decides, whatever the other parts report
        if report.failed:
            if report.when == "call":
                self.fail("failed", error)
                if error is None:  # strict xfail that passed
                    trace.failure = Failure("XPASS(strict)", self._clean(str(report.longrepr)))
            elif trace.outcome == "passed" or report.when == "setup":
                self.fail("error", error)
                if report.when == "teardown":
                    self._warn("The test passed but its teardown failed. "
                               "Teardown is not recorded.")
        elif report.skipped:
            self.decided = True
            trace.outcome = "skipped"
            if hasattr(report, "wasxfail"):
                self.fail("skipped", error)
                self._warn("The test failed as expected (xfail).")
            else:
                self._warn(_skip_reason(report))
        elif report.when == "call":
            self.decided = True
            trace.outcome = "passed"
            if hasattr(report, "wasxfail"):
                self._warn("The test is marked xfail but passed.")

    # -- writing the trace

    def _warn(self, text: str) -> None:
        text = self._clean(text)
        if text not in self.trace.warnings:
            self.trace.warnings.append(text)

    def _clean(self, text: str) -> str:
        return self.recorder.plain_renderer.clean(text)

    def fail(self, outcome: str, error: BaseException | None) -> None:
        self.decided = True
        self.trace.outcome = outcome
        if error is None:
            return
        renderer = self.recorder.plain_renderer
        renderer.read_environment()
        try:
            message = renderer.message(error, _MESSAGE_LIMIT)
        except Exception:
            message = "<unreadable message>"
        failure = self.trace.failure = Failure(type(error).__name__, message)
        step = error.__traceback__
        while step is not None:
            rel = self.recorder.relative(step.tb_frame.f_code.co_filename)
            if rel is not None:
                failure.file, failure.line = rel, step.tb_lineno
            step = step.tb_next
        if isinstance(error, SyntaxError) and error.filename:
            rel = self.recorder.relative(error.filename)
            if rel is not None:
                failure.file, failure.line = rel, error.lineno

    def finish(self) -> None:
        if not self.decided and self.item is not None:
            self.trace.outcome = "error"
            self._warn("The test was collected but did not run to completion.")
        self.save()

    def save(self, unfinished: str | None = None) -> None:
        trace = self.trace
        if unfinished:
            trace = Trace(self.nodeid, "error", python=trace.python, warnings=[unfinished])
        elif self.enabled:
            recorder = self.recorder
            seen = {event.file for event in recorder.events}
            trace.events = recorder.events
            trace.sources = {f: text for f, text in recorder.sources.items() if f in seen}
            trace.truncated = recorder.truncated
            for warning in recorder.warnings:
                self._warn(warning)
            if trace.truncated and not recorder.timed_out:
                self._warn(f"Recording stopped after {recorder.max_events} events.")
        # More secrets may be known now than when these were written.
        if not unfinished:
            trace.warnings = [self._clean(text) for text in trace.warnings]
        if trace.failure is not None:
            trace.failure.message = self._clean(trace.failure.message)
        self.out.parent.mkdir(parents=True, exist_ok=True)
        partial = self.out.with_name(self.out.name + ".partial")
        trace.save(partial)
        os.replace(partial, self.out)


def _skip_reason(report) -> str:
    detail = report.longrepr
    reason = detail[2] if isinstance(detail, tuple) else detail
    return f"Skipped: {str(reason or '').removeprefix('Skipped: ')}"
