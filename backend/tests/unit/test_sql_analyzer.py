import pytest

from legacylens.analyzers.facts import Fact, ParseResult
from legacylens.analyzers.sql import analyze_sql
from legacylens.analyzers.sql_statements import SqlDialect, split_statements

SCHEMA = """-- Orders
CREATE TABLE `orders` (
  id INT UNSIGNED NOT NULL AUTO_INCREMENT,
  customer_id INT NOT NULL COMMENT '顧客ID',
  status ENUM('NEW','PAID') NOT NULL DEFAULT 'NEW',
  note TEXT,
  code CHAR(8) UNIQUE,
  PRIMARY KEY (id),
  KEY idx_status (status, note(10)),
  UNIQUE KEY uk_code (code),
  CONSTRAINT fk_customer FOREIGN KEY (customer_id) REFERENCES customers (id)
) ENGINE=InnoDB COMMENT='受注';
"""


def facts(result: ParseResult, kind: str) -> list[Fact]:
    return [fact for fact in result.facts if fact.kind == kind]


@pytest.mark.parametrize(
    ("dialect", "script", "expected"),
    [
        ("mysql", "SELECT 1; SELECT 2", ["SELECT 1", "SELECT 2"]),
        ("mysql", 'SELECT \';\' , "a;\\"b", `c;d`;', ['SELECT \';\' , "a;\\"b", `c;d`']),
        ("mysql", "-- a;b\n# c;d\n/* e;f */ SELECT 1;", ["SELECT 1"]),
        ("mysql", "SELECT 5--2;", ["SELECT 5--2"]),
        ("mysql", "/*!40101 SET NAMES utf8 */;", ["/*!40101 SET NAMES utf8 */"]),
        (
            "mysql",
            "DELIMITER //\nCREATE TRIGGER t BEGIN a; b; END//\nDELIMITER ;\nSELECT 1;",
            ["CREATE TRIGGER t BEGIN a; b; END", "SELECT 1"],
        ),
        ("postgres", "SELECT 'a\\'; SELECT $x$ ; $x$;", ["SELECT 'a\\'", "SELECT $x$ ; $x$"]),
        ("mysql", " ;; \n", []),
        ("mysql", "SELECT 'open", ["SELECT 'open"]),
    ],
)
def test_split(dialect: SqlDialect, script: str, expected: list[str]) -> None:
    assert [s.text for s in split_statements(script, dialect)] == expected


def test_split_keeps_line_numbers() -> None:
    (first, second) = split_statements("-- note\nSELECT 1\nFROM t;\n\nSELECT 2;")
    assert (first.start_line, first.end_line, second.start_line) == (2, 3, 5)


def test_table_definition() -> None:
    result = analyze_sql("db/schema.sql", SCHEMA)
    assert (result.status, result.issues) == ("parsed", [])
    (table,) = facts(result, "table")
    assert (table.name, table.attributes["comment"]) == ("orders", "受注")
    assert (table.start_line, table.end_line) == (2, 12)
    columns = {f.name: f for f in facts(result, "column")}
    assert columns["id"].start_line == 3
    assert columns["id"].attributes == {
        "table": "orders",
        "column": "id",
        "position": 1,
        "data_type": "INT UNSIGNED",
        "nullable": False,
        "primary_key": True,
        "auto_increment": True,
        "default": None,
        "comment": None,
    }
    assert columns["customer_id"].attributes["comment"] == "顧客ID"
    assert columns["status"].attributes["default"] == "'NEW'"
    assert columns["note"].attributes["nullable"] is True
    indexes = [(f.name, f.attributes["columns"], f.start_line) for f in facts(result, "index")]
    assert indexes == [
        ("(code)", ["code"], 7),
        ("idx_status", ["status", "note"], 9),
        ("uk_code", ["code"], 10),
    ]
    (key,) = facts(result, "foreign_key")
    assert (key.name, key.attributes["target_table"], key.start_line) == (
        "customer_id",
        "customers",
        11,
    )


@pytest.mark.parametrize(
    ("query", "reads", "writes"),
    [
        ("SELECT * FROM a JOIN b ON a.x = b.x", {"a", "b"}, set()),
        ("WITH c AS (SELECT * FROM a) SELECT * FROM c", {"a"}, set()),
        ("INSERT INTO a SELECT * FROM b", {"b"}, {"a"}),
        ("INSERT INTO a (x) VALUES (1)", set(), {"a"}),
        ("REPLACE INTO a (x) SELECT x FROM b", {"b"}, {"a"}),
        ("UPDATE a SET x = (SELECT max(y) FROM b)", {"b"}, {"a"}),
        ("DELETE FROM a WHERE x IN (SELECT x FROM b)", {"b"}, {"a"}),
        ("DELETE o FROM orders o JOIN b ON o.x = b.x", {"b"}, {"orders"}),
        ("CREATE VIEW v AS SELECT * FROM a", {"a"}, set()),
    ],
)
def test_table_access(query: str, reads: set[str], writes: set[str]) -> None:
    result = analyze_sql("q.sql", query)
    found: dict[str, set[str]] = {"reads": set(), "writes": set()}
    for fact in facts(result, "table_access"):
        found[str(fact.attributes["access"])].add(fact.name)
    assert found == {"reads": reads, "writes": writes}


def test_a_broken_statement_does_not_hide_the_others() -> None:
    result = analyze_sql("q.sql", "CREATE TABLE a (id INT);\nLOAD DATA INFILE 'x' INTO TABLE a;")
    assert (result.status, len(facts(result, "table"))) == ("partial", 1)
    assert [(i.code, i.line) for i in result.issues] == [("STATEMENT_NOT_PARSED", 2)]


def test_postgres_scripts_are_recognized() -> None:
    result = analyze_sql("q.sql", "CREATE TABLE a (id INT GENERATED ALWAYS AS IDENTITY, b TEXT[]);")
    assert (result.status, len(facts(result, "column"))) == ("parsed", 2)


def test_unapplied_changes_are_reported() -> None:
    script = """CREATE TABLE a (id INT);
ALTER TABLE a ADD COLUMN b INT;
ALTER TABLE a ADD CONSTRAINT fk FOREIGN KEY (id) REFERENCES b (id);"""
    result = analyze_sql("q.sql", script)
    assert [(i.code, i.line) for i in result.issues] == [("ALTER_NOT_APPLIED", 2)]
    assert len(facts(result, "foreign_key")) == 1
