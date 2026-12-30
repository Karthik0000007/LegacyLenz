"""Extract types, methods, imports and Spring routes from Java source."""

from importlib.metadata import version

import tree_sitter_java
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

LANGUAGE = Language(tree_sitter_java.language())
PARSER = f"tree-sitter-java/{version('tree-sitter-java')}"

TYPES = {
    "class_declaration": "class",
    "interface_declaration": "interface",
    "enum_declaration": "enum",
    "record_declaration": "record",
    "annotation_type_declaration": "annotation",
}
CONTROLLERS = {"Controller", "RestController"}
MAPPINGS = {
    "GetMapping": "GET",
    "PostMapping": "POST",
    "PutMapping": "PUT",
    "PatchMapping": "PATCH",
    "DeleteMapping": "DELETE",
}


def analyze_java(path: str, source: str) -> ParseResult:
    root = parse(LANGUAGE, source)
    visitor = _Visitor(path, root)
    visitor.issues.extend(syntax_issues(root))
    for child in root.named_children:
        visitor.visit(child, visitor.package, None, 0)
    module = Fact(
        "module",
        visitor.module.rsplit(".", 1)[-1],
        visitor.module,
        1,
        max(1, len(source.splitlines())),
        {"package": visitor.package},
    )
    declared = any(fact.kind in TYPES.values() for fact in visitor.facts)
    failed = root.has_error and not declared
    return ParseResult(
        status="failed" if failed else "partial" if visitor.issues else "parsed",
        parser=PARSER,
        facts=[module, *visitor.facts],
        issues=visitor.issues,
    )


class _Visitor:
    def __init__(self, path: str, root: Node) -> None:
        self.facts: list[Fact] = []
        self.issues: list[ParseIssue] = []
        declaration = next((n for n in root.children if n.type == "package_declaration"), None)
        name = declaration.named_children[-1] if declaration is not None else None
        self.package = text(name)
        stem = path.rsplit("/", 1)[-1].removesuffix(".java")
        self.module = f"{self.package}.{stem}" if self.package else stem

    def visit(self, node: Node, scope: str, prefixes: list[str] | None, depth: int) -> None:
        """`prefixes` holds the class-level route paths, or None outside a controller."""
        if depth > MAX_DEPTH:
            self.issues.append(ParseIssue("PARSER_LIMIT", "The code is nested too deeply."))
            return
        if node.type == "import_declaration":
            self._import(node)
        elif node.type in TYPES:
            self._type(node, scope, depth)
        elif node.type in {"method_declaration", "constructor_declaration"}:
            self._method(node, scope, prefixes)
        elif node.type in {
            "class_body",
            "interface_body",
            "enum_body",
            "enum_body_declarations",
            "annotation_type_body",
        }:
            for child in node.named_children:
                self.visit(child, scope, prefixes, depth + 1)

    def _import(self, node: Node) -> None:
        target = text(next(c for c in node.named_children if "identifier" in c.type))
        if any(child.type == "asterisk" for child in node.children):
            target += ".*"
        start, end = lines(node)
        self.facts.append(
            Fact(
                "import",
                target,
                f"{self.module} -> {target}",
                start,
                end,
                {
                    "source": self.module,
                    "target": target,
                    "names": [],
                    "static": any(child.type == "static" for child in node.children),
                },
            )
        )

    def _type(self, node: Node, scope: str, depth: int) -> None:
        name = text(node.child_by_field_name("name"))
        qualified = f"{scope}.{name}" if scope else name
        bases = [
            text(item)
            for clause in node.named_children
            if clause.type in {"superclass", "super_interfaces", "extends_interfaces"}
            for part in clause.named_children
            for item in (part.named_children if part.type == "type_list" else [part])
        ]
        annotations = _annotations(node)
        attributes: dict[str, AttributeValue] = {"bases": bases, "annotations": list(annotations)}
        self.facts.append(Fact(TYPES[node.type], name, qualified, *lines(node), attributes))

        prefixes: list[str] | None = None
        if CONTROLLERS & annotations.keys():
            mapping = annotations.get("RequestMapping")
            prefixes = [""] if mapping is None else self._paths(mapping)
        body = node.child_by_field_name("body")
        if body is not None:
            self.visit(body, qualified, prefixes, depth + 1)

    def _method(self, node: Node, scope: str, prefixes: list[str] | None) -> None:
        name = text(node.child_by_field_name("name"))
        kind = "constructor" if node.type == "constructor_declaration" else "method"
        qualified = f"{scope}.{name}"
        annotations = _annotations(node)
        parameters = node.child_by_field_name("parameters")
        types = [
            text(p.child_by_field_name("type"))
            for p in (parameters.named_children if parameters else [])
            if p.type == "formal_parameter"
        ]
        attributes: dict[str, AttributeValue] = {
            "parameters": types,
            "annotations": list(annotations),
        }
        self.facts.append(Fact(kind, name, qualified, *lines(node), attributes))
        if prefixes is None:
            return
        for annotation_name, annotation in annotations.items():
            if annotation_name in MAPPINGS:
                methods = [MAPPINGS[annotation_name]]
            elif annotation_name == "RequestMapping":
                methods = _request_methods(annotation)
            else:
                continue
            for method in methods:
                for prefix in prefixes:
                    for path in self._paths(annotation):
                        self._route(method, join_path(prefix, path), qualified, annotation, node)

    def _route(self, method: str, path: str, handler: str, start: Node, node: Node) -> None:
        name_node = node.child_by_field_name("name")
        end = lines(name_node)[1] if name_node is not None else lines(node)[1]
        label = f"{method} {path}"
        self.facts.append(
            Fact(
                "route",
                label,
                label,
                lines(start)[0],
                end,
                {"method": method, "path": path, "handler": handler, "framework": "spring"},
            )
        )

    def _paths(self, annotation: Node) -> list[str]:
        """The literal paths of a mapping annotation. Computed paths are reported, not guessed."""
        value = _argument(annotation, {"value", "path"})
        if value is None:
            return [""]
        items = value.named_children if value.type == "element_value_array_initializer" else [value]
        paths = [literal(item) for item in items]
        if any(path is None for path in paths):
            self.issues.append(
                ParseIssue("ROUTE_NOT_LITERAL", "A route path is computed.", lines(annotation)[0])
            )
        return [path for path in paths if path is not None]


def _annotations(node: Node) -> dict[str, Node]:
    modifiers = next((child for child in node.children if child.type == "modifiers"), None)
    if modifiers is None:
        return {}
    return {
        text(child.child_by_field_name("name")).rsplit(".", 1)[-1]: child
        for child in modifiers.named_children
        if child.type in {"annotation", "marker_annotation"}
    }


def _argument(annotation: Node, names: set[str]) -> Node | None:
    arguments = annotation.child_by_field_name("arguments")
    for item in arguments.named_children if arguments is not None else []:
        if item.type != "element_value_pair":
            if "value" in names and "comment" not in item.type:
                return item
        elif text(item.child_by_field_name("key")) in names:
            return item.child_by_field_name("value")
    return None


def _request_methods(annotation: Node) -> list[str]:
    value = _argument(annotation, {"method"})
    if value is None:
        return ["ANY"]
    items = value.named_children if value.type == "element_value_array_initializer" else [value]
    return [text(item).rsplit(".", 1)[-1] for item in items]
