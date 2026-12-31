"""Values that mean the same in both databases are equal. Everything else is a difference."""

from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

import pytest

from legacylens.sandbox.compare import compare_rows


@pytest.mark.parametrize(
    ("mysql", "postgres"),
    [
        (1, True),
        (Decimal("3.0"), 3),
        (0.1, Decimal("0.1")),
        (timedelta(hours=9, minutes=30), time(9, 30)),
        (datetime.fromisoformat("2024-01-01T09:00"), datetime(2024, 1, 1, 9, tzinfo=UTC)),
        (date(2024, 1, 1), date(2024, 1, 1)),
        ('{"a": 1, "b": [2]}', {"b": [2], "a": 1}),
        (b"\x05", "00000101"),
        (b"ab", memoryview(b"ab")),
        (None, None),
    ],
)
def test_same_value_in_another_type(mysql: Any, postgres: Any) -> None:
    assert compare_rows([(mysql,)], [(postgres,)], ordered=True) == (None, False)


@pytest.mark.parametrize(
    ("mysql", "postgres"),
    [
        (None, ""),
        (None, 0),
        ("Sato", "sato"),
        ("a", "a "),
        (Decimal("0.3333"), 0),
        # Fewer than four shared decimals are not a matter of precision.
        (Decimal("0.33"), Decimal("0.333333")),
        ("1", 1),
        ("not json", {"a": 1}),
    ],
)
def test_real_differences(mysql: Any, postgres: Any) -> None:
    difference, _ = compare_rows([(mysql,)], [(postgres,)], ordered=True)
    assert difference is not None
    assert difference.reason == "rows"


def test_shorter_division_result_is_reported_as_rounded() -> None:
    rows = compare_rows([(Decimal("0.6667"),)], [(Decimal("0.66666666666667"),)], ordered=True)
    assert rows == (None, True)


def test_order_counts_only_when_the_query_sorts() -> None:
    assert compare_rows([(1,), (2,)], [(2,), (1,)], ordered=False)[0] is None
    difference, _ = compare_rows([(1,), (2,)], [(2,), (1,)], ordered=True)
    assert difference is not None
    assert (difference.reason, difference.mysql[0], difference.postgres[0]) == ("order", "1", "2")


def test_duplicates_and_missing_rows_are_found() -> None:
    difference, _ = compare_rows([(1,), (1,), (2,)], [(1,), (2,), (2,)], ordered=False)
    assert difference is not None
    difference, _ = compare_rows([(1,), (2,)], [(1,)], ordered=False)
    assert difference is not None
    assert (difference.mysql, difference.postgres) == (["2"], [])


def test_other_number_of_columns() -> None:
    difference, _ = compare_rows([(1, 2)], [(1,)], ordered=True)
    assert difference is not None
    assert difference.reason == "columns"


def test_long_values_are_cut_in_the_report() -> None:
    difference, _ = compare_rows([("x" * 5000,)], [("y",)], ordered=True)
    assert difference is not None
    assert len(difference.mysql[0]) == 200
