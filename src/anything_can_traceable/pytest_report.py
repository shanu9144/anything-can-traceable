"""Parse real pytest artifacts (JUnit XML, --collect-only output) and judge baselines."""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path


class ReportError(ValueError):
    pass


@dataclass
class TestCaseResult:
    node_id: str
    outcome: str  # passed | failed | error | skipped | xfailed
    message: str | None = None


@dataclass
class PytestReport:
    tests: int = 0
    passed: int = 0
    failed: int = 0
    errors: int = 0
    skipped: int = 0
    xfailed: int = 0
    cases: list[TestCaseResult] = field(default_factory=list)
    suite_attributes: dict = field(default_factory=dict)

    def counts(self) -> dict:
        return {"tests": self.tests, "passed": self.passed, "failed": self.failed,
                "errors": self.errors, "skipped": self.skipped, "xfailed": self.xfailed}


def _node_id(case: ET.Element) -> str:
    classname = case.get("classname", "")
    name = case.get("name", "")
    if not classname:
        return name
    parts = classname.split(".")
    # pytest classname is the dotted module path, optionally followed by a TestClass.
    idx = next((i for i, p in enumerate(parts) if p[:1].isupper() and p.startswith("Test")), len(parts))
    module = "/".join(parts[:idx]) + ".py"
    return "::".join([module, *parts[idx:], name])


def parse_junit_xml(source: str | bytes | Path) -> PytestReport:
    try:
        if isinstance(source, Path):
            root = ET.parse(source).getroot()
        else:
            root = ET.fromstring(source)
    except (ET.ParseError, OSError) as exc:
        raise ReportError(f"unreadable JUnit XML: {exc}") from exc

    if root.tag == "testsuites":
        suites = root.findall("testsuite")
    elif root.tag == "testsuite":
        suites = [root]
    else:
        raise ReportError(f"unexpected JUnit root element <{root.tag}>")
    if not suites:
        raise ReportError("JUnit XML contains no <testsuite>")

    report = PytestReport()
    for suite in suites:
        for key in ("tests", "failures", "errors", "skipped"):
            report.suite_attributes[key] = report.suite_attributes.get(key, 0) + int(suite.get(key, "0"))
        for case in suite.iter("testcase"):
            outcome, message = "passed", None
            for tag, label in (("error", "error"), ("failure", "failed"), ("skipped", "skipped")):
                child = case.find(tag)
                if child is not None:
                    outcome, message = label, child.get("message")
                    # JUnit has no xfail element; pytest encodes it as <skipped type="pytest.xfail">.
                    if tag == "skipped" and child.get("type") == "pytest.xfail":
                        outcome = "xfailed"
                    break
            report.cases.append(TestCaseResult(_node_id(case), outcome, message))

    report.tests = len(report.cases)
    report.passed = sum(c.outcome == "passed" for c in report.cases)
    report.failed = sum(c.outcome == "failed" for c in report.cases)
    report.errors = sum(c.outcome == "error" for c in report.cases)
    report.skipped = sum(c.outcome == "skipped" for c in report.cases)
    report.xfailed = sum(c.outcome == "xfailed" for c in report.cases)
    return report


_COLLECTED_RE = re.compile(r"(\d+)(?:/\d+)? tests? collected|collected (\d+) items?")


def parse_collect_only(stdout: str) -> tuple[list[str], int | None]:
    """Return (node_ids, reported_count) from ``pytest --collect-only -q`` output."""
    ids = [line.strip() for line in stdout.splitlines()
           if "::" in line and not line.startswith((" ", "\t", "=")) and not line.startswith("ERROR")]
    reported = None
    for match in _COLLECTED_RE.finditer(stdout):
        reported = int(match.group(1) or match.group(2))
    if reported is None and re.search(r"no tests (ran|collected)", stdout):
        reported = 0
    return ids, reported


def evaluate_baseline(report: PytestReport | None, exit_code: int | None,
                      collected_ids: list[str] | None = None) -> tuple[bool, list[str]]:
    """A baseline is verified only with real tests, no failures/errors and exit code 0."""
    reasons: list[str] = []
    if report is None:
        reasons.append("no JUnit report was produced")
    else:
        if report.tests == 0:
            reasons.append("zero tests were executed")
        if report.failed:
            reasons.append(f"{report.failed} test(s) failed")
        if report.errors:
            reasons.append(f"{report.errors} test(s) errored")
        attrs = report.suite_attributes
        if attrs and (attrs.get("failures", 0) or attrs.get("errors", 0)):
            if not (report.failed or report.errors):
                reasons.append("suite attributes report failures/errors not present in test cases")
        if report.passed == 0 and report.tests:
            reasons.append("no test passed")
    if exit_code != 0:
        reasons.append(f"pytest exit code was {exit_code}, expected 0")
    if collected_ids is not None:
        if not collected_ids:
            reasons.append("pytest collected zero tests")
        elif report is not None and len(set(collected_ids)) != report.tests:
            reasons.append(f"collected {len(set(collected_ids))} tests but JUnit reports {report.tests}")
    return not reasons, reasons
