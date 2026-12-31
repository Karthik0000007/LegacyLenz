"""Synthetic rows for the tables of a migration.

The same rows go into MySQL and PostgreSQL. They are chosen to make differences visible: mixed
case, NULL, zero, Japanese text and month ends. No real data is ever involved.
"""

import hashlib
import json
from dataclasses import asdict, dataclass
from datetime import date, timedelta

from legacylens.migration.catalog import Catalog, Column, Table

FIXTURE_VERSION = "synthetic/1"
ROWS = 8
_TEXTS = ["Sato", "sato", "SUZUKI", "田中 太郎", "Tokyo-1", "x", "A,B", "50%"]
_NUMBERS = [1, 0, 7, 250, 3, 12, 99, 40]
_DAYS = ["2024-01-31", "2024-02-29", "2023-12-31", "2024-03-10", "2024-06-30", "2024-07-01"]
_LIMITS = {"tinyint": 127, "utinyint": 255, "smallint": 32767, "usmallint": 65535}

Value = str | int | None


@dataclass(frozen=True)
class TableRows:
    table: str
    columns: list[str]
    rows: list[list[Value]]
    # The identity column, whose sequence has to continue after the inserted rows.
    identity: str | None


def synthetic_rows(catalog: Catalog) -> list[TableRows]:
    """Rows for every table, with referenced tables first."""
    return [_rows(table, catalog) for table in _sorted(catalog)]


def fixture_hash(fixture: list[TableRows]) -> str:
    data = json.dumps([asdict(item) for item in fixture], ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(data.encode()).hexdigest()


def _sorted(catalog: Catalog) -> list[Table]:
    ordered: dict[str, Table] = {}

    def visit(table: Table, path: tuple[str, ...]) -> None:
        for key in table.foreign_keys:
            parent = catalog.tables.get(key.table)
            if parent is not None and parent.name not in (*path, table.name):
                visit(parent, (*path, table.name))
        ordered.setdefault(table.name, table)

    for table in catalog.tables.values():
        visit(table, ())
    return list(ordered.values())


def _rows(table: Table, catalog: Catalog) -> TableRows:
    columns = [column for column in table.columns.values() if not column.generated]
    unique = {name for key in table.keys for name in key}
    parents = {
        column: (catalog.tables.get(key.table), target)
        for key in table.foreign_keys
        for column, target in zip(key.columns, key.target_columns, strict=False)
    }
    rows = []
    for index in range(ROWS):
        row = []
        for column in columns:
            parent, target = parents.get(column.name, (None, ""))
            if parent is not None and target in parent.columns:
                # A row of the parent table has the same value, because values are deterministic.
                keys = {name for key in parent.keys for name in key}
                row.append(_value(parent.columns[target], index % ROWS, target in keys))
            else:
                row.append(_value(column, index, column.name in unique))
        rows.append(row)
    identity = next((column.name for column in columns if column.auto_increment), None)
    return TableRows(table.name, [column.name for column in columns], rows, identity)


def _value(column: Column, index: int, unique: bool) -> Value:
    if column.nullable and not unique and index % 4 == 3:
        return None
    kind = column.type
    size = column.parameters[0] if column.parameters else None
    if column.is_enum:
        return column.values[index % len(column.values)] if column.values else None
    if column.is_text:
        text = _TEXTS[index % len(_TEXTS)]
        limit = size or (1 if kind == "char" else 200)
        return f"{index}{text}"[:limit] if unique else text[:limit]
    if kind.endswith("int"):
        if unique:
            return index + 1
        if kind == "tinyint" and size == 1:
            return index % 2
        return min(_NUMBERS[index % len(_NUMBERS)], _LIMITS.get(kind, 250))
    return _other_value(kind, column, index, unique)


def _other_value(kind: str, column: Column, index: int, unique: bool) -> Value:
    if kind in {"decimal", "udecimal"}:
        digits, scale = (column.parameters + [10, 0][len(column.parameters) :])[:2]
        number = index + 1 if unique else _NUMBERS[index % len(_NUMBERS)]
        whole = number % 10 ** max(digits - scale, 1)
        return f"{whole}.{'5'.ljust(scale, '0')}" if scale else str(whole)
    if kind in {"float", "double", "udouble"}:
        return str(_NUMBERS[index % len(_NUMBERS)] + 0.5)
    day = date.fromisoformat(_DAYS[index % len(_DAYS)])
    if unique:
        day = date(2024, 1, 1) + timedelta(days=index)
    if kind == "date":
        return day.isoformat()
    if kind in {"datetime", "timestamp", "timestamptz"}:
        return f"{day.isoformat()} 23:59:{59 - index}"
    if kind == "time":
        return f"{index:02}:30:00"
    if kind == "year":
        return 2020 + index
    if kind == "json":
        return json.dumps({"id": index, "name": _TEXTS[index % len(_TEXTS)]}, ensure_ascii=False)
    # Binary and bit columns stay empty where they can. Otherwise the row is skipped and reported.
    return None
