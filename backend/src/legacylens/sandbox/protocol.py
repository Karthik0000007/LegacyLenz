"""What the sandbox accepts and returns.

A request holds SQL and test rows, never an image, command, path or option. A caller who takes
over the worker can therefore run SQL in a throwaway database, and nothing else.
"""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

ScriptStatus = Literal["PASSED", "FAILED", "REFUSED", "TIMEOUT", "NOT_RUN"]
Comparison = Literal["SAME", "DIFFERENT", "NOT_TESTED"]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class StatementInput(Input):
    source: str = Field(max_length=1_000_000)
    target: list[str] = Field(max_length=200)
    # Whether the order of the result counts, and whether it changes with every run.
    ordered: bool = False
    volatile: bool = False


class TableInput(Input):
    table: str = Field(min_length=1, max_length=64)
    # Columns with the current time are different in every run.
    ignored_columns: list[str] = Field(default_factory=list, max_length=1000)


class ScriptInput(Input):
    name: str = Field(max_length=1000)
    statements: list[StatementInput] = Field(max_length=5000)
    changes: list[TableInput] = Field(default_factory=list, max_length=1000)
    # Undo the script afterwards, so that every query script sees the same rows.
    undo: bool = False


class RowsInput(Input):
    table: str = Field(min_length=1, max_length=64)
    columns: list[str] = Field(min_length=1, max_length=1000)
    rows: list[list[str | int | None]] = Field(max_length=100)
    identity: str | None = Field(default=None, max_length=64)


class GroupInput(Input):
    """Scripts that share one database, in the order in which they run."""

    scripts: list[ScriptInput] = Field(max_length=5000)
    fixture: list[RowsInput] = Field(default_factory=list, max_length=1000)


class ValidationRequest(Input):
    groups: list[GroupInput] = Field(min_length=1, max_length=200)
    # Skipped without an error when the MySQL image is not installed.
    compare: bool = True


class DatabaseError(BaseModel):
    statement: int
    sqlstate: str
    message: str


class Difference(BaseModel):
    """The first difference between the databases, found in a result or in a table."""

    statement: int | None = None
    table: str | None = None
    reason: Literal["rows", "order", "columns"]
    mysql: list[str]
    postgres: list[str]


class ScriptReport(BaseModel):
    name: str
    status: ScriptStatus = "NOT_RUN"
    error: DatabaseError | None = None
    duration_ms: int = 0
    comparison: Comparison = "NOT_TESTED"
    # Why the comparison was not possible, such as SOURCE_FAILED or RESULT_CHANGES.
    comparison_reason: str | None = None
    # Decimals were cut to the shorter of the two results.
    rounded: bool = False
    compared: int = 0
    difference: Difference | None = None


class ValidationReport(BaseModel):
    # One list of script reports for every group.
    groups: list[list[ScriptReport]]
    databases: dict[str, str]
    # Tables whose test rows could not be inserted.
    fixture_errors: list[str] = Field(default_factory=list)
    timed_out: bool = False
