"""Read declared dependencies from build and package manifests."""

import json
import re
import tomllib
from collections.abc import Callable
from xml.parsers import expat  # nosec B407  # documents with a DTD are rejected below

from legacylens.analyzers.facts import Fact, ParseIssue, ParseResult

_REQUIREMENT = re.compile(r"^\s*([A-Za-z0-9][\w.-]*)\s*(?:\[[^\]]*\])?\s*([^;#]*)")
Dependency = tuple[str, str | None, str, int]


def analyze_requirements(path: str, source: str) -> ParseResult:
    found: list[Dependency] = []
    issues: list[ParseIssue] = []
    for number, line in enumerate(source.splitlines(), start=1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        match = None if line.lstrip().startswith("-") else _REQUIREMENT.match(line)
        if match is None:
            issues.append(ParseIssue("LINE_NOT_READ", "This line was not read.", number))
        else:
            found.append((match[1], match[2].strip() or None, "runtime", number))
    return _result("requirements", path, "pypi", found, issues)


def analyze_pyproject(path: str, source: str) -> ParseResult:
    try:
        data = tomllib.loads(source)
    except (tomllib.TOMLDecodeError, RecursionError):
        return _failed("tomllib")
    project = data.get("project", {})
    groups = {"runtime": project.get("dependencies", [])}
    groups |= project.get("optional-dependencies", {})
    groups |= data.get("dependency-groups", {})
    found: list[Dependency] = []
    for scope, items in groups.items():
        for item in items:
            match = _REQUIREMENT.match(item) if isinstance(item, str) else None
            if match:
                found.append((match[1], match[2].strip() or None, scope, _find(source, item)))
    return _result("tomllib", path, "pypi", found, [])


def analyze_package_json(path: str, source: str) -> ParseResult:
    try:
        data = json.loads(source)
        groups = {
            scope: data.get(key) or {}
            for key, scope in (
                ("dependencies", "runtime"),
                ("devDependencies", "dev"),
                ("peerDependencies", "peer"),
            )
        }
        found: list[Dependency] = [
            (name, str(version), scope, _find(source, f'"{name}"', _section(scope)))
            for scope, items in groups.items()
            for name, version in items.items()
        ]
    except (json.JSONDecodeError, RecursionError, AttributeError):
        return _failed("json")
    return _result("json", path, "npm", found, [])


def _section(scope: str) -> str:
    return {"runtime": '"dependencies"', "dev": '"devDependencies"'}.get(scope, "")


def analyze_pom(path: str, source: str) -> ParseResult:
    # Without a DTD there are no custom entities, so entity expansion attacks cannot happen.
    if "<!DOCTYPE" in source.upper() or "<!ENTITY" in source.upper():
        return _failed("expat", "DTD_REJECTED", "Files with a document type are not read.")
    reader = _PomReader()
    try:
        reader.parser.Parse(source.encode("utf-8"), True)
    except expat.ExpatError:
        return _failed("expat")
    return _result("expat", path, "maven", reader.found, [])


class _PomReader:
    def __init__(self) -> None:
        self.found: list[Dependency] = []
        self.parser = expat.ParserCreate("utf-8")
        self.parser.StartElementHandler = self._start
        self.parser.EndElementHandler = self._end
        self.parser.CharacterDataHandler = self._text
        self._path: list[str] = []
        self._fields: dict[str, str] = {}
        self._line = 0

    def _in_dependency(self) -> bool:
        # Managed versions and plugin dependencies are not dependencies of the project itself.
        return self._path[:3] == ["project", "dependencies", "dependency"]

    def _start(self, name: str, _attributes: dict[str, str]) -> None:
        self._path.append(name.rsplit(":", 1)[-1])
        if self._in_dependency() and len(self._path) == 3:
            self._fields, self._line = {}, self.parser.CurrentLineNumber

    def _text(self, data: str) -> None:
        if self._in_dependency() and len(self._path) == 4:
            self._fields[self._path[-1]] = self._fields.get(self._path[-1], "") + data.strip()

    def _end(self, _name: str) -> None:
        if self._in_dependency() and len(self._path) == 3 and self._fields.get("artifactId"):
            fields = self._fields
            name = f"{fields.get('groupId', '')}:{fields['artifactId']}"
            scope = fields.get("scope") or "runtime"
            self.found.append((name, fields.get("version") or None, scope, self._line))
        self._path.pop()


def _find(source: str, needle: str, after: str = "") -> int:
    start = max(0, source.find(after)) if after else 0
    position = source.find(needle, start)
    return source.count("\n", 0, max(0, position)) + 1


def _failed(
    parser: str, code: str = "SYNTAX_ERROR", message: str = "The file is not valid."
) -> ParseResult:
    return ParseResult("failed", parser, issues=[ParseIssue(code, message)])


def _result(
    parser: str, path: str, ecosystem: str, found: list[Dependency], issues: list[ParseIssue]
) -> ParseResult:
    facts = [
        Fact(
            "dependency",
            name,
            f"{path} -> {name}",
            line,
            line,
            {
                "manifest": path,
                "name": name,
                "version": version,
                "scope": scope,
                "ecosystem": ecosystem,
            },
        )
        for name, version, scope, line in found
    ]
    return ParseResult("partial" if issues else "parsed", parser, facts, issues)


MANIFESTS: dict[str, Callable[[str, str], ParseResult]] = {
    "requirements.txt": analyze_requirements,
    "pyproject.toml": analyze_pyproject,
    "package.json": analyze_package_json,
    "pom.xml": analyze_pom,
}
