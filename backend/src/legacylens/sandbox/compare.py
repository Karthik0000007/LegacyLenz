"""Decide whether two databases returned the same result.

Drivers return different Python types for the same value. They are brought to one form first, and
everything that is not a difference in representation counts as a difference.
"""

import json
from collections import Counter
from collections.abc import Sequence
from datetime import UTC, date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from legacylens.sandbox.protocol import Difference

# Both databases calculate divisions exactly, but MySQL keeps fewer decimals.
MIN_SHARED_DECIMALS = 4
SAMPLE_ROWS = 3
MAX_SAMPLE_LENGTH = 200

Row = Sequence[Any]


def compare_rows(
    mysql: Sequence[Row], postgres: Sequence[Row], *, ordered: bool
) -> tuple[Difference | None, bool]:
    """The first difference, and whether decimals had to be rounded."""
    if mysql and postgres and len(mysql[0]) != len(postgres[0]):
        return _difference("columns", mysql, postgres), False
    left, right, rounded = [], [], False
    if len(mysql) == len(postgres):
        if not ordered:
            # Pair up equal rows. Rounding needs neighbours, so rows are sorted by their text.
            mysql, postgres = sorted(mysql, key=_sort_key), sorted(postgres, key=_sort_key)
        for first, second in zip(mysql, postgres, strict=True):
            pairs = [_pair(a, b) for a, b in zip(first, second, strict=True)]
            left.append(tuple(pair[0] for pair in pairs))
            right.append(tuple(pair[1] for pair in pairs))
            rounded = rounded or any(pair[2] for pair in pairs)
        if left == right:
            return None, rounded
        if ordered and Counter(map(repr, left)) == Counter(map(repr, right)):
            return _difference("order", mysql, postgres), False
    return _difference("rows", mysql, postgres), False


def _difference(reason: Any, mysql: Sequence[Row], postgres: Sequence[Row]) -> Difference:
    start = next(
        (i for i, (a, b) in enumerate(zip(mysql, postgres, strict=False)) if _text(a) != _text(b)),
        min(len(mysql), len(postgres)),
    )
    return Difference(
        reason=reason,
        mysql=[_text(row) for row in mysql[start : start + SAMPLE_ROWS]],
        postgres=[_text(row) for row in postgres[start : start + SAMPLE_ROWS]],
    )


def _text(row: Row) -> str:
    return " | ".join("NULL" if value is None else str(value) for value in row)[:MAX_SAMPLE_LENGTH]


def _sort_key(row: Row) -> list[tuple[int, Decimal, str]]:
    keys = []
    for value in row:
        plain = _plain(value)
        if plain is None:
            keys.append((0, Decimal(0), ""))
        elif isinstance(plain, Decimal):
            keys.append((1, plain, ""))
        else:
            keys.append((2, Decimal(0), str(plain)))
    return keys


def _pair(mysql: Any, postgres: Any) -> tuple[Any, Any, bool]:
    left, right = _plain(mysql), _plain(postgres)
    if isinstance(left, Decimal) and isinstance(right, Decimal) and left != right:
        shared = min(_decimals(left), _decimals(right))
        if shared >= MIN_SHARED_DECIMALS:
            step = Decimal(1).scaleb(-shared)
            rounded_left = left.quantize(step, ROUND_HALF_UP)
            rounded_right = right.quantize(step, ROUND_HALF_UP)
            return rounded_left, rounded_right, True
    if isinstance(right, dict | list) and isinstance(left, str):
        try:
            left = json.loads(left)
        except ValueError:
            return left, right, False
    if isinstance(left, bytes) and isinstance(right, str) and set(right) <= {"0", "1"}:
        # A BIT column: bytes in MySQL, digits in PostgreSQL.
        return int.from_bytes(left), int(right or "0", 2), False
    return left, right, False


def _decimals(value: Decimal) -> int:
    exponent = value.as_tuple().exponent
    return -exponent if isinstance(exponent, int) and exponent < 0 else 0


def _plain(value: Any) -> Any:
    if isinstance(value, bool | int | Decimal):
        return Decimal(int(value) if isinstance(value, bool) else value)
    if isinstance(value, float):
        return Decimal(f"{value:.12g}")
    if isinstance(value, datetime):
        moment = value.astimezone(UTC) if value.tzinfo else value
        return moment.replace(tzinfo=None).isoformat(sep=" ")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, time):
        return str(timedelta(hours=value.hour, minutes=value.minute, seconds=value.second))
    if isinstance(value, timedelta):
        return str(value)
    if isinstance(value, memoryview | bytearray):
        return bytes(value)
    return value
