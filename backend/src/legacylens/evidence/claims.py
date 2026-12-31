"""Decide how far a generated claim is supported. The model never decides this.

supported            a structured assertion matches a parsed fact inside the cited lines
partially_supported  free text whose citations are valid, but whose meaning needs a reviewer
unverified           everything else

A supported claim is always worded by `render_assertion`, never by the model. Otherwise a
true assertion could carry a false sentence.
"""

import hashlib
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Annotated, Literal, get_args

from pydantic import BaseModel, ConfigDict, Field

from legacylens.analyzers.facts import Fact

SupportStatus = Literal["supported", "partially_supported", "unverified"]
Language = Literal["en", "ja"]


class _Assertion(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


SymbolKind = Literal[
    "module",
    "class",
    "interface",
    "enum",
    "record",
    "annotation",
    "type",
    "function",
    "method",
    "constructor",
    "view",
]


class SymbolDefined(_Assertion):
    type: Literal["symbol_defined"] = "symbol_defined"
    kind: SymbolKind
    qualified_name: str


class RouteExists(_Assertion):
    type: Literal["route_exists"] = "route_exists"
    method: str
    path: str
    handler: str


class ModuleImports(_Assertion):
    type: Literal["module_imports"] = "module_imports"
    source: str
    target: str


class DependencyDeclared(_Assertion):
    type: Literal["dependency_declared"] = "dependency_declared"
    manifest: str
    name: str
    version: str | None
    scope: str


class TableDefined(_Assertion):
    type: Literal["table_defined"] = "table_defined"
    table: str
    comment: str | None


class ColumnExists(_Assertion):
    type: Literal["column_exists"] = "column_exists"
    table: str
    column: str
    data_type: str
    nullable: bool
    primary_key: bool
    auto_increment: bool
    default: str | None
    comment: str | None


class IndexExists(_Assertion):
    type: Literal["index_exists"] = "index_exists"
    table: str
    name: str
    columns: list[str]
    unique: bool


class ForeignKeyExists(_Assertion):
    type: Literal["foreign_key_exists"] = "foreign_key_exists"
    table: str
    columns: list[str]
    target_table: str
    target_columns: list[str]


class TableAccessed(_Assertion):
    type: Literal["table_accessed"] = "table_accessed"
    source: str
    table: str
    access: Literal["reads", "writes"]


Assertion = Annotated[
    SymbolDefined
    | RouteExists
    | ModuleImports
    | DependencyDeclared
    | TableDefined
    | ColumnExists
    | IndexExists
    | ForeignKeyExists
    | TableAccessed,
    Field(discriminator="type"),
]

SYMBOL_KINDS: frozenset[str] = frozenset(get_args(SymbolKind))
# Every other fact kind is described by one assertion type with the same field names.
ASSERTIONS: dict[str, type[BaseModel]] = {
    "route": RouteExists,
    "import": ModuleImports,
    "dependency": DependencyDeclared,
    "table": TableDefined,
    "column": ColumnExists,
    "index": IndexExists,
    "foreign_key": ForeignKeyExists,
    "table_access": TableAccessed,
}
_FACT_KINDS = {model: kind for kind, model in ASSERTIONS.items()}


def assertion_for(fact: Fact) -> Assertion | None:
    """The statement that a fact proves, or None for facts that are not documented."""
    if fact.kind in SYMBOL_KINDS:
        return SymbolDefined(kind=fact.kind, qualified_name=fact.qualified_name)  # type: ignore[arg-type]
    model = ASSERTIONS.get(fact.kind)
    if model is None:
        return None
    fields = model.model_fields.keys() - {"type"}
    values = {name: value for name, value in fact.attributes.items() if name in fields}
    return model.model_validate(values)  # type: ignore[return-value]


@dataclass(frozen=True)
class Evidence:
    id: str
    scan_run_id: str
    path: str
    start_line: int
    end_line: int
    content_hash: str
    chunk_type: str = "text"
    language: str | None = None

    @property
    def location(self) -> str:
        return f"{self.path}:{self.start_line}-{self.end_line}"


@dataclass(frozen=True)
class LocatedFact:
    path: str
    fact: Fact


@dataclass(frozen=True)
class Support:
    status: SupportStatus
    reason: str
    evidence_ids: list[str]


def snippet(source: str, start_line: int, end_line: int) -> str | None:
    """Return the inclusive line range, or None when it does not exist in the file."""
    lines = source.split("\n")
    if start_line < 1 or end_line < start_line or end_line > len(lines):
        return None
    return "\n".join(lines[start_line - 1 : end_line])


def content_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class ClaimChecker:
    """Checks claims against one scan of one immutable snapshot."""

    def __init__(
        self,
        scan_run_id: str,
        evidence: Mapping[str, Evidence],
        facts: Iterable[LocatedFact],
        read_source: Callable[[str], str | None],
    ) -> None:
        self._scan_run_id = scan_run_id
        self._evidence = evidence
        # Grouped by name, so that checking stays fast in a large repository.
        self._facts: dict[str, list[LocatedFact]] = defaultdict(list)
        for located in facts:
            self._facts[_subject(located.fact)].append(located)
        self._read_source = read_source

    def check(self, evidence_ids: list[str], assertion: Assertion | None) -> Support:
        cited = list(dict.fromkeys(evidence_ids))
        if not cited:
            return Support("unverified", "NO_EVIDENCE", [])
        resolved: list[Evidence] = []
        for evidence_id in cited:
            item = self._evidence.get(evidence_id)
            # Evidence from another scan is reported exactly like evidence that never existed.
            if item is None or item.scan_run_id != self._scan_run_id:
                return Support("unverified", "EVIDENCE_NOT_FOUND", [])
            if not self._is_current(item):
                return Support("unverified", "EVIDENCE_STALE", [])
            resolved.append(item)

        if assertion is None:
            return Support("partially_supported", "NEEDS_REVIEWER_JUDGEMENT", cited)

        candidates = self._facts.get(_asserted_subject(assertion), [])
        matches = [located for located in candidates if _matches(assertion, located.fact)]
        if not matches:
            return Support("unverified", "FACT_NOT_FOUND", [])
        covering = [e.id for e in resolved if any(_covers(e, match) for match in matches)]
        if not any(_shows_declaration(e, match) for e in resolved for match in matches):
            return Support("unverified", "EVIDENCE_DOES_NOT_SHOW_FACT", [])
        return Support("supported", "FACT_MATCHED", covering)

    def _is_current(self, item: Evidence) -> bool:
        source = self._read_source(item.path)
        text = None if source is None else snippet(source, item.start_line, item.end_line)
        return text is not None and content_hash(text) == item.content_hash


def _covers(evidence: Evidence, located: LocatedFact) -> bool:
    """A route can also cite the line that mounts its router and so completes its path."""
    mount = (located.fact.attributes.get("mount_path"), located.fact.attributes.get("mount_line"))
    return _shows_declaration(evidence, located) or (
        mount[0] == evidence.path
        and isinstance(mount[1], int)
        and evidence.start_line <= mount[1] <= evidence.end_line
    )


def _shows_declaration(evidence: Evidence, located: LocatedFact) -> bool:
    """The cited lines must include the line where the fact is declared."""
    return (
        evidence.path == located.path
        and evidence.start_line <= located.fact.start_line <= evidence.end_line
    )


def _subject(fact: Fact) -> str:
    return fact.qualified_name if fact.kind in SYMBOL_KINDS else _key(fact.attributes)


def _asserted_subject(assertion: Assertion) -> str:
    if isinstance(assertion, SymbolDefined):
        return assertion.qualified_name
    return _key(assertion.model_dump())


def _key(attributes: Mapping[str, object]) -> str:
    for name in ("handler", "manifest", "source", "table"):
        if name in attributes:
            return f"{name}:{attributes[name]}"
    return ""


def _matches(assertion: Assertion, fact: Fact) -> bool:
    if isinstance(assertion, SymbolDefined):
        return fact.kind == assertion.kind and fact.qualified_name == assertion.qualified_name
    expected = assertion.model_dump(exclude={"type"})
    return fact.kind == _FACT_KINDS[type(assertion)] and expected.items() <= fact.attributes.items()


KIND_JA: dict[str, str] = {
    "module": "モジュール",
    "class": "クラス",
    "interface": "インターフェース",
    "enum": "列挙型",
    "record": "レコード",
    "annotation": "アノテーション",
    "type": "型",
    "function": "関数",
    "method": "メソッド",
    "constructor": "コンストラクタ",
    "view": "ビュー",
}


def render_assertion(assertion: Assertion, language: Language) -> str:
    return _render_ja(assertion) if language == "ja" else _render_en(assertion)


def _render_en(assertion: Assertion) -> str:
    match assertion:
        case SymbolDefined(kind=kind, qualified_name=name):
            return f"Defines {kind} {name}."
        case RouteExists(method=method, path=path, handler=handler):
            return f"{method} {path} is handled by {handler}."
        case ModuleImports(source=source, target=target):
            return f"{source} imports {target}."
        case DependencyDeclared(manifest=manifest, name=name, version=version, scope=scope):
            return f"{manifest} declares {name} {version or '(no version)'} ({scope})."
        case TableDefined(table=table, comment=comment):
            return f"Defines table {table}{f' ({comment})' if comment else ''}."
        case ColumnExists() as column:
            parts = [column.data_type, "nullable" if column.nullable else "not null"]
            parts += ["primary key"] if column.primary_key else []
            parts += ["auto increment"] if column.auto_increment else []
            parts += [f"default {column.default}"] if column.default is not None else []
            parts += [f"comment: {column.comment}"] if column.comment else []
            return f"Table {column.table} has column {column.column}: {', '.join(parts)}."
        case IndexExists(table=table, name=name, columns=columns, unique=unique):
            index = "unique index" if unique else "index"
            return f"Table {table} has {index} {name} on ({', '.join(columns)})."
        case ForeignKeyExists() as key:
            target = f"{key.target_table}({', '.join(key.target_columns)})"
            return f"{key.table}({', '.join(key.columns)}) references {target}."
        case TableAccessed(source=source, table=table, access=access):
            return f"{source} {access} table {table}."


def _render_ja(assertion: Assertion) -> str:
    match assertion:
        case SymbolDefined(kind=kind, qualified_name=name):
            return f"{KIND_JA[kind]}「{name}」が定義されている。"
        case RouteExists(method=method, path=path, handler=handler):
            return f"「{method} {path}」は「{handler}」が処理する。"
        case ModuleImports(source=source, target=target):
            return f"「{source}」は「{target}」をインポートする。"
        case DependencyDeclared(manifest=manifest, name=name, version=version, scope=scope):
            return f"「{manifest}」は「{name}」{version or '（版指定なし）'}に依存する（{scope}）。"
        case TableDefined(table=table, comment=comment):
            return f"テーブル「{table}」{f'（{comment}）' if comment else ''}が定義されている。"
        case ColumnExists() as column:
            parts = [column.data_type, "NULL可" if column.nullable else "NULL不可"]
            parts += ["主キー"] if column.primary_key else []
            parts += ["自動採番"] if column.auto_increment else []
            parts += [f"既定値 {column.default}"] if column.default is not None else []
            parts += [f"コメント「{column.comment}」"] if column.comment else []
            details = "、".join(parts)
            return f"テーブル「{column.table}」に列「{column.column}」がある（{details}）。"
        case IndexExists(table=table, name=name, columns=columns, unique=unique):
            index = "一意インデックス" if unique else "インデックス"
            return f"テーブル「{table}」に{index}「{name}」がある（{', '.join(columns)}）。"
        case ForeignKeyExists() as key:
            target = f"{key.target_table}({', '.join(key.target_columns)})"
            return f"「{key.table}({', '.join(key.columns)})」は「{target}」を参照する。"
        case TableAccessed(source=source, table=table, access=access):
            verb = "参照" if access == "reads" else "更新"
            return f"「{source}」はテーブル「{table}」を{verb}する。"
