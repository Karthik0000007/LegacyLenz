"""Convert one MySQL script, statement by statement.

Each statement ends in one of two ways: converted by rules and accepted by PostgreSQL's own
parser, or left for an engineer with the reason. Nothing is dropped without a finding.
"""

import re
from dataclasses import dataclass, field
from importlib.metadata import version
from typing import Any, Literal

from sqlglot import exp
from sqlglot.errors import ErrorLevel, SqlglotError

from legacylens.analyzers.sql import parse_statement
from legacylens.analyzers.sql_statements import Statement, split_statements
from legacylens.migration.catalog import Catalog, table_name
from legacylens.migration.queries import QueryRewriter
from legacylens.migration.rules import Finding
from legacylens.migration.tables import TableConverter
from legacylens.migration.target import check_target, quote_name
from legacylens.migration.writes import rewrite_write

CONVERTER_VERSION = "mysql-postgres/1"
Mode = Literal["DETERMINISTIC", "MANUAL_REQUIRED", "LLM_SUGGESTED", "ENGINEER_SUPPLIED"]

_VERSION_COMMENT = re.compile(r"/\*!\d*(.*?)\*/", re.DOTALL)
_SESSION = re.compile(r"(?:UN)?LOCK\s+TABLES?\b|SET\s+NAMES\b|USE\b", re.IGNORECASE)
# Settings that dump tools switch off while loading and that have no effect on the result.
_HARMLESS_SETTINGS = {
    "foreign_key_checks",
    "unique_checks",
    "autocommit",
    "sql_notes",
    "character_set_client",
    "character_set_results",
    "collation_connection",
    "old_character_set_client",
}
_FOREIGN_KEY_CHECKS = re.compile(r"\bFOREIGN_KEY_CHECKS\s*=\s*([01])", re.IGNORECASE)
# Words that SQLGlot reads as something else or drops.
_KEYWORDS = re.compile(
    r"\b(STRAIGHT_JOIN|HIGH_PRIORITY|LOW_PRIORITY|DELAYED|SQL_CALC_FOUND_ROWS|SQL_NO_CACHE|"
    r"SQL_CACHE|SQL_SMALL_RESULT|SQL_BIG_RESULT|SQL_BUFFER_RESULT|OUTFILE|DUMPFILE|QUICK)\b",
    re.IGNORECASE,
)
_QUOTED = re.compile(r"'(?:[^'\\]|\\.|'')*'|\"(?:[^\"\\]|\\.|\"\")*\"|`[^`]*`|/\*.*?\*/", re.DOTALL)

_VOLATILE = (
    exp.CurrentTimestamp,
    exp.CurrentDate,
    exp.CurrentTime,
    exp.UtcTimestamp,
    exp.Rand,
    exp.Uuid,
)
_VOLATILE_NAMES = {"NOW", "SYSDATE", "UUID", "UNIX_TIMESTAMP", "LAST_INSERT_ID", "CONNECTION_ID"}


@dataclass
class ConvertedStatement:
    start_line: int
    end_line: int
    kind: str
    source: str
    target: list[str]
    mode: Mode
    findings: list[Finding] = field(default_factory=list)
    # Tables that the statement mentions, creates and changes.
    uses: list[str] = field(default_factory=list)
    creates: list[str] = field(default_factory=list)
    changes: list[str] = field(default_factory=list)
    # Whether the order of the result counts, and whether it changes with every run.
    ordered: bool = False
    volatile: bool = False
    # Comments between the previous statement and this one, in PostgreSQL syntax.
    comment: str = ""


def tool_versions() -> dict[str, str]:
    return {
        "converter": CONVERTER_VERSION,
        "sqlglot": version("sqlglot"),
        "pglast": version("pglast"),
    }


def convert_script(text: str, catalog: Catalog) -> list[ConvertedStatement]:
    statements = split_statements(text)
    lines = text.splitlines()
    created = [_created_table(statement) for statement in statements]
    waiting: dict[str, list[str]] = {}
    results = []
    previous_end = 0
    checks_off = False
    for index, statement in enumerate(statements):
        later = {name for name in created[index + 1 :] if name}
        result = _convert(statement, catalog, later - {created[index] or ""}, waiting)
        switch = _FOREIGN_KEY_CHECKS.search(statement.text) if result.kind == "SET" else None
        if switch is not None:
            checks_off = switch.group(1) == "0"
        elif checks_off and result.kind in {"DELETE", "UPDATE"}:
            result.findings.append(Finding("FOREIGN_KEYS_OFF"))
        result.comment = _comment(lines[previous_end : statement.start_line - 1])
        previous_end = statement.end_line
        results.append(result)
    return results


def _created_table(statement: Statement) -> str | None:
    tree = parse_statement(_unwrap(statement.text), "mysql")
    is_table = isinstance(tree, exp.Create) and isinstance(tree.this, exp.Schema)
    return table_name(tree) if is_table and tree is not None else None


def _unwrap(text: str) -> str:
    """MySQL runs the content of /*!40101 ... */. Other databases see a comment."""
    return _VERSION_COMMENT.sub(r"\1", text).strip()


