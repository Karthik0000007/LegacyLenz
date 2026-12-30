"""Helpers shared by the Tree-sitter analyzers."""

from collections.abc import Iterator

from tree_sitter import Language, Node, Parser

from legacylens.analyzers.facts import ParseIssue

# Tree-sitter itself is iterative, but the visitors here recurse.
MAX_DEPTH = 400


def parse(language: Language, source: str) -> Node:
    return Parser(language).parse(source.encode("utf-8")).root_node


def text(node: Node | None) -> str:
    return "" if node is None or node.text is None else node.text.decode("utf-8")


def lines(node: Node) -> tuple[int, int]:
    """Inclusive line range, starting at 1."""
    end = node.end_point.row + 1
    if node.end_point.column == 0 and end > node.start_point.row + 1:
        end -= 1
    return node.start_point.row + 1, end


def literal(node: Node | None) -> str | None:
    """The value of a plain string literal, or None when it is computed."""
    if node is None or node.type not in {"string_literal", "string", "template_string"}:
        return None
    if any(
        child.type in {"template_substitution", "string_interpolation"} for child in node.children
    ):
        return None
    return text(node)[1:-1] if node.type != "string_literal" else text(node).strip('"')


def walk(node: Node) -> Iterator[Node]:
    stack = [node]
    while stack:
        current = stack.pop()
        yield current
        stack.extend(reversed(current.children))


def syntax_issues(root: Node, limit: int = 20) -> list[ParseIssue]:
    """One issue for each place where the parser had to skip or invent something."""
    if not root.has_error:
        return []
    issues: dict[int, ParseIssue] = {}
    stack = [root]
    while stack and len(issues) < limit:
        node = stack.pop()
        if node.is_error or node.is_missing:
            line = node.start_point.row + 1
            issues.setdefault(
                line, ParseIssue("SYNTAX_ERROR", "Some code could not be parsed.", line)
            )
        elif node.has_error:
            stack.extend(reversed(node.children))
    return list(issues.values())


def join_path(prefix: str, path: str) -> str:
    """Join two route parts with exactly one slash between them."""
    parts = [part.strip("/") for part in (prefix, path)]
    joined = "/" + "/".join(part for part in parts if part)
    return joined + "/" if path.endswith("/") and path != "/" and joined != "/" else joined
