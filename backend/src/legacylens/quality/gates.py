"""Quality gates: PASS, REVIEW or BLOCK, always with the reasons.

A gate never approves anything. PASS means that no automatic check found a problem, and a person
still has to decide. BLOCK means that a person cannot approve either until the cause is gone.
"""

from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Literal

from legacylens.core.types import Json

GateStatus = Literal["PASS", "REVIEW", "BLOCK"]


@dataclass(frozen=True)
class Gate:
    status: GateStatus
    reasons: list[str] = field(default_factory=list)


def decide(blocking: Iterable[str], review: Iterable[str]) -> Gate:
    blocking, review = list(blocking), list(review)
    if blocking:
        return Gate("BLOCK", blocking)
    return Gate("REVIEW", review) if review else Gate("PASS")


def sql_gate(mode: str, open_severities: set[str], validation: Json | None) -> Gate:
    """The gate for one converted script.

    `validation` is the sandbox report for exactly this version of the script.
    """
    blocking, review = [], []
    if mode == "MANUAL_REQUIRED" or "blocker" in open_severities:
        blocking.append("UNRESOLVED_BLOCKER")
    if validation is None:
        if not blocking:
            blocking.append("NOT_VALIDATED")
    elif validation["status"] != "PASSED":
        blocking.append(_failure(validation))
    elif validation["comparison"] == "DIFFERENT":
        # A difference that the converter announced is a decision for the reviewer. One that
        # nobody expected is a defect.
        if "warning" in open_severities or mode != "DETERMINISTIC":
            review.append("RESULT_DIFFERENT")
        else:
            blocking.append("RESULT_DIFFERENT")
    elif validation["comparison"] == "NOT_TESTED":
        review.append("EQUIVALENCE_NOT_TESTED")
    if mode in {"LLM_SUGGESTED", "ENGINEER_SUPPLIED"}:
        review.append(mode)
    if "warning" in open_severities:
        review.append("WARNINGS")
    return decide(blocking, review)


def _failure(validation: Json) -> str:
    if validation["status"] == "TIMEOUT":
        return "VALIDATION_TIMEOUT"
    if validation["status"] == "NOT_RUN":
        # Without a blocked dependency, the run ended before it reached this script.
        blocked = validation["comparison_reason"] == "DEPENDENCY_BLOCKED"
        return "DEPENDENCY_BLOCKED" if blocked else "NOT_VALIDATED"
    return "VALIDATION_FAILED"
