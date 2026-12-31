"""The two databases behind one small interface. Statements run as a user without privileges."""

import re
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any

import psycopg
import pymysql
from psycopg import sql

from legacylens.migration.target import quote_name
from legacylens.sandbox.protocol import DatabaseError

MAX_ROWS = 1000
MAX_MESSAGE = 300
Rows = list[tuple[Any, ...]]


class StatementError(Exception):
    def __init__(self, sqlstate: str, message: str, *, timeout: bool = False) -> None:
        super().__init__(sqlstate)
        self.sqlstate = sqlstate
        # The first line only. Later lines repeat the statement.
        self.message = message.strip().split("\n", 1)[0][:MAX_MESSAGE]
        self.timeout = timeout

    def report(self, statement: int) -> DatabaseError:
        return DatabaseError(statement=statement, sqlstate=self.sqlstate, message=self.message)


class Database(ABC):
    @abstractmethod
    def execute(self, statement: str, parameters: list[Any] | None = None) -> Rows | None:
        """Rows of a query, or None for a statement without a result."""

    @abstractmethod
    def quote(self, name: str) -> str: ...

    @abstractmethod
    def close(self) -> None: ...

    def begin(self) -> None:
        self.execute("BEGIN")

    def rollback(self) -> None:
        self.execute("ROLLBACK")

    def insert(self, table: str, columns: list[str], row: list[Any]) -> None:
        names = ", ".join(self.quote(name) for name in columns)
        values = ", ".join(["%s"] * len(row))
        # Names are quoted and values are parameters.
        statement = f"INSERT INTO {self.quote(table)} ({names}) VALUES ({values})"  # noqa: S608  # nosec B608
        self.execute(statement, row)

    def is_empty(self, table: str) -> bool | None:
        """None when the table does not exist."""
        try:
            return not self.execute(f"SELECT 1 FROM {self.quote(table)} LIMIT 1")  # noqa: S608  # nosec B608
        except StatementError:
            return None

    def contents(self, table: str, ignored: list[str]) -> dict[str, list[Any]]:
        """Every row as a list of values, with the columns in alphabetical order."""
        columns = [name for name in self.columns(table) if name not in ignored]
        names = ", ".join(self.quote(name) for name in columns)
        rows = self.execute(f"SELECT {names} FROM {self.quote(table)}") or []  # noqa: S608  # nosec B608
        return {"columns": columns, "rows": rows}

    @abstractmethod
    def columns(self, table: str) -> list[str]: ...


class PostgresDatabase(Database):
    def __init__(self, socket_dir: Path, name: str, timeout: float, user: str = "app") -> None:
        self._connection = psycopg.connect(
            host=str(socket_dir), user=user, dbname=name, autocommit=True, connect_timeout=5
        )
        self._connection.execute(
            sql.SQL("SET statement_timeout = {}").format(sql.Literal(int(timeout * 1000)))
        )

    def execute(self, statement: str, parameters: list[Any] | None = None) -> Rows | None:
        try:
            # The statement comes from the converter and was checked by the allow-list.
            cursor = self._connection.execute(statement, parameters)
            return cursor.fetchmany(MAX_ROWS) if cursor.description else None
        except psycopg.Error as error:
            timeout = isinstance(error, psycopg.errors.QueryCanceled) or self._connection.closed
            message = error.diag.message_primary or type(error).__name__
            raise StatementError(
                error.sqlstate or "08006", message, timeout=bool(timeout)
            ) from error

    def quote(self, name: str) -> str:
        return quote_name(name)

    def columns(self, table: str) -> list[str]:
        rows = self.execute(
            "SELECT attname::text FROM pg_attribute WHERE attrelid = %s::regclass "
            'AND attnum > 0 AND NOT attisdropped ORDER BY attname COLLATE "C"',
            [self.quote(table)],
        )
        return [row[0] for row in rows or []]

    def continue_identity(self, table: str, column: str) -> None:
        """Let the sequence continue after rows with explicit ids, as MySQL does by itself."""
        target, name = self.quote(table), self.quote(column)
        self.execute(
            f"SELECT setval(pg_get_serial_sequence(%s, %s), max({name})) FROM {target}",  # noqa: S608  # nosec B608
            [target, column],
        )

    def close(self) -> None:
        self._connection.close()


class MySqlDatabase(Database):
    def __init__(self, socket_dir: Path, name: str, timeout: float, user: str = "app") -> None:
        self._connection = pymysql.connect(
            unix_socket=str(socket_dir / "mysql.sock"),
            user=user,
            database=name or None,
            charset="utf8mb4",
            autocommit=True,
            connect_timeout=5,
            read_timeout=timeout,
        )

    def execute(self, statement: str, parameters: list[Any] | None = None) -> Rows | None:
        try:
            with self._connection.cursor() as cursor:
                cursor.execute(statement, parameters)
                return list(cursor.fetchmany(MAX_ROWS)) if cursor.description else None
        except pymysql.Error as error:
            code = str(error.args[0]) if error.args else "UNKNOWN"
            message = str(error.args[1]) if len(error.args) > 1 else type(error).__name__
            raise StatementError(code, message, timeout=code == "2013") from error

    def quote(self, name: str) -> str:
        return "`" + re.sub("`", "``", name) + "`"

    def columns(self, table: str) -> list[str]:
        rows = self.execute(f"SHOW COLUMNS FROM {self.quote(table)}") or []
        return sorted(str(row[0]).lower() for row in rows)

    def close(self) -> None:
        self._connection.close()