def _convert(
    statement: Statement, catalog: Catalog, later: set[str], waiting: dict[str, list[str]]
) -> ConvertedStatement:
    rewriter = QueryRewriter(catalog)
    result = ConvertedStatement(
        statement.start_line,
        statement.end_line,
        kind=statement.text.split(None, 1)[0].upper().strip("/*!0123456789") or "SESSION",
        source=statement.text,
        target=[],
        mode="DETERMINISTIC",
        findings=rewriter.findings,
    )
    text = _unwrap(statement.text)
    if not text or _SESSION.match(text):
        rewriter.note("SESSION_STATEMENT")
        return result

    bare = _QUOTED.sub("''", text)
    keyword = _KEYWORDS.search(bare)
    if keyword is not None:
        rewriter.note("OPTION_UNSUPPORTED", keyword.group(1).upper())
    if "||" in bare:
        rewriter.note("PIPES_AS_OR")
    tree = parse_statement(text, "mysql")
    if tree is None:
        rewriter.note("PARSER_UNSUPPORTED")
    else:
        # The conversion changes the tree, so everything about the source is read first.
        _describe(result, tree)
        try:
            result.target = _convert_tree(tree, rewriter, later, waiting)
        except (SqlglotError, RecursionError, ValueError, AttributeError, KeyError, TypeError):
            # An unexpected tree shape must end as work for an engineer, never as a guess.
            rewriter.note("STATEMENT_UNSUPPORTED", result.kind)
    if not _is_blocked(result):
        for sql in result.target:
            for finding in check_target(sql):
                rewriter.note(finding.rule, finding.detail)
    if _is_blocked(result):
        result.mode = "MANUAL_REQUIRED"
        result.target = []
    elif result.creates:
        result.target += waiting.pop(result.creates[0], [])
    return result


def _describe(result: ConvertedStatement, tree: exp.Expr) -> None:
    result.kind = _kind(tree)
    temporary = {cte.alias.lower() for cte in tree.find_all(exp.CTE)}
    result.uses = sorted({table_name(item) for item in tree.find_all(exp.Table)} - temporary - {""})
    if isinstance(tree, exp.Create) and str(tree.args.get("kind")).upper() in {"TABLE", "VIEW"}:
        result.creates = [table_name(tree)]
    if isinstance(tree, exp.Create | exp.Alter):
        result.changes = [table_name(tree)] if result.kind.endswith("TABLE") else []
    elif isinstance(tree, exp.TruncateTable):
        result.changes = result.uses
    elif isinstance(tree, exp.Insert | exp.Update | exp.Delete):
        # A join decides later which table is changed, so all of them are compared.
        result.changes = result.uses
    result.ordered = isinstance(tree, exp.Query) and tree.args.get("order") is not None
    names = {n.name.upper() for n in tree.find_all(exp.Anonymous) if not n.expressions}
    result.volatile = bool(names & _VOLATILE_NAMES) or tree.find(*_VOLATILE) is not None


def _is_blocked(result: ConvertedStatement) -> bool:
    return any(finding.severity == "blocker" for finding in result.findings)


def _kind(tree: exp.Expr) -> str:
    kind = tree.args.get("kind")
    if isinstance(tree, exp.Create | exp.Drop | exp.Alter) and kind:
        return f"{tree.key.upper()} {str(kind).upper()}"
    return "SELECT" if isinstance(tree, exp.Query) else tree.key.upper()


def _convert_tree(
    tree: exp.Expr, rewriter: QueryRewriter, later: set[str], waiting: dict[str, list[str]]
) -> list[str]:
    if isinstance(tree, exp.Set):
        return _set(tree, rewriter)
    if isinstance(tree, exp.Transaction):
        return ["BEGIN"]
    if isinstance(tree, exp.Commit | exp.Rollback):
        return [tree.key.upper()]
    if isinstance(tree, exp.Create):
        return _create(tree, rewriter, later, waiting)
    if isinstance(tree, exp.Alter):
        return TableConverter(rewriter).alter(tree)
    if isinstance(tree, exp.Drop):
        return _drop(tree, rewriter)
    if isinstance(tree, exp.TruncateTable):
        tables = ", ".join(quote_name(rewriter.name(t.name)) for t in tree.expressions)
        # MySQL restarts AUTO_INCREMENT here.
        return [f"TRUNCATE TABLE {tables} RESTART IDENTITY"]
    if isinstance(tree, exp.Insert | exp.Update | exp.Delete):
        # Conditions are rewritten after the statement has its PostgreSQL shape.
        rewritten = rewrite_write(tree, rewriter)
        return [_write(rewriter.rewrite(rewritten))] if rewritten is not None else []
    if isinstance(tree, exp.Query):
        return [_write(rewriter.rewrite(tree))]
    rewriter.note("STATEMENT_UNSUPPORTED", tree.key.upper())
    return []


def _write(tree: exp.Expr) -> str:
    return str(tree.sql("postgres", pretty=True, unsupported_level=ErrorLevel.RAISE))


