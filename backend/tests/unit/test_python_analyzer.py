from legacylens.analyzers.facts import Fact, ParseResult
from legacylens.analyzers.python import analyze_python

SOURCE = b'''"""Orders API."""
import os
from . import db
from ..shared.money import Yen, tax

router = APIRouter(prefix="/orders")


class OrderService(Base):
    @staticmethod
    def total(items):
        def add(a, b):
            return a + b
        return 0


@router.get("/{order_id}")
async def get_order(order_id: int):
    return {}
'''


def analyze(source: bytes, path: str = "shop/api/orders.py") -> ParseResult:
    return analyze_python(path, source)


def by_kind(result: ParseResult, kind: str) -> list[Fact]:
    return [fact for fact in result.facts if fact.kind == kind]


def test_extracts_symbols_with_exact_lines() -> None:
    result = analyze(SOURCE)
    assert result.status == "parsed"
    assert [(f.kind, f.qualified_name, f.start_line, f.end_line) for f in result.facts][:1] == [
        ("module", "shop.api.orders", 1, 19)
    ]
    found = {(f.kind, f.qualified_name): (f.start_line, f.end_line) for f in result.facts}
    assert found["class", "shop.api.orders.OrderService"] == (9, 14)
    assert found["method", "shop.api.orders.OrderService.total"] == (10, 14)
    assert found["function", "shop.api.orders.OrderService.total.add"] == (12, 13)
    assert found["function", "shop.api.orders.get_order"] == (17, 19)


def test_resolves_relative_imports() -> None:
    targets = [(f.name, f.attributes["names"]) for f in by_kind(analyze(SOURCE), "import")]
    assert targets == [("os", []), ("shop.api", ["db"]), ("shop.shared.money", ["Yen", "tax"])]


def test_relative_import_inside_a_package_file() -> None:
    result = analyze(b"from .orders import router\n", "shop/api/__init__.py")
    assert by_kind(result, "import")[0].name == "shop.api.orders"


def test_import_outside_the_project_is_reported() -> None:
    result = analyze(b"from ....far import x\n")
    assert (result.status, result.issues[0].code) == ("partial", "IMPORT_UNRESOLVED")


def test_detects_route_with_prefix_and_handler() -> None:
    (route,) = by_kind(analyze(SOURCE), "route")
    assert route.attributes == {
        "method": "GET",
        "path": "/orders/{order_id}",
        "handler": "shop.api.orders.get_order",
        "framework": "fastapi",
        "router": "shop.api.orders.router",
    }
    assert (route.start_line, route.end_line) == (17, 18)


def test_unrelated_decorators_are_not_routes() -> None:
    source = b"cache = Cache()\n@cache.get('/x')\ndef f(): ...\n"
    assert by_kind(analyze(source), "route") == []


def test_computed_route_is_reported_not_guessed() -> None:
    source = b"app = FastAPI()\n@app.get(BASE + '/x')\ndef f(): ...\n"
    result = analyze(source)
    assert by_kind(result, "route") == []
    assert (result.status, result.issues[0].code) == ("partial", "ROUTE_NOT_LITERAL")


def test_invalid_files_fail_without_raising() -> None:
    result = analyze(b"x = 1\ndef broken(:\n")
    assert (result.status, result.issues[0].code, result.issues[0].line) == (
        "failed",
        "SYNTAX_ERROR",
        2,
    )
    assert analyze(b"x = 1\0").status == "failed"
    assert analyze(b"(" * 100_000).status == "failed"


def test_code_is_never_executed() -> None:
    assert analyze(b"raise SystemExit(1)\n").status == "parsed"


def test_empty_file_has_a_valid_line_range() -> None:
    (module,) = analyze(b"").facts
    assert (module.start_line, module.end_line) == (1, 1)
