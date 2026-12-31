"""The rule that nothing with a problem can pass."""

import pytest

from legacylens.quality.gates import sql_gate

SAME = {"status": "PASSED", "comparison": "SAME", "comparison_reason": None}


def report(**changes: str | None) -> dict[str, str | None]:
    return {**SAME, **changes}


def test_only_a_clean_validated_script_passes() -> None:
    gate = sql_gate("DETERMINISTIC", {"info"}, report())
    assert (gate.status, gate.reasons) == ("PASS", [])


@pytest.mark.parametrize(
    ("mode", "severities", "validation", "reasons"),
    [
        ("DETERMINISTIC", set(), None, ["NOT_VALIDATED"]),
        ("MANUAL_REQUIRED", set(), None, ["UNRESOLVED_BLOCKER"]),
        # A validation cannot make up for a construct that nobody converted.
        ("MANUAL_REQUIRED", {"blocker"}, SAME, ["UNRESOLVED_BLOCKER"]),
        ("DETERMINISTIC", {"blocker"}, SAME, ["UNRESOLVED_BLOCKER"]),
        ("DETERMINISTIC", set(), report(status="FAILED"), ["VALIDATION_FAILED"]),
        ("DETERMINISTIC", set(), report(status="REFUSED"), ["VALIDATION_FAILED"]),
        ("DETERMINISTIC", set(), report(status="TIMEOUT"), ["VALIDATION_TIMEOUT"]),
        ("DETERMINISTIC", set(), report(status="NOT_RUN"), ["NOT_VALIDATED"]),
        (
            "DETERMINISTIC",
            set(),
            report(status="NOT_RUN", comparison_reason="DEPENDENCY_BLOCKED"),
            ["DEPENDENCY_BLOCKED"],
        ),
        ("DETERMINISTIC", {"info"}, report(comparison="DIFFERENT"), ["RESULT_DIFFERENT"]),
        # A failure counts for suggested text too.
        ("LLM_SUGGESTED", {"warning"}, report(status="FAILED"), ["VALIDATION_FAILED"]),
    ],
)
def test_problems_block(
    mode: str, severities: set[str], validation: dict[str, str | None], reasons: list[str]
) -> None:
    gate = sql_gate(mode, severities, validation)
    assert (gate.status, gate.reasons) == ("BLOCK", reasons)


@pytest.mark.parametrize(
    ("mode", "severities", "validation", "reasons"),
    [
        ("DETERMINISTIC", {"warning"}, SAME, ["WARNINGS"]),
        ("LLM_SUGGESTED", set(), SAME, ["LLM_SUGGESTED"]),
        ("ENGINEER_SUPPLIED", set(), SAME, ["ENGINEER_SUPPLIED"]),
        ("DETERMINISTIC", set(), report(comparison="NOT_TESTED"), ["EQUIVALENCE_NOT_TESTED"]),
        (
            "DETERMINISTIC",
            {"warning"},
            report(comparison="DIFFERENT"),
            ["RESULT_DIFFERENT", "WARNINGS"],
        ),
    ],
)
def test_open_questions_need_a_reviewer(
    mode: str, severities: set[str], validation: dict[str, str | None], reasons: list[str]
) -> None:
    gate = sql_gate(mode, severities, validation)
    assert (gate.status, gate.reasons) == ("REVIEW", reasons)