def _set(tree: exp.Set, rewriter: QueryRewriter) -> list[str]:
    for item in tree.expressions:
        target = item.this.this if isinstance(item.this, exp.EQ) else item.this
        if isinstance(target, exp.Parameter):
            # Dump files store the old settings in variables such as @OLD_SQL_MODE.
            if not target.name.upper().startswith("OLD_"):
                rewriter.note("VARIABLE_UNSUPPORTED", target.name)
        elif target.name.lower() not in _HARMLESS_SETTINGS and item.args.get("kind") != "NAMES":
            rewriter.note("SESSION_SETTING", target.name.lower())
    rewriter.note("SESSION_STATEMENT")
    return []


def _create(
    tree: exp.Create, rewriter: QueryRewriter, later: set[str], waiting: dict[str, list[str]]
) -> list[str]:
    kind = str(tree.args.get("kind") or "").upper()
    converter = TableConverter(rewriter)
    if (
        kind == "TABLE"
        and isinstance(tree.this, exp.Schema)
        and tree.args.get("expression") is None
    ):
        target = converter.create(tree, later)
        for table, sql in converter.moved:
            waiting.setdefault(table, []).append(sql)
        return target
    if kind == "TABLE" and isinstance(tree.this, exp.Table):
        name = quote_name(rewriter.name(tree.this.name))
        properties = tree.args.get("properties")
        items = properties.expressions if properties is not None else []
        if len(items) == 1 and isinstance(items[0], exp.LikeProperty):
            source = quote_name(rewriter.name(items[0].this.name))
            return [f"CREATE TABLE {name} (LIKE {source} INCLUDING ALL)"]
        query = tree.args.get("expression")
        if not items and isinstance(query, exp.Query):
            return [f"CREATE TABLE {name} AS\n{_write(rewriter.rewrite(query.copy()))}"]
    if kind == "INDEX" and isinstance(tree.this, exp.Index):
        parameters = tree.this.args.get("params")
        columns = parameters.args.get("columns") or [] if parameters is not None else []
        table = rewriter.name(tree.this.args["table"].name)
        return converter.index(table, tree.this.name, columns, None, bool(tree.args.get("unique")))
    if kind == "VIEW":
        return _view(tree, rewriter)
    rewriter.note("STATEMENT_UNSUPPORTED", _kind(tree))
    return []


def _view(tree: exp.Create, rewriter: QueryRewriter) -> list[str]:
    view = tree.this
    columns = ""
    if isinstance(view, exp.Schema):
        names = (quote_name(rewriter.name(item.name)) for item in view.expressions)
        columns = f" ({', '.join(names)})"
        view = view.this
    invoker = ""
    properties = tree.args.get("properties")
    for item in properties.expressions if properties is not None else []:
        if isinstance(item, exp.SqlSecurityProperty):
            if str(item.this).upper() == "INVOKER":
                invoker = " WITH (security_invoker = true)"
        elif not isinstance(item, exp.DefinerProperty | exp.AlgorithmProperty):
            rewriter.note("OPTION_UNSUPPORTED", type(item).__name__)
    if properties is not None:
        rewriter.note("VIEW_OPTION")
    replace = "OR REPLACE " if tree.args.get("replace") else ""
    name = quote_name(rewriter.name(view.name))
    query = _write(rewriter.rewrite(tree.args["expression"].copy()))
    return [f"CREATE {replace}VIEW {name}{columns}{invoker} AS\n{query}"]


def _drop(tree: exp.Drop, rewriter: QueryRewriter) -> list[str]:
    kind = str(tree.args.get("kind") or "").upper()
    exists = "IF EXISTS " if tree.args.get("exists") else ""
    items = tree.args.get("tables") or [tree.this]
    if kind == "INDEX":
        cluster = tree.args.get("cluster")
        name = items[0].name
        if cluster is not None:
            name = TableConverter(rewriter).index_name(table_name(cluster), name)
        return [f"DROP INDEX {exists}{quote_name(rewriter.name(name))}"]
    if kind in {"TABLE", "VIEW"}:
        names = ", ".join(quote_name(rewriter.name(item.name)) for item in items)
        return [f"DROP {kind} {exists}{names}"]
    rewriter.note("STATEMENT_UNSUPPORTED", _kind(tree))
    return []


def _comment(lines: list[str]) -> str:
    kept = []
    for line in lines:
        text = line.strip()
        if not text or text.upper().startswith("DELIMITER"):
            continue
        kept.append("--" + text[1:] if text.startswith("#") else text)
    comment = "\n".join(kept)
    # Only whole comments are copied, so that text can never turn into a statement.
    only_comments = re.fullmatch(
        r"(?:\s*(?:--[^\n]*(?:\n|$)|/\*(?:(?!\*/|/\*).)*\*/))*\s*", comment, re.DOTALL
    )
    return comment if only_comments else ""


def join_script(statements: list[dict[str, Any]]) -> str:
    """The PostgreSQL script for statements in their JSON form."""
    parts = []
    for statement in statements:
        if statement["comment"]:
            parts.append(statement["comment"])
        parts.extend(f"{sql};" for sql in statement["target"])
    return "\n\n".join(parts) + "\n" if parts else ""
