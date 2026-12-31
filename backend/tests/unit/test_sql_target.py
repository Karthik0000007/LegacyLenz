"""The allow-list for PostgreSQL statements, and text that must not become SQL."""

import pytest

from legacylens.migration.catalog import build_catalog
from legacylens.migration.convert import convert_script, join_script
from legacylens.migration.dates import to_char_format
from legacylens.migration.target import check_target, quote_name

TOUCH = (
    "CREATE FUNCTION t_touch() RETURNS trigger LANGUAGE plpgsql AS "
    "$$ BEGIN NEW.a := CURRENT_TIMESTAMP; RETURN NEW; END $$"
)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT count(*) FROM orders",
        "INSERT INTO t (a) VALUES (1) ON CONFLICT (a) DO NOTHING",
        "CREATE TABLE t (a integer)",
        "CREATE TABLE t AS SELECT 1 AS a",
        TOUCH,
    ],
)
def test_ordinary_statements_are_allowed(sql: str) -> None:
    assert check_target(sql) == []


@pytest.mark.parametrize(
    ("sql", "rule"),
    [
        ("COPY t TO PROGRAM 'id'", "TARGET_NOT_ALLOWED"),
        ("COPY t FROM '/etc/passwd'", "TARGET_NOT_ALLOWED"),
        ("CREATE EXTENSION dblink", "TARGET_NOT_ALLOWED"),
        ("DO $$ BEGIN END $$", "TARGET_NOT_ALLOWED"),
        ("SET ROLE admin", "TARGET_NOT_ALLOWED"),
        ("ALTER SYSTEM SET fsync = off", "TARGET_NOT_ALLOWED"),
        ("SELECT * FROM pg_shadow", "TARGET_NOT_ALLOWED"),
        ("SELECT * FROM information_schema.tables", "TARGET_NOT_ALLOWED"),
        ("SELECT 1 INTO x", "TARGET_NOT_ALLOWED"),
        ("SELECT pg_read_file('/etc/passwd')", "FUNCTION_UNSUPPORTED"),
        ("SELECT pg_sleep(60)", "FUNCTION_UNSUPPORTED"),
        ("SELECT a FROM (SELECT lo_import('/x') AS a) s", "FUNCTION_UNSUPPORTED"),
        ("SELECT evil.now()", "FUNCTION_UNSUPPORTED"),
        ("SELECT CAST(a AS regclass) FROM t", "TYPE_UNSUPPORTED"),
        ("SELECT 1; DROP TABLE t", "TARGET_REJECTED"),
        ("SELEC 1", "TARGET_REJECTED"),
        (TOUCH.replace("RETURN NEW;", "PERFORM pg_sleep(9); RETURN NEW;"), "TARGET_NOT_ALLOWED"),
        ("CREATE FUNCTION f() RETURNS int LANGUAGE sql AS 'SELECT 1'", "TARGET_NOT_ALLOWED"),
    ],
)
def test_everything_else_is_refused(sql: str, rule: str) -> None:
    assert rule in {finding.rule for finding in check_target(sql)}


def test_names_are_quoted_only_when_needed() -> None:
    assert [quote_name(n) for n in ("orders", "user", "2024", 'a"b', "注文")] == [
        "orders",
        '"user"',
        '"2024"',
        '"a""b"',
        '"注文"',
    ]


def test_literal_text_in_a_date_format_is_quoted() -> None:
    assert to_char_format("%Y-%m-%dT%H") == 'YYYY-MM-DD"T"HH24'
    assert to_char_format("%Y年%-m月") == 'YYYY"年"FMMM"月"'
    assert to_char_format("%U") is None


def convert(sql: str) -> tuple[str, list[str]]:
    statements = convert_script(sql, build_catalog([("a.sql", sql)]))
    script = join_script([{"comment": s.comment, "target": s.target} for s in statements])
    return script, [f.rule for s in statements for f in s.findings]


def test_comments_are_kept_in_postgres_syntax() -> None:
    script, _ = convert("# 顧客\nSELECT 1;\n-- next\nSELECT 2;")
    assert script == "-- 顧客\n\nSELECT\n  1;\n\n-- next\n\nSELECT\n  2;\n"


def test_a_table_comment_cannot_break_out_of_its_quotes() -> None:
    script, _ = convert("CREATE TABLE t (a INT COMMENT 'x''; DROP TABLE t; --')")
    assert "IS 'x''; DROP TABLE t; --'" in script


def test_blocked_statements_have_no_target() -> None:
    sql = "SELECT 1; REPLACE INTO t VALUES (1); SELECT 2"
    statements = convert_script(sql, build_catalog([]))
    assert [(s.mode, bool(s.target)) for s in statements] == [
        ("DETERMINISTIC", True),
        ("MANUAL_REQUIRED", False),
        ("DETERMINISTIC", True),
    ]


def test_index_names_used_twice_get_the_table_name() -> None:
    sql = "CREATE TABLE a (x INT, KEY i (x)); CREATE TABLE b (x INT, KEY i (x));"
    script, rules = convert(sql)
    assert "INDEX a_i ON a" in script
    assert "INDEX b_i ON b" in script
    assert rules.count("INDEX_RENAMED") == 2


def test_an_unexpected_statement_is_work_for_an_engineer() -> None:
    _, rules = convert("GRANT ALL ON shop.* TO 'x'@'%'")
    assert rules == ["PARSER_UNSUPPORTED"]
