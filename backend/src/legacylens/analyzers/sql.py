"""Extract tables, columns, keys, indexes and table usage from SQL scripts."""

import logging
import re
from collections.abc import Iterator
from importlib.metadata import version

import sqlglot
from sqlglot import exp
from sqlglot.errors import ErrorLevel, SqlglotError

from legacylens.analyzers.facts import AttributeValue, Fact, ParseIssue, ParseResult
from legacylens.analyzers.sql_statements import SqlDialect, Statement, split_statements

# SQLGlot logs the text of statements that it cannot parse. Source must never reach the logs.
logging.getLogger("sqlglot").disabled = True

# SQLGlot does not know this MySQL statement. For the question of which tables are read and
# written it is an INSERT, and the replacement has the same length.
_REPLACE_INTO = re.compile(r"\AREPLACE(?=\s)", re.IGNORECASE)

DIALECTS: tuple[SqlDialect, ...] = ("mysql", "postgres")


def parse_statement(text: str, dialect: SqlDialect) -> exp.Expr | None:
    """Return the syntax tree, or None when SQLGlot does not really understand the statement."""
    try:
        parsed = sqlglot.parse(text, read=dialect, error_level=ErrorLevel.RAISE)
    except (SqlglotError, RecursionError, ValueError):
        return None
    trees = [tree for tree in parsed if tree is not None]
    # SQLGlot keeps syntax it does not know as raw text inside a Command.
    if len(trees) != 1 or isinstance(trees[0], exp.Command) or trees[0].find(exp.Command):
        return None
    return trees[0]


def analyze_sql(path: str, source: str) -> ParseResult:
    """Try MySQL first, because it is the main source dialect."""
    results = []
    for dialect in DIALECTS:
        results.append(_analyze(path, source, dialect))
        if not results[-1].issues:
            break
    return min(results, key=lambda result: len(result.issues))


def _analyze(path: str, source: str, dialect: SqlDialect) -> ParseResult:
    extractor = _Extractor(path, dialect)
    statements = split_statements(source, dialect)
    for statement in statements:
        extractor.add(statement)
    module = Fact("module", path.rsplit("/", 1)[-1], path, 1, max(1, len(source.splitlines())))
    failed = bool(statements) and extractor.understood == 0
    return ParseResult(
        status="failed" if failed else "partial" if extractor.issues else "parsed",
        parser=f"sqlglot/{version('sqlglot')} ({dialect})",
        facts=[module, *extractor.facts],
        issues=extractor.issues,
    )


def tables_of(sql: str, dialect: SqlDialect) -> tuple[set[str], set[str], set[str]]:
    """The tables that one statement creates, reads and writes."""
    tree = parse_statement(sql, dialect)
    if tree is None:
        return set(), set(), set()
    access = _table_access(tree)
    created = set()
    if isinstance(tree, exp.Create) and str(tree.args.get("kind", "")).upper() in {"TABLE", "VIEW"}:
        created = {_table_name(tree.this)}
    return created, access.get("reads", set()), access.get("writes", set())


