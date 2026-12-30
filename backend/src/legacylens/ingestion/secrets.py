"""Find likely credentials and remove them before text reaches a model, index or screen.

Redaction never changes line numbers, so evidence line ranges stay correct. Detection is by
pattern and cannot be complete, which is why public demos must use synthetic data.
"""

import re
from dataclasses import dataclass

REDACTED = "[REDACTED]"


@dataclass(frozen=True)
class SecretFinding:
    """Where a likely secret is. The value itself is never stored."""

    rule: str
    line: int


# Where a pattern has a "secret" group, only that group is removed.
_RULES: list[tuple[str, re.Pattern[str]]] = [
    ("aws_access_key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("github_token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_\w{50,})\b")),
    ("slack_token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}")),
    ("api_key", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}")),
    ("jwt", re.compile(r"\beyJ[\w-]{8,}\.eyJ[\w-]{8,}\.[\w-]{8,}")),
    ("url_password", re.compile(r"\b[a-z][a-z0-9+.-]*://[^\s:/@]*:(?P<secret>[^\s@/]+)@", re.I)),
    (
        "assigned_secret",
        re.compile(
            r"""(?:password|passwd|pwd|secret|token|api[_-]?key|private[_-]?key|credential)\w*
                ["']?\s*(?::\s*[\w\[\]| .]+)?(?:=|:|=>)\s*
                (?P<quote>["'])(?P<secret>[^"'\n]{4,})(?P=quote)""",
            re.I | re.X,
        ),
    ),
    (
        "assigned_secret",
        re.compile(
            r"""^\s*[\w.-]*(?:password|passwd|pwd|secret|token|api[_-]?key)[\w-]*
                \s*[=:]\s*(?P<secret>[^\s"'#$(){}<>,;]{6,})\s*$""",
            re.I | re.X,
        ),
    ),
]
_KEY_BEGIN = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")
_KEY_END = re.compile(r"-----END [A-Z ]*PRIVATE KEY-----")


def redact(text: str) -> tuple[str, list[SecretFinding]]:
    """Return the text with likely secrets replaced, and where they were found."""
    findings: list[SecretFinding] = []
    output: list[str] = []
    in_key = False
    for number, original in enumerate(text.split("\n"), start=1):
        if not in_key and _KEY_BEGIN.search(original):
            findings.append(SecretFinding("private_key", number))
            in_key = True
        if in_key:
            in_key = not _KEY_END.search(original)
            output.append(REDACTED)
            continue
        line = original
        for rule, pattern in _RULES:
            line, count = pattern.subn(_replace, line)
            if count and REDACTED in line and line != original:
                finding = SecretFinding(rule, number)
                if finding not in findings:
                    findings.append(finding)
        output.append(line)
    return "\n".join(output), findings


def _replace(match: re.Match[str]) -> str:
    if "secret" not in match.re.groupindex:
        return REDACTED
    start, end = match.span("secret")
    offset = match.start()
    whole = match.group(0)
    return whole[: start - offset] + REDACTED + whole[end - offset :]
