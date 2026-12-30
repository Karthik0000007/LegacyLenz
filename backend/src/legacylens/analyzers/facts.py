"""The common result format for every language analyzer."""

from dataclasses import dataclass, field
from typing import Literal

AttributeValue = str | int | bool | None | list[str]


@dataclass(frozen=True)
class Fact:
    """Something a parser established, tied to an inclusive line range (starting at 1)."""

    kind: str
    name: str
    qualified_name: str
    start_line: int
    end_line: int
    attributes: dict[str, AttributeValue] = field(default_factory=dict)


@dataclass(frozen=True)
class ParseIssue:
    code: str
    message: str
    line: int | None = None


@dataclass(frozen=True)
class ParseResult:
    status: Literal["parsed", "partial", "failed"]
    parser: str
    facts: list[Fact] = field(default_factory=list)
    issues: list[ParseIssue] = field(default_factory=list)
