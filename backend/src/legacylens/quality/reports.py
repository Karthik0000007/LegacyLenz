"""Read the reports of other scanners: SonarQube issues and SARIF 2.1.0.

A report is one signal for the quality gate. It is untrusted input: only known fields are read,
everything has a limit, and texts are shortened by the caller.
"""

from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import unquote, urlsplit

Severity = Literal["blocker", "warning", "info"]
MAX_FINDINGS = 10_000

_SONAR_SEVERITY: dict[str, Severity] = {
    "BLOCKER": "blocker",
    "CRITICAL": "blocker",
    "MAJOR": "warning",
    "MINOR": "info",
    "INFO": "info",
    # Newer servers rate the impact on software quality instead.
    "HIGH": "blocker",
    "MEDIUM": "warning",
    "LOW": "info",
}
_RANK: dict[Severity, int] = {"info": 0, "warning": 1, "blocker": 2}
_SARIF_LEVEL: dict[str, Severity] = {
    "error": "blocker",
    "warning": "warning",
    "note": "info",
    "none": "info",
}
# Scanners put a CVSS score here. 7.0 and above means high or critical.
_HIGH_SECURITY_SEVERITY = 7.0


class ReportError(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class ReportFinding:
    tool: str
    rule: str
    severity: Severity
    path: str
    line: int | None
    message: str


def parse_report(data: object) -> list[ReportFinding]:
    """Findings that are still open. Raises ReportError when the format is not supported."""
    if not isinstance(data, dict):
        raise ReportError("REPORT_UNSUPPORTED")
    try:
        if isinstance(data.get("issues"), list):
            findings = list(_limited(_sonar(data)))
        elif isinstance(data.get("runs"), list) and data.get("version") == "2.1.0":
            findings = list(_limited(_sarif(data)))
        else:
            raise ReportError("REPORT_UNSUPPORTED")
    except (AttributeError, KeyError, TypeError, ValueError) as error:
        raise ReportError("REPORT_INVALID") from error
    return findings


def match_path(path: str, known: set[str]) -> str | None:
    """The snapshot file that a scanner means. Scanners often report from another folder."""
    path = path.replace("\\", "/").removeprefix("./").lstrip("/")
    if path in known:
        return path
    matches = {item for item in known if path.endswith(f"/{item}") or item.endswith(f"/{path}")}
    # Without a single answer, a finding would point at the wrong file.
    return matches.pop() if len(matches) == 1 else None


def _limited(findings: Iterable[ReportFinding]) -> Iterator[ReportFinding]:
    for number, finding in enumerate(findings):
        if number >= MAX_FINDINGS:
            raise ReportError("REPORT_TOO_LARGE")
        yield finding


def _sonar(data: dict[str, Any]) -> Iterator[ReportFinding]:
    total = data.get("total", data.get("paging", {}).get("total", 0))
    if total > len(data["issues"]):
        # One page of several would look better than the project is.
        raise ReportError("REPORT_INCOMPLETE")
    for issue in data["issues"]:
        if issue.get("resolution") or issue.get("status") in {"RESOLVED", "CLOSED"}:
            continue
        ratings = [_SONAR_SEVERITY[item["severity"]] for item in issue.get("impacts") or []]
        if issue.get("severity") in _SONAR_SEVERITY:
            ratings.append(_SONAR_SEVERITY[issue["severity"]])
        yield ReportFinding(
            tool="sonarqube",
            rule=str(issue["rule"])[:128],
            severity=max(ratings, key=_RANK.__getitem__, default="warning"),
            path=str(issue["component"]).rpartition(":")[2],
            line=_line(issue.get("line") or issue.get("textRange", {}).get("startLine")),
            message=str(issue.get("message", "")),
        )


def _sarif(data: dict[str, Any]) -> Iterator[ReportFinding]:
    for run in data["runs"]:
        driver = run["tool"]["driver"]
        tool = str(driver["name"]).lower()[:32]
        rules = driver.get("rules") or []
        by_id = {rule["id"]: rule for rule in rules}
        for result in run.get("results") or []:
            if result.get("suppressions") or result.get("kind", "fail") != "fail":
                continue
            rule = by_id.get(result.get("ruleId"), {})
            if not rule and isinstance(result.get("ruleIndex"), int) and result["ruleIndex"] >= 0:
                rule = rules[result["ruleIndex"]] if result["ruleIndex"] < len(rules) else {}
            location = ((result.get("locations") or [{}])[0]).get("physicalLocation", {})
            uri = str(location.get("artifactLocation", {}).get("uri", ""))
            yield ReportFinding(
                tool=tool,
                rule=str(result.get("ruleId") or rule.get("id") or "unknown")[:128],
                severity=_sarif_severity(result, rule),
                path=unquote(urlsplit(uri).path),
                line=_line(location.get("region", {}).get("startLine")),
                message=str(result.get("message", {}).get("text", "")),
            )


def _sarif_severity(result: dict[str, Any], rule: dict[str, Any]) -> Severity:
    score = rule.get("properties", {}).get("security-severity")
    if score is not None and float(score) >= _HIGH_SECURITY_SEVERITY:
        return "blocker"
    default = rule.get("defaultConfiguration", {}).get("level", "warning")
    return _SARIF_LEVEL[result.get("level", default)]


def _line(value: object) -> int | None:
    return value if isinstance(value, int) and value > 0 else None
