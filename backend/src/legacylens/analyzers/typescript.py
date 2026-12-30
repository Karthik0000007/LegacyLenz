"""Extract declarations, imports and Express routes from TypeScript and JavaScript source."""

import posixpath
from functools import partial
from importlib.metadata import version

import tree_sitter_javascript
import tree_sitter_typescript
from tree_sitter import Language, Node

from legacylens.analyzers.facts import AttributeValue, Fact, ParseIssue, ParseResult
from legacylens.analyzers.tree import (
    MAX_DEPTH,
    join_path,
    lines,
    literal,
    parse,
    syntax_issues,
    text,
)

GRAMMARS = {
    "javascript": (Language(tree_sitter_javascript.language()), "tree-sitter-javascript"),
    "typescript": (
        Language(tree_sitter_typescript.language_typescript()),
        "tree-sitter-typescript",
    ),
    "tsx": (Language(tree_sitter_typescript.language_tsx()), "tree-sitter-typescript"),
}
SUFFIXES = (".tsx", ".ts", ".jsx", ".js", ".mjs", ".cjs")
DECLARATIONS = {
    "class_declaration": "class",
    "abstract_class_declaration": "class",
    "interface_declaration": "interface",
    "enum_declaration": "enum",
    "type_alias_declaration": "type",
    "function_declaration": "function",
    "generator_function_declaration": "function",
}
FUNCTION_VALUES = {"arrow_function", "function_expression", "generator_function"}
HTTP_METHODS = {"get", "post", "put", "patch", "delete", "head", "options", "all"}


def module_name(path: str) -> str:
    for suffix in SUFFIXES:
        if path.endswith(suffix):
            path = path.removesuffix(suffix)
            break
    return path.removesuffix("/index")


def analyze_ecmascript(language: str, path: str, source: str) -> ParseResult:
    grammar, package = GRAMMARS[language]
    root = parse(grammar, source)
    visitor = _Visitor(path, root)
    visitor.issues.extend(syntax_issues(root))
    for child in root.named_children:
        visitor.visit(child, visitor.module, 0)
    name = visitor.module
    module = Fact("module", name.rsplit("/", 1)[-1], name, 1, max(1, len(source.splitlines())))
    failed = root.has_error and not visitor.facts
    return ParseResult(
        status="failed" if failed else "partial" if visitor.issues else "parsed",
        parser=f"{package}/{version(package)}",
        facts=[module, *visitor.facts],
        issues=visitor.issues,
    )


analyze_typescript = partial(analyze_ecmascript, "typescript")
analyze_tsx = partial(analyze_ecmascript, "tsx")
analyze_javascript = partial(analyze_ecmascript, "javascript")


