"""Draft the four design documents from one scan."""

import posixpath
from collections import defaultdict
from collections.abc import Callable

from legacylens.evidence.claims import Evidence, LocatedFact
from legacylens.evidence.repository import ScanEvidence
from legacylens.generation.drafting import Draft, Drafter
from legacylens.generation.model import ModelProvider

MAX_COMPONENTS = 20
# Order in which a table's facts are listed.
TABLE_FACTS = ("table", "column", "foreign_key", "index")

Generator = Callable[[ScanEvidence, ModelProvider, Callable[[], None]], Draft]


def draft_module_catalog(
    scan: ScanEvidence, model: ModelProvider, check_cancelled: Callable[[], None] = lambda: None
) -> Draft:
    """モジュール一覧: every module, what it is for, and what it defines."""
    drafter = Drafter(scan, model, check_cancelled)
    for module in _facts(scan, "module"):
        name = module.fact.qualified_name
        section = drafter.section(name, module.path, "module")
        task = "Describe what this module is responsible for."
        drafter.describe(section, task, f"Module {name}", drafter.evidence[module.path])
        for located in drafter.facts[module.path]:
            if located.fact.kind not in {"module", "column", "index", "foreign_key"}:
                drafter.state(section, located)
    return drafter.finish()


def draft_api_list(
    scan: ScanEvidence, model: ModelProvider, check_cancelled: Callable[[], None] = lambda: None
) -> Draft:
    """API一覧: every detected endpoint with its handler."""
    drafter = Drafter(scan, model, check_cancelled)
    handlers = {
        located.fact.qualified_name: located
        for kind in ("function", "method")
        for located in _facts(scan, kind)
    }
    for route in sorted(
        _facts(scan, "route"),
        key=lambda item: (str(item.fact.attributes["path"]), str(item.fact.attributes["method"])),
    ):
        section = drafter.section(route.fact.name, route.path, "route")
        drafter.state(section, route)
        shown = handlers.get(str(route.fact.attributes["handler"]), route)
        evidence = [
            item
            for item in drafter.evidence[shown.path]
            if item.start_line == shown.fact.start_line and item.end_line <= shown.fact.end_line
        ]
        drafter.describe(
            section,
            "Describe what this HTTP endpoint does when it is called.",
            f"Endpoint {route.fact.name}",
            evidence[-1:] or drafter.narrowest(route.path, route.fact.start_line),
        )
    return drafter.finish()


def draft_table_definitions(
    scan: ScanEvidence, model: ModelProvider, check_cancelled: Callable[[], None] = lambda: None
) -> Draft:
    """テーブル定義書: columns, keys, indexes and the scripts that use each table."""
    drafter = Drafter(scan, model, check_cancelled)
    tables = _facts(scan, "table")
    names = [table.fact.name for table in tables]
    access: dict[str, list[LocatedFact]] = defaultdict(list)
    for located in _facts(scan, "table_access"):
        access[located.fact.name].append(located)
    for table in tables:
        name = table.fact.name
        # The same table can be defined in several scripts, for example one for each database.
        key = name if names.count(name) == 1 else f"{name} ({table.path})"
        section = drafter.section(key, table.path, "table")
        drafter.describe(
            section,
            "Describe what this database table stores.",
            f"Table {name}",
            drafter.narrowest(table.path, table.fact.start_line),
        )
        own = [
            located
            for located in drafter.facts[table.path]
            if located.fact.kind in TABLE_FACTS and located.fact.attributes["table"] == name
        ]
        own.sort(key=lambda item: (TABLE_FACTS.index(item.fact.kind), item.fact.start_line))
        for located in [*own, *access[name]]:
            drafter.state(section, located)
    return drafter.finish()


def draft_system_overview(
    scan: ScanEvidence, model: ModelProvider, check_cancelled: Callable[[], None] = lambda: None
) -> Draft:
    """システム概要書: purpose, structure, external libraries and data."""
    drafter = Drafter(scan, model, check_cancelled)
    drafter.draft.body["statistics"] = {
        key: scan.summary[key]
        for key in ("files_total", "files_analyzable", "files_parsed", "files_by_language")
    } | {"facts_by_kind": scan.summary["facts_by_kind"]}

    overview = drafter.section("overview", "", "topic")
    drafter.describe(
        overview,
        "Describe what this software system does.",
        "The whole system",
        _system_evidence(drafter),
    )

    components = _components(scan)
    for (folder, _), paths in components[:MAX_COMPONENTS]:
        section = drafter.section(folder or ".", folder, "component")
        section["files"] = len(paths)
        drafter.describe(
            section,
            "Describe what this part of the system is responsible for.",
            f"Folder {folder or '(top level)'}",
            _spread(drafter, paths),
        )
    drafter.draft.body["components_omitted"] = max(0, len(components) - MAX_COMPONENTS)

    for topic, kinds in (("dependencies", ("dependency",)), ("data", ("table", "view"))):
        found = [located for kind in kinds for located in _facts(scan, kind)]
        section = drafter.section(topic, "", "topic")
        for located in found:
            drafter.state(section, located)
    return drafter.finish()


GENERATORS: dict[str, Generator] = {
    "system_overview": draft_system_overview,
    "module_catalog": draft_module_catalog,
    "api_list": draft_api_list,
    "table_definitions": draft_table_definitions,
}


def _facts(scan: ScanEvidence, kind: str) -> list[LocatedFact]:
    return [located for located in scan.facts if located.fact.kind == kind]


def _is_test(path: str) -> bool:
    return any(part in {"test", "tests", "__tests__"} for part in path.lower().split("/")[:-1])


def _system_evidence(drafter: Drafter) -> list[Evidence]:
    """The README if there is one, then the files that declare the most endpoints."""
    readme = [
        item
        for path, items in drafter.evidence.items()
        if path.lower() in {"readme.md", "readme.txt"}
        for item in items[:2]
    ]
    routes = {
        path: sum(located.fact.kind == "route" for located in facts)
        for path, facts in drafter.facts.items()
        if not _is_test(path)
    }
    entry_points = sorted((path for path in routes if routes[path]), key=lambda p: (-routes[p], p))
    return readme + [e for path in entry_points[:4] for e in drafter.evidence[path][:1]]


def _components(scan: ScanEvidence) -> list[tuple[tuple[str, str], list[str]]]:
    """Group files by the first folder level where files of the same kind differ."""
    by_type: dict[str, list[str]] = defaultdict(list)
    for module in _facts(scan, "module"):
        if not _is_test(module.path):
            by_type[posixpath.splitext(module.path)[1].replace("x", "")].append(module.path)
    groups: dict[tuple[str, str], list[str]] = defaultdict(list)
    for suffix, paths in by_type.items():
        folders = [posixpath.dirname(path) for path in paths]
        # commonpath fails on an empty list only, and every group has at least one file.
        common = posixpath.commonpath(folders)
        for path, folder in zip(paths, folders, strict=True):
            rest = folder[len(common) :].strip("/").split("/")[0]
            groups[(posixpath.join(common, rest) if rest else common, suffix)].append(path)
    return sorted(groups.items(), key=lambda item: item[0])


def _spread(drafter: Drafter, paths: list[str]) -> list[Evidence]:
    """The beginning of several files, the ones with the most definitions first."""
    ranked = sorted(paths, key=lambda path: (-len(drafter.facts[path]), path))
    return [item for path in ranked for item in drafter.evidence[path][:1]]
