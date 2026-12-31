"""What the scripts of one migration say about their tables.

Several conversions depend on the schema: ON CONFLICT needs the unique key, and a loose GROUP BY is
only valid when the primary key is grouped. The catalog also drives the synthetic test data.
"""

from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from typing import Any

from sqlglot import exp

from legacylens.analyzers.sql import parse_statement
from legacylens.analyzers.sql_statements import split_statements

T = exp.DataType.Type
TEXT_TYPES = {T.CHAR, T.VARCHAR, T.NCHAR, T.NVARCHAR, T.TEXT, T.TINYTEXT, T.MEDIUMTEXT, T.LONGTEXT}


@dataclass
class Column:
    name: str
    # The MySQL type in lower case, such as "varchar" or "uint".
    type: str
    parameters: list[int] = field(default_factory=list)
    values: list[str] = field(default_factory=list)
    nullable: bool = True
    auto_increment: bool = False
    generated: bool = False
    # The database fills in the current time, so two runs never give the same value.
    automatic_time: bool = False

    @property
    def is_text(self) -> bool:
        return self.type in {item.value.lower() for item in TEXT_TYPES}

    @property
    def is_enum(self) -> bool:
        return self.type == "enum"


@dataclass
class ForeignKey:
    columns: list[str]
    table: str
    target_columns: list[str]


@dataclass
class Table:
    name: str
    path: str
    columns: dict[str, Column] = field(default_factory=dict)
    primary_key: list[str] = field(default_factory=list)
    unique_keys: list[list[str]] = field(default_factory=list)
    foreign_keys: list[ForeignKey] = field(default_factory=list)

    @property
    def keys(self) -> list[list[str]]:
        return [key for key in [self.primary_key, *self.unique_keys] if key]