class _Visitor:
    def __init__(self, path: str, root: Node) -> None:
        self.facts: list[Fact] = []
        self.issues: list[ParseIssue] = []
        self.module = module_name(path)
        self._directory = posixpath.dirname(path)
        # Names that are bound in this file to something imported from another module.
        self._imported: dict[str, str] = {}
        self._routers = _find_routers(root)

    def visit(self, node: Node, scope: str, depth: int) -> None:
        if depth > MAX_DEPTH:
            self.issues.append(ParseIssue("PARSER_LIMIT", "The code is nested too deeply."))
            return
        kind = DECLARATIONS.get(node.type)
        if kind is not None:
            self._declaration(node, kind, scope, depth)
        elif node.type == "import_statement":
            self._import(node)
        elif node.type == "export_statement":
            source = node.child_by_field_name("source")
            if source is not None:
                self._import(node)
            for child in node.named_children:
                self.visit(child, scope, depth + 1)
        elif node.type in {"lexical_declaration", "variable_declaration"}:
            for declarator in node.named_children:
                if declarator.type == "variable_declarator":
                    self._variable(declarator, node, scope)
        elif node.type == "method_definition":
            self._add("method", node, scope, node)
        elif node.type == "expression_statement":
            self._route(node.named_children[0] if node.named_children else None)

    def _add(self, kind: str, named: Node, scope: str, extent: Node) -> str:
        name = text(named.child_by_field_name("name"))
        qualified = f"{scope}.{name}"
        attributes: dict[str, AttributeValue] = {}
        if kind == "class":
            heritage = next((c for c in named.children if c.type == "class_heritage"), None)
            attributes["bases"] = [text(heritage)] if heritage is not None else []
        self.facts.append(Fact(kind, name, qualified, *lines(extent), attributes))
        return qualified

    def _declaration(self, node: Node, kind: str, scope: str, depth: int) -> None:
        qualified = self._add(kind, node, scope, node)
        body = node.child_by_field_name("body")
        if kind == "class" and body is not None:
            for member in body.named_children:
                self.visit(member, qualified, depth + 1)

    def _variable(self, node: Node, statement: Node, scope: str) -> None:
        value = node.child_by_field_name("value")
        name = node.child_by_field_name("name")
        if value is None or name is None:
            return
        if value.type in FUNCTION_VALUES and name.type == "identifier":
            self._add("function", node, scope, statement)
        elif _called(value) == "require":
            target = literal(_arguments(value)[0]) if _arguments(value) else None
            if target is not None:
                names = [text(n) for n in name.named_children] or [text(name)]
                self._add_import(target, names, statement)

    def _import(self, node: Node) -> None:
        target = literal(node.child_by_field_name("source"))
        if target is None:
            return
        clause = next((c for c in node.named_children if c.type.endswith("_clause")), None)
        names: list[str] = []
        for part in clause.named_children if clause is not None else []:
            if part.type == "named_imports":
                for item in part.named_children:
                    alias = item.child_by_field_name("alias") or item.child_by_field_name("name")
                    names.append(text(alias))
            elif part.type == "namespace_import":
                names.append(text(part.named_children[-1]))
            elif part.type == "identifier":
                names.append(text(part))
        self._add_import(target, names, node)

    def _add_import(self, target: str, names: list[str], node: Node) -> None:
        if target.startswith("."):
            # A relative import is resolved to the module name of the file it points at.
            target = module_name(posixpath.normpath(posixpath.join(self._directory, target)))
        self._imported.update(dict.fromkeys(names, target))
        self.facts.append(
            Fact(
                "import",
                target,
                f"{self.module} -> {target}",
                *lines(node),
                {"source": self.module, "target": target, "names": names},
            )
        )

    def _route(self, call: Node | None) -> None:
        """Express: app.get("/path", handler) and app.use("/prefix", router)."""
        function = call.child_by_field_name("function") if call is not None else None
        if call is None or function is None or function.type != "member_expression":
            return
        router = text(function.child_by_field_name("object"))
        method = text(function.child_by_field_name("property"))
        arguments = _arguments(call)
        if router not in self._routers or not arguments:
            return
        if method == "use":
            self._mount(router, arguments, call)
        elif method in HTTP_METHODS and len(arguments) > 1:
            path = literal(arguments[0])
            if path is None:
                self.issues.append(
                    ParseIssue("ROUTE_NOT_LITERAL", "A route path is computed.", lines(call)[0])
                )
                return
            handler = arguments[-1]
            name = (
                f"{self._imported.get(text(handler), self.module)}.{text(handler)}"
                if handler.type == "identifier"
                else f"{self.module} (inline)"
            )
            verb = "ANY" if method == "all" else method.upper()
            label = f"{verb} {join_path('', path)}"
            self.facts.append(
                Fact(
                    "route",
                    label,
                    label,
                    lines(call)[0],
                    lines(arguments[0])[1],
                    {
                        "method": verb,
                        "path": join_path("", path),
                        "handler": name,
                        "framework": "express",
                        "router": f"{self.module}.{router}",
                    },
                )
            )

    def _mount(self, router: str, arguments: list[Node], call: Node) -> None:
        target = text(arguments[-1])
        if target not in self._imported and target not in self._routers:
            return
        prefix = "" if len(arguments) == 1 else literal(arguments[0])
        # A default export is found by its module, because its local name can differ.
        resolved = f"{self.module}.{target}" if target in self._routers else self._imported[target]
        self.facts.append(
            Fact(
                "router_mount",
                resolved,
                f"{self.module}.{router} -> {resolved}",
                *lines(call),
                {"router": f"{self.module}.{router}", "target": resolved, "prefix": prefix},
            )
        )


def _find_routers(root: Node) -> set[str]:
    routers: set[str] = set()
    for statement in root.named_children:
        declaration = statement.child_by_field_name("declaration") or statement
        if declaration.type not in {"lexical_declaration", "variable_declaration"}:
            continue
        for item in declaration.named_children:
            value = item.child_by_field_name("value")
            if value is not None and _called(value) in {"express", "Router", "express.Router"}:
                routers.add(text(item.child_by_field_name("name")))
    return routers


def _called(node: Node) -> str:
    return text(node.child_by_field_name("function")) if node.type == "call_expression" else ""


def _arguments(call: Node) -> list[Node]:
    arguments = call.child_by_field_name("arguments")
    return [
        node
        for node in (arguments.named_children if arguments is not None else [])
        if node.type != "comment"
    ]
