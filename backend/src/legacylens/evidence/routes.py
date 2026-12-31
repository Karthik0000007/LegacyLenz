"""Complete route paths with the prefixes that other files add to their routers.

A handler can declare "/orders" while the main module mounts its router under "/api". Documenting
"/orders" would then be wrong, although the cited line really says so.
"""

from collections import defaultdict
from dataclasses import dataclass, replace

from legacylens.analyzers.facts import Fact, ParseIssue
from legacylens.analyzers.tree import join_path
from legacylens.evidence.scan import FileScan


@dataclass(frozen=True)
class _Mount:
    path: str
    line: int
    router: str
    target: str
    prefix: str | None


@dataclass(frozen=True)
class _Prefix:
    # None means that at least one part of the prefix is computed.
    value: str | None
    mount: _Mount | None


def link_routes(scans: list[FileScan]) -> list[FileScan]:
    mounts: dict[str, list[_Mount]] = defaultdict(list)
    routers = {
        str(fact.attributes["router"])
        for scan in scans
        for fact in scan.facts
        if fact.kind in {"route", "router_mount"} and "router" in fact.attributes
    }
    for scan in scans:
        for fact in scan.facts:
            if fact.kind == "router_mount":
                values = fact.attributes
                prefix = values["prefix"]
                target = _resolve(str(values["target"]), routers)
                mounts[target].append(
                    _Mount(
                        scan.path,
                        fact.start_line,
                        str(values["router"]),
                        target,
                        None if prefix is None else str(prefix),
                    )
                )
    if not mounts:
        return scans

    unknown = [m for target, items in mounts.items() if target not in routers for m in items]
    return [_link(scan, mounts, unknown) for scan in scans]


def _resolve(target: str, routers: set[str]) -> str:
    """A JavaScript default export is imported by module, so its variable name is unknown."""
    if target in routers:
        return target
    inside = [router for router in routers if router.rpartition(".")[0] == target]
    return inside[0] if len(inside) == 1 else target


def _link(scan: FileScan, mounts: dict[str, list[_Mount]], unknown: list[_Mount]) -> FileScan:
    facts: list[Fact] = []
    issues = [
        ParseIssue("ROUTER_NOT_FOUND", f"The router {m.target} was not found.", m.line)
        for m in unknown
        if m.path == scan.path and m.prefix != ""
    ]
    for fact in scan.facts:
        router = fact.attributes.get("router")
        if fact.kind != "route" or not isinstance(router, str) or router not in mounts:
            facts.append(fact)
            continue
        for prefix in _prefixes(router, mounts, ()):
            if prefix.value is None:
                issues.append(
                    ParseIssue("ROUTE_NOT_LITERAL", "A route prefix is computed.", fact.start_line)
                )
            else:
                facts.append(_with_prefix(fact, prefix.value, prefix.mount))
    return replace(scan, facts=facts).with_issues(issues)


def _prefixes(router: str, mounts: dict[str, list[_Mount]], seen: tuple[str, ...]) -> list[_Prefix]:
    if router in seen or router not in mounts:
        return [_Prefix("", None)]
    result = []
    for mount in mounts[router]:
        for outer in _prefixes(mount.router, mounts, (*seen, router)):
            known = outer.value is not None and mount.prefix is not None
            value = f"{outer.value}{mount.prefix}" if known else None
            result.append(_Prefix(value, mount if mount.prefix else outer.mount))
    return result


def _with_prefix(fact: Fact, prefix: str, mount: _Mount | None) -> Fact:
    if not prefix or mount is None:
        return fact
    path = str(fact.attributes["path"])
    path = prefix + path if path.startswith("/") else join_path(prefix, path)
    if fact.attributes["framework"] == "express":
        path = join_path(prefix, str(fact.attributes["path"]))
    label = f"{fact.attributes['method']} {path}"
    return replace(
        fact,
        name=label,
        qualified_name=label,
        attributes={
            **fact.attributes,
            "path": path,
            "mount_path": mount.path,
            "mount_line": mount.line,
        },
    )
