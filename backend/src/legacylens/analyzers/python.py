"""Extract modules, classes, functions, imports and FastAPI routes from Python source."""

import ast
import platform

from legacylens.analyzers.facts import Fact, ParseIssue, ParseResult

PARSER = f"python-ast/{platform.python_version()}"
HTTP_METHODS = {"get", "post", "put", "patch", "delete", "head", "options"}
ROUTER_TYPES = {"FastAPI", "APIRouter"}

FunctionNode = ast.FunctionDef | ast.AsyncFunctionDef


def module_name(path: str) -> str:
    parts = path.removesuffix(".py").split("/")
    if parts[-1] == "__init__" and len(parts) > 1:
        parts.pop()
    return ".".join(parts)


def analyze_python(path: str, source: str | bytes) -> ParseResult:
    try:
        tree = ast.parse(source, filename=path)
    except SyntaxError as error:
        issue = ParseIssue("SYNTAX_ERROR", "The file is not valid Python 3.", error.lineno)
        return ParseResult(status="failed", parser=PARSER, issues=[issue])
    except (ValueError, RecursionError, MemoryError):
        issue = ParseIssue("PARSER_LIMIT", "The file could not be parsed safely.")
        return ParseResult(status="failed", parser=PARSER, issues=[issue])

    visitor = _Visitor(path, _find_routers(tree))
    line_count = max(1, len(source.splitlines()))
    name = module_name(path)
    visitor.facts.append(Fact("module", name.rsplit(".", 1)[-1], name, 1, line_count))
    try:
        visitor.visit(tree)
    except RecursionError:
        visitor.issues.append(ParseIssue("PARSER_LIMIT", "The code is nested too deeply."))
    return ParseResult(
        status="partial" if visitor.issues else "parsed",
        parser=PARSER,
        facts=visitor.facts,
        issues=visitor.issues,
    )


def _find_routers(tree: ast.Module) -> dict[str, str | None]:
    """Map each router variable to its own prefix. None means the prefix is computed."""
    routers: dict[str, str | None] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            targets, value = node.targets, node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets, value = [node.target], node.value
        else:
            continue
        if not isinstance(value, ast.Call) or _last_name(value.func) not in ROUTER_TYPES:
            continue
        prefix: str | None = ""
        for keyword in value.keywords:
            if keyword.arg == "prefix":
                prefix = _literal_string(keyword.value)
        routers.update({t.id: prefix for t in targets if isinstance(t, ast.Name)})
    return routers


def _last_name(node: ast.expr) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    return node.attr if isinstance(node, ast.Attribute) else None


def _literal_string(node: ast.expr) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


class _Visitor(ast.NodeVisitor):
    def __init__(self, path: str, routers: dict[str, str | None]) -> None:
        self.facts: list[Fact] = []
        self.issues: list[ParseIssue] = []
        self._routers = routers
        self._module = module_name(path)
        self._is_package = path.endswith("__init__.py")
        # Local names mapped to the full name of what they were imported from.
        self._bindings: dict[str, str] = {}
        self._scope: list[tuple[str, str]] = [("module", self._module)]

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        bases = [ast.unparse(base) for base in node.bases]
        self._add_definition(node, "class", {"bases": bases})

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_function(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_function(node)

    def _visit_function(self, node: FunctionNode) -> None:
        kind = "method" if self._scope[-1][0] == "class" else "function"
        for decorator in node.decorator_list:
            self._add_route(decorator, node)
        self._add_definition(node, kind, {"is_async": isinstance(node, ast.AsyncFunctionDef)})

    def _add_definition(
        self, node: ast.ClassDef | FunctionNode, kind: str, attributes: dict[str, object]
    ) -> None:
        qualified = f"{self._scope[-1][1]}.{node.name}"
        start = min([node.lineno, *(d.lineno for d in node.decorator_list)])
        end = node.end_lineno or node.lineno
        self.facts.append(Fact(kind, node.name, qualified, start, end, attributes))  # type: ignore[arg-type]
        self._scope.append((kind, qualified))
        self.generic_visit(node)
        self._scope.pop()

    def _add_route(self, decorator: ast.expr, node: FunctionNode) -> None:
        if not (
            isinstance(decorator, ast.Call)
            and isinstance(decorator.func, ast.Attribute)
            and isinstance(decorator.func.value, ast.Name)
            and decorator.func.attr in HTTP_METHODS
            and decorator.func.value.id in self._routers
        ):
            return
        path_node = decorator.args[0] if decorator.args else None
        for keyword in decorator.keywords:
            if keyword.arg == "path":
                path_node = keyword.value
        prefix = self._routers[decorator.func.value.id]
        path = _literal_string(path_node) if path_node is not None else None
        if path is None or prefix is None:
            self.issues.append(
                ParseIssue("ROUTE_NOT_LITERAL", "A route path is computed.", decorator.lineno)
            )
            return
        method = decorator.func.attr.upper()
        full_path = prefix + path or "/"
        self.facts.append(
            Fact(
                "route",
                f"{method} {full_path}",
                f"{method} {full_path}",
                decorator.lineno,
                node.lineno,
                {
                    "method": method,
                    "path": full_path,
                    "handler": f"{self._scope[-1][1]}.{node.name}",
                    "framework": "fastapi",
                    "router": f"{self._module}.{decorator.func.value.id}",
                },
            )
        )

    def visit_Call(self, node: ast.Call) -> None:
        """Record app.include_router(...), because it can add a prefix to another file's routes."""
        function = node.func
        if (
            isinstance(function, ast.Attribute)
            and function.attr == "include_router"
            and isinstance(function.value, ast.Name)
            and function.value.id in self._routers
            and node.args
        ):
            first, _, rest = ast.unparse(node.args[0]).partition(".")
            base = self._bindings.get(first, f"{self._module}.{first}")
            target = f"{base}.{rest}" if rest else base
            router = f"{self._module}.{function.value.id}"
            added: str | None = ""
            for keyword in node.keywords:
                if keyword.arg == "prefix":
                    added = _literal_string(keyword.value)
            # The including router can have a prefix of its own.
            own = self._routers[function.value.id]
            prefix = None if own is None or added is None else own + added
            self.facts.append(
                Fact(
                    "router_mount",
                    target,
                    f"{router} -> {target}",
                    node.lineno,
                    node.end_lineno or node.lineno,
                    {"router": router, "target": target, "prefix": prefix},
                )
            )
        self.generic_visit(node)

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            self._add_import(node, alias.name, [])
            local = alias.asname or alias.name.split(".")[0]
            self._bindings[local] = alias.name if alias.asname else local

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        target = node.module or ""
        if node.level:
            package = self._module.split(".")
            drop = node.level - 1 if self._is_package else node.level
            if drop > len(package):
                self.issues.append(
                    ParseIssue("IMPORT_UNRESOLVED", "An import leaves the project.", node.lineno)
                )
                return
            base = package[: len(package) - drop]
            target = ".".join([*base, *([target] if target else [])])
        self._add_import(node, target, [alias.name for alias in node.names])
        for alias in node.names:
            self._bindings[alias.asname or alias.name] = f"{target}.{alias.name}".lstrip(".")

    def _add_import(self, node: ast.Import | ast.ImportFrom, target: str, names: list[str]) -> None:
        self.facts.append(
            Fact(
                "import",
                target,
                f"{self._module} -> {target}",
                node.lineno,
                node.end_lineno or node.lineno,
                {"source": self._module, "target": target, "names": names},
            )
        )