class _Extractor:
    def __init__(self, path: str, dialect: SqlDialect) -> None:
        self.facts: list[Fact] = []
        self.issues: list[ParseIssue] = []
        self.understood = 0
        self._path = path
        self._dialect = dialect

    def add(self, statement: Statement) -> None:
        text = statement.text
        if self._dialect == "mysql":
            text = _REPLACE_INTO.sub("INSERT ", text)
        tree = parse_statement(text, self._dialect)
        if tree is None:
            self._issue("STATEMENT_NOT_PARSED", "A statement could not be parsed.", statement)
            return
        self.understood += 1
        if isinstance(tree, exp.Create):
            self._create(tree, statement)
        elif isinstance(tree, exp.Alter):
            self._alter(tree, statement)
        for access, tables in _table_access(tree).items():
            for table in sorted(tables):
                self._fact(
                    "table_access",
                    table,
                    f"{self._path} {access} {table}",
                    statement,
                    {"source": self._path, "table": table, "access": access},
                )

    def _issue(self, code: str, message: str, statement: Statement) -> None:
        self.issues.append(ParseIssue(code, message, statement.start_line))

    def _fact(
        self,
        kind: str,
        name: str,
        qualified_name: str,
        statement: Statement,
        attributes: dict[str, AttributeValue],
        node: exp.Expr | None = None,
    ) -> None:
        start, end = statement.start_line, statement.end_line
        if node is not None:
            start = end = _line(node, statement)
        self.facts.append(Fact(kind, name, qualified_name, start, end, attributes))

    def _sql(self, node: exp.Expr | None) -> str | None:
        return None if node is None else node.sql(dialect=self._dialect)

    def _create(self, tree: exp.Create, statement: Statement) -> None:
        kind = str(tree.args.get("kind", "")).upper()
        if kind == "TABLE" and isinstance(tree.this, exp.Schema):
            self._table(tree, tree.this, statement)
        elif kind == "INDEX" and isinstance(tree.this, exp.Index):
            table = tree.this.args.get("table")
            parameters = tree.this.args.get("params")
            columns = parameters.args.get("columns") or [] if parameters else []
            if table is not None:
                self._index(
                    _table_name(table),
                    tree.this.name,
                    columns,
                    bool(tree.args.get("unique")),
                    statement,
                )
        elif kind == "VIEW":
            view = tree.find(exp.Table)
            if view is not None:
                name = _table_name(view)
                self._fact("view", name, name, statement, {"view": name})
        elif kind in {"TABLE", "PROCEDURE", "FUNCTION", "TRIGGER"}:
            self._issue(f"{kind}_NOT_ANALYZED", "This kind of definition is not read.", statement)

    def _alter(self, tree: exp.Alter, statement: Statement) -> None:
        table = tree.find(exp.Table)
        handled = table is not None
        for action in tree.args.get("actions") or []:
            constraints = action.expressions if isinstance(action, exp.AddConstraint) else []
            if (
                table is None
                or not constraints
                or not self._constraints(_table_name(table), constraints, statement)
            ):
                handled = False
        if not handled:
            self._issue(
                "ALTER_NOT_APPLIED", "This change is not shown in the table definition.", statement
            )

    def _table(self, tree: exp.Create, schema: exp.Schema, statement: Statement) -> None:
        table = _table_name(schema.this)
        parts = schema.expressions
        primary = {
            column.name
            for part in parts
            for key in part.find_all(exp.PrimaryKey)
            for column in key.expressions
        }
        comment = tree.find(exp.SchemaCommentProperty)
        columns = [part for part in parts if isinstance(part, exp.ColumnDef)]
        self._fact(
            "table",
            table,
            table,
            statement,
            {
                "table": table,
                "column_count": len(columns),
                "comment": comment.this.name if comment else None,
            },
        )
        for position, column in enumerate(columns, start=1):
            self._column(table, column, position, primary, statement)
        others = [part for part in parts if not isinstance(part, exp.ColumnDef)]
        if not self._constraints(table, others, statement):
            self._issue("CONSTRAINT_NOT_READ", "A table constraint was not read.", statement)

    def _column(
        self,
        table: str,
        column: exp.ColumnDef,
        position: int,
        primary: set[str],
        statement: Statement,
    ) -> None:
        kinds = {type(c.kind): c.kind for c in column.constraints}
        is_primary = column.name in primary or exp.PrimaryKeyColumnConstraint in kinds
        not_null = kinds.get(exp.NotNullColumnConstraint)
        default = kinds.get(exp.DefaultColumnConstraint)
        comment = kinds.get(exp.CommentColumnConstraint)
        self._fact(
            "column",
            column.name,
            f"{table}.{column.name}",
            statement,
            {
                "table": table,
                "column": column.name,
                "position": position,
                "data_type": self._sql(column.args.get("kind")) or "",
                "nullable": not is_primary
                and (not_null is None or bool(not_null.args.get("allow_null"))),
                "primary_key": is_primary,
                "auto_increment": exp.AutoIncrementColumnConstraint in kinds
                or exp.GeneratedAsIdentityColumnConstraint in kinds,
                "default": self._sql(default.this) if default else None,
                "comment": comment.this.name if comment else None,
            },
            column,
        )
        if exp.UniqueColumnConstraint in kinds:
            self._index(table, "", [column.this], True, statement, column)
        for reference in column.find_all(exp.Reference):
            self._foreign_key(table, [column.name], reference, statement, column)

    def _constraints(self, table: str, parts: list[exp.Expr], statement: Statement) -> bool:
        """Record keys and indexes. Return False when something was not understood."""
        complete = True
        for part in parts:
            if isinstance(part, exp.Constraint):
                complete &= self._constraints(table, part.expressions, statement)
            elif isinstance(part, exp.ForeignKey):
                names = [column.name for column in part.expressions]
                self._foreign_key(table, names, part.args.get("reference"), statement, part)
            elif isinstance(part, exp.UniqueColumnConstraint):
                schema = part.this
                columns = schema.expressions if isinstance(schema, exp.Schema) else []
                name = schema.this.name if columns and schema.this else ""
                self._index(table, name, columns, True, statement, part)
            elif isinstance(part, exp.IndexColumnConstraint):
                self._index(table, part.name, part.expressions, False, statement, part)
            elif not isinstance(part, exp.PrimaryKey | exp.CheckColumnConstraint):
                complete = False
        return complete

    def _foreign_key(
        self,
        table: str,
        columns: list[str],
        reference: exp.Expr | None,
        statement: Statement,
        node: exp.Expr,
    ) -> None:
        target = reference.find(exp.Table) if reference is not None else None
        if reference is None or target is None:
            self._issue("CONSTRAINT_NOT_READ", "A foreign key was not read.", statement)
            return
        schema = reference.this
        target_columns = (
            [column.name for column in schema.expressions] if isinstance(schema, exp.Schema) else []
        )
        name = _table_name(target)
        self._fact(
            "foreign_key",
            ",".join(columns),
            f"{table}({','.join(columns)}) -> {name}",
            statement,
            {
                "table": table,
                "columns": columns,
                "target_table": name,
                "target_columns": target_columns,
            },
            node,
        )

    def _index(
        self,
        table: str,
        name: str,
        columns: list[exp.Expr],
        unique: bool,
        statement: Statement,
        node: exp.Expr | None = None,
    ) -> None:
        names = [_index_column(column) for column in columns]
        name = name or f"({', '.join(names)})"
        self._fact(
            "index",
            name,
            f"{table}.{name}",
            statement,
            {"table": table, "name": name, "columns": names, "unique": unique},
            node,
        )


