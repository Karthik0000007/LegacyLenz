from legacylens.analyzers.facts import Fact, ParseResult
from legacylens.analyzers.java import analyze_java

CONTROLLER = """package shop.web;

import java.util.List;
import static shop.Rules.*;

@RestController
@RequestMapping({"/orders", "/v2/orders"})
public class OrderController extends Base implements Audited, Closeable {
    public OrderController(Service service) {}

    // @GetMapping("/commented-out")
    @GetMapping
    public List<Order> list() { return null; }

    @RequestMapping(value = "/{id:[0-9]+}", method = {RequestMethod.PUT, RequestMethod.PATCH})
    public Order change(@PathVariable long id, String note) { return null; }

    static class Helper { void run() {} }
}
"""


def facts(result: ParseResult, kind: str) -> list[Fact]:
    return [fact for fact in result.facts if fact.kind == kind]


def test_types_methods_and_imports() -> None:
    result = analyze_java("src/main/java/shop/web/OrderController.java", CONTROLLER)
    assert result.status == "parsed"
    assert [f.qualified_name for f in facts(result, "module")] == ["shop.web.OrderController"]
    (outer, helper) = facts(result, "class")
    assert outer.attributes["bases"] == ["Base", "Audited", "Closeable"]
    assert (outer.start_line, outer.end_line) == (6, 19)
    assert helper.qualified_name == "shop.web.OrderController.Helper"
    assert [f.name for f in facts(result, "method")] == ["list", "change", "run"]
    assert facts(result, "method")[1].attributes["parameters"] == ["long", "String"]
    assert [f.name for f in facts(result, "constructor")] == ["OrderController"]
    assert [f.name for f in facts(result, "import")] == ["java.util.List", "shop.Rules.*"]


def test_spring_routes_combine_class_and_method_mappings() -> None:
    result = analyze_java("OrderController.java", CONTROLLER)
    assert sorted(f.name for f in facts(result, "route")) == [
        "GET /orders",
        "GET /v2/orders",
        "PATCH /orders/{id:[0-9]+}",
        "PATCH /v2/orders/{id:[0-9]+}",
        "PUT /orders/{id:[0-9]+}",
        "PUT /v2/orders/{id:[0-9]+}",
    ]
    route = facts(result, "route")[0]
    assert route.attributes["handler"] == "shop.web.OrderController.list"
    assert (route.start_line, route.end_line) == (12, 13)


def test_mappings_outside_a_controller_are_not_endpoints() -> None:
    source = 'interface Client { @GetMapping("/remote") String call(); }'
    assert facts(analyze_java("Client.java", source), "route") == []


def test_computed_route_is_reported_and_not_guessed() -> None:
    source = '@RestController class A { @GetMapping(BASE + "/x") void a() {} }'
    result = analyze_java("A.java", source)
    assert (result.status, facts(result, "route")) == ("partial", [])
    assert result.issues[0].code == "ROUTE_NOT_LITERAL"


def test_syntax_error_keeps_readable_parts_and_is_reported() -> None:
    result = analyze_java("A.java", "class A { void ok() {} void broken( { }\n}")
    assert result.status == "partial"
    assert result.issues[0].code == "SYNTAX_ERROR"
    assert analyze_java("B.java", "not java at all )(").status == "failed"


def test_records_enums_and_interfaces() -> None:
    result = analyze_java("T.java", "record R(int a) {} enum E { A; void m() {} } interface I {}")
    kinds = [(f.kind, f.name) for f in result.facts if f.kind != "module"]
    assert kinds == [("record", "R"), ("enum", "E"), ("method", "m"), ("interface", "I")]
