"""Check PostgreSQL statements with PostgreSQL's own parser, and allow only known features.

The parser accepts any function or type name, so a leftover MySQL function would look valid.
Everything outside these lists is therefore refused. The sandbox applies the same check again.
"""

import re

import pglast
from pglast import ast
from pglast.keywords import RESERVED_KEYWORDS, TYPE_FUNC_NAME_KEYWORDS
from pglast.visitors import Visitor

from legacylens.migration.rules import Finding

MAX_NAME_BYTES = 63
_PLAIN = re.compile(r"[a-z_][a-z0-9_]*")
_QUOTED_KEYWORDS = frozenset(RESERVED_KEYWORDS) | frozenset(TYPE_FUNC_NAME_KEYWORDS)

_FUNCTION_NAMES = """
    count sum avg min max string_agg array_agg bool_and bool_or bit_and bit_or every
    stddev stddev_pop stddev_samp variance var_pop var_samp jsonb_agg jsonb_object_agg
    row_number rank dense_rank percent_rank cume_dist ntile lag lead first_value last_value
    nth_value
    abs ceil ceiling floor round trunc mod div power sqrt cbrt exp ln log sign random pi
    sin cos tan cot asin acos atan atan2 degrees radians width_bucket
    length char_length character_length octet_length bit_length lower upper initcap
    btrim ltrim rtrim lpad rpad left right substring substr position strpos overlay
    replace translate reverse repeat concat concat_ws split_part ascii chr md5 format
    regexp_replace regexp_match regexp_matches regexp_split_to_array starts_with
    to_hex encode decode
    string_to_array array_to_string array_position array_length cardinality unnest
    now clock_timestamp statement_timestamp transaction_timestamp timezone date_part date_trunc
    extract age to_char to_date to_timestamp to_number make_date make_time make_timestamp
    make_timestamptz make_interval
    gen_random_uuid lastval generate_series
    jsonb_extract_path jsonb_extract_path_text jsonb_build_object jsonb_build_array
    jsonb_array_length jsonb_array_elements jsonb_array_elements_text jsonb_typeof jsonb_set
    jsonb_strip_nulls to_jsonb
"""

_TYPE_NAMES = """
    bool int2 int4 int8 smallint integer bigint numeric float4 float8 bpchar varchar text bytea
    bit varbit date time timetz timestamp timestamptz interval json jsonb uuid
"""

FUNCTIONS = frozenset(_FUNCTION_NAMES.split())
TYPES = frozenset(_TYPE_NAMES.split())

_STATEMENTS = (
    ast.SelectStmt,
    ast.InsertStmt,
    ast.UpdateStmt,
    ast.DeleteStmt,
    ast.CreateStmt,
    ast.CreateTableAsStmt,
    ast.IndexStmt,
    ast.ViewStmt,
    ast.AlterTableStmt,
    ast.RenameStmt,
    ast.DropStmt,
    ast.TruncateStmt,
    ast.CommentStmt,
    ast.TransactionStmt,
    ast.CreateTrigStmt,
)

# The only function the converter creates. Its body cannot contain anything else.
_TOUCH_FUNCTION = re.compile(
    r'CREATE FUNCTION (?:"[^"]+"|\w+)\(\) RETURNS trigger LANGUAGE plpgsql AS \$\$ BEGIN '
    r'NEW\.(?:"[^"]+"|\w+) := CURRENT_TIMESTAMP; RETURN NEW; END \$\$'
)


def quote_name(name: str) -> str:
    """Write a name so that quoted and unquoted use of it mean the same thing."""
    if _PLAIN.fullmatch(name) and name not in _QUOTED_KEYWORDS:
        return name
    return '"' + name.replace('"', '""') + '"'


def needs_quotes(name: str) -> bool:
    return quote_name(name) != name


def check_target(sql: str) -> list[Finding]:
    """Findings for one PostgreSQL statement. An empty list means that it may be executed."""
    try:
        statements = pglast.parse_sql(sql)
    except (pglast.parser.ParseError, RecursionError, ValueError):
        return [Finding("TARGET_REJECTED")]
    if len(statements) != 1:
        return [Finding("TARGET_REJECTED")]
    statement = statements[0].stmt
    if isinstance(statement, ast.CreateFunctionStmt):
        return [] if _TOUCH_FUNCTION.fullmatch(sql) else [_not_allowed(statement)]
    if not isinstance(statement, _STATEMENTS):
        return [_not_allowed(statement)]
    checker = _Checker()
    try:
        checker(statements)
    except RecursionError:
        return [Finding("TARGET_REJECTED")]
    return list(dict.fromkeys(checker.findings))


def _not_allowed(node: object) -> Finding:
    return Finding("TARGET_NOT_ALLOWED", type(node).__name__.removesuffix("Stmt"))


class _Checker(Visitor):
    def __init__(self) -> None:
        super().__init__()
        self.findings: list[Finding] = []

    def visit_FuncCall(self, _: object, node: ast.FuncCall) -> None:
        names = [part.sval for part in node.funcname or ()]
        if names[-1] not in FUNCTIONS or names[:-1] not in ([], ["pg_catalog"]):
            self.findings.append(Finding("FUNCTION_UNSUPPORTED", ".".join(names).upper()))

    def visit_TypeName(self, _: object, node: ast.TypeName) -> None:
        names = [part.sval for part in node.names or ()]
        if names and (names[-1] not in TYPES or names[:-1] not in ([], ["pg_catalog"])):
            self.findings.append(Finding("TYPE_UNSUPPORTED", names[-1].upper()))

    def visit_RangeVar(self, _: object, node: ast.RangeVar) -> None:
        name = str(node.schemaname or "") or str(node.relname or "")
        if name.startswith("pg_") or name == "information_schema":
            self.findings.append(Finding("TARGET_NOT_ALLOWED", name))

    def visit_SelectStmt(self, _: object, node: ast.SelectStmt) -> None:
        if node.intoClause is not None:
            self.findings.append(Finding("TARGET_NOT_ALLOWED", "SELECT INTO"))
