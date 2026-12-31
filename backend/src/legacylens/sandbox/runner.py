"""Run scripts in PostgreSQL and, when possible, the originals in MySQL, and compare the results."""

import logging
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from pathlib import Path

import psycopg
import pymysql

from legacylens.migration.target import check_target
from legacylens.sandbox.compare import compare_rows
from legacylens.sandbox.containers import MYSQL, POSTGRES, ContainerRuntime, Running
from legacylens.sandbox.databases import (
    Database,
    MySqlDatabase,
    PostgresDatabase,
    Rows,
    StatementError,
)
from legacylens.sandbox.protocol import (
    GroupInput,
    ScriptInput,
    ScriptReport,
    ValidationReport,
    ValidationRequest,
)

logger = logging.getLogger(__name__)

START_TIMEOUT_SECONDS = 120


class Validator:
    def __init__(self, runtime: ContainerRuntime, timeout_seconds: float) -> None:
        self._runtime = runtime
        self._timeout = timeout_seconds
        # Databases need memory, so there is only one validation at a time.
        self._lock = threading.Lock()

    def validate(self, request: ValidationRequest) -> ValidationReport:
        with self._lock:
            compare = request.compare and self._runtime.is_available(MYSQL)
            mysql = (
                self._runtime.start(MYSQL, _mysql_ready, START_TIMEOUT_SECONDS)
                if compare
                else nullcontext()
            )
            with (
                self._runtime.start(POSTGRES, _postgres_ready, START_TIMEOUT_SECONDS) as target,
                mysql as source,
            ):
                return self._run(request, target, source)

    def _run(
        self, request: ValidationRequest, target: Running, source: Running | None
    ) -> ValidationReport:
        """The time limit starts when the databases are ready."""
        expired = threading.Event()

        def stop() -> None:
            expired.set()
            for running in (target, source):
                if running is not None:
                    running.kill()

        reports = [[ScriptReport(name=s.name) for s in group.scripts] for group in request.groups]
        errors: list[str] = []
        versions = _prepare(target, source)
        watchdog = threading.Timer(self._timeout * len(request.groups), stop)
        watchdog.start()
        try:
            for number, (group, results) in enumerate(zip(request.groups, reports, strict=True)):
                if expired.is_set():
                    break
                with self._databases(f"run_{number}", target, source) as (postgres, original):
                    _Group(group, results, postgres, original, errors).run()
        except (psycopg.Error, pymysql.Error, StatementError):
            # The connection is gone. Without a timeout that means the database crashed.
            logger.warning("database_connection_lost", extra={"expired": expired.is_set()})
            _mark_interrupted(reports, timeout=expired.is_set())
        finally:
            watchdog.cancel()
        if expired.is_set():
            _mark_interrupted(reports, timeout=True)
        return ValidationReport(
            groups=reports,
            databases=versions,
            fixture_errors=sorted(set(errors)),
            timed_out=expired.is_set(),
        )

    @contextmanager
    def _databases(
        self, name: str, target: Running, source: Running | None
    ) -> Iterator[tuple[PostgresDatabase, MySqlDatabase | None]]:
        with _closing(PostgresDatabase(target.socket_dir, "postgres", 30, "admin")) as admin:
            admin.execute(f"CREATE DATABASE {name} OWNER app")
        original = None
        if source is not None:
            with _closing(MySqlDatabase(source.socket_dir, "", 30, "root")) as root:
                root.execute(f"CREATE DATABASE {name}")
                root.execute(f"GRANT ALL ON {name}.* TO app@localhost")
            original = MySqlDatabase(source.socket_dir, name, self._timeout)
        postgres = PostgresDatabase(target.socket_dir, name, self._timeout)
        try:
            yield postgres, original
        finally:
            for database in (postgres, original):
                if database is not None:
                    database.close()
            # The data lives in memory, so space is given back at once.
            _drop(name, target, source)


