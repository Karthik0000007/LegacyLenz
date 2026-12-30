from legacylens.analyzers.facts import Fact, ParseResult
from legacylens.analyzers.typescript import analyze_javascript, analyze_tsx, analyze_typescript

SOURCE = """import React, { useState as state, type Ref } from "react";
import * as api from "../api/orders";
import "./styles.css";

export interface Order { id: number }
export type Id = number;
export enum Status { New }

export default class Store extends Base {
  load(): void {}
}

export const total = (orders: Order[]) => orders.length;
const LIMIT = 20;
export function List() {
  const hidden = () => 1;
  return null;
}
export * from "./types";
"""


def names(result: ParseResult, kind: str) -> list[str]:
    return [fact.qualified_name for fact in result.facts if fact.kind == kind]


def routes(result: ParseResult) -> list[Fact]:
    return [fact for fact in result.facts if fact.kind == "route"]


def test_declarations_and_imports() -> None:
    result = analyze_typescript("web/src/store/index.ts", SOURCE)
    assert result.status == "parsed"
    assert names(result, "module") == ["web/src/store"]
    assert names(result, "class") == ["web/src/store.Store"]
    assert names(result, "method") == ["web/src/store.Store.load"]
    assert names(result, "function") == ["web/src/store.total", "web/src/store.List"]
    assert names(result, "interface") == ["web/src/store.Order"]
    assert names(result, "type") == ["web/src/store.Id"]
    assert names(result, "enum") == ["web/src/store.Status"]
    targets = {f.name: f.attributes["names"] for f in result.facts if f.kind == "import"}
    assert targets == {
        "react": ["React", "state", "Ref"],
        "web/src/api/orders": ["api"],
        "web/src/store/styles.css": [],
        "web/src/store/types": [],
    }


def test_tsx_and_plain_javascript() -> None:
    assert analyze_tsx("a.tsx", "export const A = () => <b>{1}</b>;").status == "parsed"
    result = analyze_javascript("a.js", 'const { x, y } = require("./b");\nfunction f() {}')
    assert (names(result, "import"), names(result, "function")) == (["a -> b"], ["a.f"])


def test_express_routes() -> None:
    result = analyze_javascript(
        "app.js",
        """const express = require("express");
const { show } = require("./orders");
const app = express();
app.get("/orders/:id", check, show);
app.post(`/orders`, (req, res) => res.end());
app.get(PATH, show);
cache.get("/not-a-route", show);
""",
    )
    assert [(r.name, r.attributes["handler"]) for r in routes(result)] == [
        ("GET /orders/:id", "orders.show"),
        ("POST /orders", "app (inline)"),
    ]
    assert [(i.code, i.line) for i in result.issues] == [("ROUTE_NOT_LITERAL", 6)]


def test_syntax_error_is_reported() -> None:
    result = analyze_typescript("a.ts", "export function ok() {}\nconst = ;\n")
    assert (result.status, names(result, "function")) == ("partial", ["a.ok"])
    assert result.issues[0].line == 2
