import pytest

from anything_can_traceable.pytest_report import (
    ReportError,
    evaluate_baseline,
    parse_collect_only,
    parse_junit_xml,
)

# Synthetic fixtures for parser unit tests only; they are not execution evidence.
JUNIT_OK = b"""<?xml version="1.0" encoding="utf-8"?>
<testsuites><testsuite name="pytest" errors="0" failures="0" skipped="1" tests="3">
<testcase classname="tests.test_basic" name="test_a" time="0.01"/>
<testcase classname="tests.test_options.TestThing" name="test_b[x-1]" time="0.01"/>
<testcase classname="tests.test_basic" name="test_c" time="0.0"><skipped type="pytest.skip" message="win only"/></testcase>
</testsuite></testsuites>"""

JUNIT_FAIL = b"""<testsuite errors="1" failures="1" skipped="0" tests="3">
<testcase classname="tests.test_a" name="t1"/>
<testcase classname="tests.test_a" name="t2"><failure message="assert 1 == 2"/></testcase>
<testcase classname="tests.test_a" name="t3"><error message="fixture boom"/></testcase>
</testsuite>"""

JUNIT_EMPTY = b'<testsuites><testsuite errors="0" failures="0" skipped="0" tests="0"/></testsuites>'

COLLECT = """tests/test_basic.py::test_a
tests/test_options.py::TestThing::test_b[x-1]
tests/test_basic.py::test_c

3/5 tests collected (2 deselected) in 0.12s
"""


def test_parse_ok():
    r = parse_junit_xml(JUNIT_OK)
    assert r.counts() == {"tests": 3, "passed": 2, "failed": 0, "errors": 0, "skipped": 1, "xfailed": 0}
    assert r.cases[1].node_id == "tests/test_options.py::TestThing::test_b[x-1]"
    assert r.cases[2].message == "win only"


def test_parse_xfail_distinct_from_skip():
    xml = JUNIT_OK.replace(b'type="pytest.skip" message="win only"', b'type="pytest.xfail" message=""')
    r = parse_junit_xml(xml)
    assert (r.skipped, r.xfailed, r.passed) == (0, 1, 2)


def test_parse_failures():
    r = parse_junit_xml(JUNIT_FAIL)
    assert (r.passed, r.failed, r.errors) == (1, 1, 1)


@pytest.mark.parametrize("bad", [b"", b"<nope/>", b"<testsuites/>", b"<testsuite"])
def test_invalid_reports_rejected(bad):
    with pytest.raises(ReportError):
        parse_junit_xml(bad)


def test_parse_collect_only():
    ids, count = parse_collect_only(COLLECT)
    assert count == 3 and len(ids) == 3
    assert parse_collect_only("no tests collected in 0.01s\n") == ([], 0)


def test_baseline_accepts_clean_run():
    ids, _ = parse_collect_only(COLLECT)
    ok, reasons = evaluate_baseline(parse_junit_xml(JUNIT_OK), 0, ids)
    assert ok, reasons


def test_baseline_rejects_zero_tests():
    ok, reasons = evaluate_baseline(parse_junit_xml(JUNIT_EMPTY), 0, [])
    assert not ok
    assert any("zero" in r for r in reasons)


def test_baseline_rejects_failures_and_errors():
    ok, reasons = evaluate_baseline(parse_junit_xml(JUNIT_FAIL), 1)
    assert not ok
    assert any("failed" in r for r in reasons) and any("errored" in r for r in reasons)


def test_baseline_rejects_nonzero_exit_even_if_report_clean():
    ok, reasons = evaluate_baseline(parse_junit_xml(JUNIT_OK), 2)
    assert not ok and any("exit code" in r for r in reasons)


def test_baseline_rejects_missing_report():
    ok, _ = evaluate_baseline(None, 0)
    assert not ok


def test_baseline_rejects_collection_mismatch():
    ok, reasons = evaluate_baseline(parse_junit_xml(JUNIT_OK), 0, ["a::b"])
    assert not ok and any("collected" in r for r in reasons)


def test_baseline_rejects_tampered_suite_attributes():
    xml = JUNIT_OK.replace(b'failures="0"', b'failures="2"')
    ok, reasons = evaluate_baseline(parse_junit_xml(xml), 0)
    assert not ok