class _Group:
    """The scripts of one group, which share a database."""

    def __init__(
        self,
        group: GroupInput,
        reports: list[ScriptReport],
        postgres: PostgresDatabase,
        mysql: MySqlDatabase | None,
        errors: list[str],
    ) -> None:
        self._group = group
        self._reports = reports
        self._postgres = postgres
        self._mysql = mysql
        self._errors = errors
        self._waiting = list(group.fixture)

    def run(self) -> None:
        for script, report in zip(self._group.scripts, self._reports, strict=True):
            self._script(script, report)
            if report.status == "TIMEOUT":
                return
            self._insert_rows()

    def _script(self, script: ScriptInput, report: ScriptReport) -> None:
        targets = [sql for statement in script.statements for sql in statement.target]
        if any(finding for sql in targets for finding in check_target(sql)):
            # The converter already checked this. A request that skips it is refused here.
            report.status = "REFUSED"
            return
        started = time.monotonic()
        with _undo(self._postgres, script.undo):
            results = self._run_target(script, report)
            report.duration_ms = round((time.monotonic() - started) * 1000)
            if report.status != "PASSED":
                self._run_source(script, None)
                return
            if self._mysql is None:
                report.comparison_reason = "MYSQL_NOT_AVAILABLE"
                return
            self._run_source(script, report, results)

    def _run_target(self, script: ScriptInput, report: ScriptReport) -> list[Rows | None]:
        results: list[Rows | None] = []
        for index, statement in enumerate(script.statements):
            result = None
            for sql in statement.target:
                try:
                    result = self._postgres.execute(sql)
                except StatementError as error:
                    report.status = "TIMEOUT" if error.timeout else "FAILED"
                    report.error = error.report(index)
                    return results
            results.append(result)
        report.status = "PASSED"
        return results

    def _run_source(
        self,
        script: ScriptInput,
        report: ScriptReport | None,
        results: list[Rows | None] | None = None,
    ) -> None:
        """Run the original too, so that both databases stay in the same state."""
        if self._mysql is None:
            return
        with _undo(self._mysql, script.undo):
            for index, statement in enumerate(script.statements):
                try:
                    rows = self._mysql.execute(statement.source)
                except StatementError as error:
                    logger.info("source_failed", extra={"error_code": error.sqlstate})
                    if report is not None:
                        report.comparison_reason = f"SOURCE_FAILED {error.sqlstate}"
                    return
                if report is None or results is None:
                    continue
                expected = results[index]
                if rows is None or expected is None:
                    continue
                if statement.volatile:
                    report.comparison_reason = "RESULT_CHANGES"
                    continue
                difference, rounded = compare_rows(rows, expected, ordered=statement.ordered)
                report.compared += 1
                report.rounded = report.rounded or rounded
                if difference is not None and report.difference is None:
                    difference.statement = index
                    report.difference = difference
            if report is not None:
                self._compare_tables(script, report)
                self._conclude(report)

    def _compare_tables(self, script: ScriptInput, report: ScriptReport) -> None:
        if self._mysql is None:
            return
        for item in script.changes:
            if self._mysql.is_empty(item.table) is None:
                continue
            source = self._mysql.contents(item.table, item.ignored_columns)
            target = self._postgres.contents(item.table, item.ignored_columns)
            difference, rounded = compare_rows(source["rows"], target["rows"], ordered=False)
            if source["columns"] != target["columns"]:
                difference = None
                report.comparison_reason = "COLUMNS_DIFFER"
                continue
            report.compared += 1
            report.rounded = report.rounded or rounded
            if difference is not None and report.difference is None:
                difference.table = item.table
                report.difference = difference

    @staticmethod
    def _conclude(report: ScriptReport) -> None:
        if report.difference is not None:
            report.comparison = "DIFFERENT"
        elif report.compared and report.comparison_reason is None:
            report.comparison = "SAME"
        elif report.comparison_reason is None:
            report.comparison_reason = "NOTHING_TO_COMPARE"

    def _insert_rows(self) -> None:
        """Fill tables as soon as they exist, unless the scripts bring their own rows."""
        for item in list(self._waiting):
            empty = self._postgres.is_empty(item.table)
            if empty is None:
                continue
            self._waiting.remove(item)
            if not empty:
                continue
            databases: list[Database] = [self._postgres]
            if self._mysql is not None:
                databases.append(self._mysql)
            for row in item.rows:
                try:
                    for database in databases:
                        database.insert(item.table, item.columns, row)
                except StatementError as error:
                    logger.info("fixture_row_failed", extra={"error_code": error.sqlstate})
                    self._errors.append(item.table)
            if item.identity is not None:
                self._postgres.continue_identity(item.table, item.identity)


@contextmanager
def _undo(database: Database, wanted: bool) -> Iterator[None]:
    if not wanted:
        yield
        return
    database.begin()
    try:
        yield
    finally:
        database.rollback()


@contextmanager
def _closing[T: Database](database: T) -> Iterator[T]:
    try:
        yield database
    finally:
        database.close()


def _prepare(target: Running, source: Running | None) -> dict[str, str]:
    """Create the unprivileged users and read the versions."""
    versions = {}
    with _closing(PostgresDatabase(target.socket_dir, "postgres", 30, "admin")) as admin:
        admin.execute("CREATE ROLE app LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE")
        rows = admin.execute("SHOW server_version")
        versions["postgres"] = str(rows[0][0]) if rows else ""
    if source is not None:
        with _closing(MySqlDatabase(source.socket_dir, "", 30, "root")) as root:
            root.execute("CREATE USER app@localhost")
            rows = root.execute("SELECT VERSION()")
            versions["mysql"] = str(rows[0][0]) if rows else ""
    return versions


def _drop(name: str, target: Running, source: Running | None) -> None:
    try:
        with _closing(PostgresDatabase(target.socket_dir, "postgres", 30, "admin")) as admin:
            admin.execute(f"DROP DATABASE {name} WITH (FORCE)")
        if source is not None:
            with _closing(MySqlDatabase(source.socket_dir, "", 30, "root")) as root:
                root.execute(f"DROP DATABASE {name}")
    except (psycopg.Error, pymysql.Error, StatementError):
        # The container is removed with everything in it at the end of the run.
        logger.info("database_not_dropped")


def _mark_interrupted(reports: list[list[ScriptReport]], *, timeout: bool) -> None:
    """The first unfinished script caused the interruption. Later ones were never started."""
    for results in reports:
        for report in results:
            if report.status == "NOT_RUN":
                report.status = "TIMEOUT" if timeout else "FAILED"
                return
            if report.status == "TIMEOUT":
                return


def _postgres_ready(socket_dir: Path) -> bool:
    try:
        PostgresDatabase(socket_dir, "postgres", 5, "admin").close()
    except (psycopg.Error, StatementError):
        return False
    return True


def _mysql_ready(socket_dir: Path) -> bool:
    try:
        MySqlDatabase(socket_dir, "", 5, "root").close()
    except pymysql.Error:
        return False
    return True