def _index_column(node: exp.Expr) -> str:
    column = node.find(exp.Column, exp.Identifier)
    return column.name if column is not None else node.sql()


def _table_name(node: exp.Expr) -> str:
    table = node if isinstance(node, exp.Table) else node.find(exp.Table)
    if table is None:
        return node.name
    return ".".join(part.name for part in table.parts)


def _line(node: exp.Expr, statement: Statement) -> int:
    lines = [item.meta["line"] for item in node.find_all(exp.Identifier) if item.meta.get("line")]
    return statement.start_line + min(lines) - 1 if lines else statement.start_line


def _table_access(tree: exp.Expr) -> dict[str, set[str]]:
    """Which tables a query reads and writes. Definitions are not counted as access."""
    if isinstance(tree, exp.Create):
        query = tree.args.get("expression")
        if not isinstance(query, exp.Query):
            return {}
        return {"reads": set(_sources(query))}
    if not isinstance(tree, exp.Query | exp.Insert | exp.Update | exp.Delete | exp.Merge):
        return {}
    writes: set[str] = set()
    aliases: dict[str, str] = {}
    if not isinstance(tree, exp.Query):
        targets = tree.args.get("tables") or [tree.this]
        aliases = {t.alias: _table_name(t) for t in tree.find_all(exp.Table) if t.alias}
        for target in targets:
            name = _table_name(target)
            writes.add(aliases.get(name, name))
    target = tree.this.find(exp.Table) if writes and tree.this else None
    reads = set(_sources(tree, skip=target))
    if isinstance(tree, exp.Delete):
        reads -= writes | aliases.keys()
    return {"reads": reads, "writes": writes}


def _sources(tree: exp.Expr, skip: exp.Expr | None = None) -> Iterator[str]:
    temporary = {cte.alias for cte in tree.find_all(exp.CTE)}
    for table in tree.find_all(exp.Table):
        name = _table_name(table)
        if table is not skip and name and name not in temporary:
            yield name