@dataclass
class Catalog:
    """Names are in lower case, because that is how they are written in PostgreSQL."""

    tables: dict[str, Table] = field(default_factory=dict)
    # Index names that several tables use. PostgreSQL needs them to be different.
    shared_index_names: list[str] = field(default_factory=list)

    def table(self, node: exp.Expr | None) -> Table | None:
        return self.tables.get(table_name(node)) if node is not None else None

    def to_json(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> "Catalog":
        tables = {}
        for name, item in data["tables"].items():
            values = dict(item)
            values["columns"] = {key: Column(**value) for key, value in item["columns"].items()}
            values["foreign_keys"] = [ForeignKey(**value) for value in item["foreign_keys"]]
            tables[name] = Table(**values)
        return cls(tables, data["shared_index_names"])


def table_name(node: exp.Expr) -> str:
    table = node if isinstance(node, exp.Table) else node.find(exp.Table)
    return table.name.lower() if table is not None else node.name.lower()


def key_columns(nodes: Iterable[exp.Expr]) -> list[str]:
    """The column names of a key, without sort order or prefix length."""
    names = []
    for node in nodes:
        column = node.find(exp.Column, exp.Identifier)
        names.append((column.name if column is not None else node.name).lower())
    return names


def constraint_kinds(column: exp.ColumnDef) -> dict[type[exp.Expr], exp.Expr]:
    return {type(item.kind): item.kind for item in column.constraints}


def build_catalog(scripts: Iterable[tuple[str, str]]) -> Catalog:
    catalog = Catalog()
    index_owners: dict[str, set[str]] = {}
    for path, text in scripts:
        for statement in split_statements(text):
            tree = parse_statement(statement.text, "mysql")
            if isinstance(tree, exp.Create):
                _read_create(catalog, index_owners, tree, path)
            elif isinstance(tree, exp.Alter):
                _read_alter(catalog, index_owners, tree)
    catalog.shared_index_names = sorted(
        name for name, owners in index_owners.items() if len(owners) > 1 or name in catalog.tables
    )
    return catalog


def _read_create(
    catalog: Catalog, index_owners: dict[str, set[str]], tree: exp.Create, path: str
) -> None:
    kind = str(tree.args.get("kind") or "").upper()
    if kind == "INDEX" and isinstance(tree.this, exp.Index):
        owner = tree.this.args.get("table")
        if owner is not None:
            index_owners.setdefault(tree.this.name.lower(), set()).add(table_name(owner))
    if kind != "TABLE" or not isinstance(tree.this, exp.Schema):
        return
    table = Table(table_name(tree.this), path)
    for part in tree.this.expressions:
        if isinstance(part, exp.ColumnDef):
            _read_column(table, part)
        else:
            _read_key(table, index_owners, part)
    for name in table.primary_key:
        if name in table.columns:
            table.columns[name].nullable = False
    catalog.tables[table.name] = table


def _read_alter(catalog: Catalog, index_owners: dict[str, set[str]], tree: exp.Alter) -> None:
    table = catalog.table(tree.this)
    if table is None:
        return
    for action in tree.args.get("actions") or []:
        if isinstance(action, exp.AddConstraint):
            for part in action.expressions:
                _read_key(table, index_owners, part)
        elif isinstance(action, exp.ColumnDef):
            _read_column(table, action)
        elif isinstance(action, exp.ModifyColumn):
            renamed = action.args.get("rename_from")
            if renamed is not None:
                table.columns.pop(renamed.name.lower(), None)
            _read_column(table, action.this)


def _read_column(table: Table, node: exp.ColumnDef) -> None:
    kinds = constraint_kinds(node)
    data_type = node.args.get("kind")
    items = data_type.expressions if isinstance(data_type, exp.DataType) else []
    numbers = [item.name for item in items if isinstance(item, exp.DataTypeParam)]
    default = kinds.get(exp.DefaultColumnConstraint)
    not_null = kinds.get(exp.NotNullColumnConstraint)
    name = node.name.lower()
    table.columns[name] = Column(
        name=name,
        type=data_type.this.value.lower() if isinstance(data_type, exp.DataType) else "",
        parameters=[int(number) for number in numbers if number.isdigit()],
        values=[item.name for item in items if isinstance(item, exp.Literal)],
        nullable=not_null is None or bool(not_null.args.get("allow_null")),
        auto_increment=exp.AutoIncrementColumnConstraint in kinds,
        generated=exp.ComputedColumnConstraint in kinds,
        automatic_time=exp.OnUpdateColumnConstraint in kinds
        or (default is not None and default.find(exp.CurrentTimestamp) is not None),
    )
    if exp.PrimaryKeyColumnConstraint in kinds:
        table.primary_key = [name]
        table.columns[name].nullable = False
    if exp.UniqueColumnConstraint in kinds:
        table.unique_keys.append([name])


def _read_key(table: Table, index_owners: dict[str, set[str]], part: exp.Expr) -> None:
    if isinstance(part, exp.Constraint):
        for item in part.expressions:
            _read_key(table, index_owners, item)
        if any(isinstance(item, exp.UniqueColumnConstraint) for item in part.expressions):
            index_owners.setdefault(part.name.lower(), set()).add(table.name)
    elif isinstance(part, exp.PrimaryKey):
        table.primary_key = key_columns(part.expressions)
    elif isinstance(part, exp.UniqueColumnConstraint) and isinstance(part.this, exp.Schema):
        table.unique_keys.append(key_columns(part.this.expressions))
        if part.this.this is not None:
            index_owners.setdefault(part.this.this.name.lower(), set()).add(table.name)
    elif isinstance(part, exp.IndexColumnConstraint):
        index_owners.setdefault(part.name.lower(), set()).add(table.name)
    elif isinstance(part, exp.ForeignKey):
        reference = part.args.get("reference")
        if reference is not None:
            schema = reference.this
            table.foreign_keys.append(
                ForeignKey(
                    key_columns(part.expressions),
                    table_name(schema),
                    key_columns(schema.expressions) if isinstance(schema, exp.Schema) else [],
                )
            )
