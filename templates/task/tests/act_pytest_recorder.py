"""pytest plugin recording exact per-test outcomes for the anything-can-traceable verifier."""

import json
import os

_state = {"collected": [], "collection_errors": [], "results": {}}


def _message(report):
    longrepr = report.longrepr
    if longrepr is None:
        return None
    crash = getattr(longrepr, "reprcrash", None)
    if crash is not None:
        return crash.message
    if isinstance(longrepr, tuple):
        return str(longrepr[2])
    return str(longrepr)[-2000:]


def pytest_collectreport(report):
    if report.failed:
        _state["collection_errors"].append({"nodeid": report.nodeid, "message": str(report.longrepr)[-4000:]})


def pytest_collection_finish(session):
    # session.items is final here, after -m/-k deselection.
    _state["collected"] = [item.nodeid for item in session.items]


def pytest_runtest_logreport(report):
    entry = _state["results"].setdefault(report.nodeid, {"outcome": None, "phase": None, "message": None})
    xfail = hasattr(report, "wasxfail")
    if report.when == "setup":
        if report.failed:
            entry.update(outcome="error", phase="setup", message=_message(report))
        elif report.skipped:
            entry.update(outcome="xfailed" if xfail else "skipped", phase="setup",
                         message=report.wasxfail if xfail else _message(report))
    elif report.when == "call":
        if report.passed:
            entry.update(outcome="xpassed" if xfail else "passed", phase="call")
        elif report.failed:
            entry.update(outcome="failed", phase="call", message=_message(report))
        elif report.skipped:
            entry.update(outcome="xfailed" if xfail else "skipped", phase="call",
                         message=report.wasxfail if xfail else _message(report))
    elif report.when == "teardown" and report.failed:
        entry.update(outcome="error", phase="teardown", message=_message(report))


def pytest_sessionfinish(session, exitstatus):
    path = os.environ.get("ACT_RECORD")
    if path:
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"exitstatus": int(exitstatus), **_state}, fh, indent=2)
