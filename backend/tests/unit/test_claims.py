import pytest
from pydantic import TypeAdapter, ValidationError

from legacylens.analyzers.python import analyze_python
from legacylens.evidence.claims import (
    Assertion,
    ClaimChecker,
    Evidence,
    LocatedFact,
    ModuleImports,
    RouteExists,
    SymbolDefined,
    content_hash,
    render_assertion,
    snippet,
)

PATH = "api.py"
SOURCE = 'import os\n\napp = FastAPI()\n\n@app.get("/health")\ndef health():\n    return "正常"\n'
ROUTE = RouteExists(method="GET", path="/health", handler="api.health")


def evidence(id_: str, start: int, end: int, scan: str = "scn_1") -> Evidence:
    text = snippet(SOURCE, start, end)
    assert text is not None
    return Evidence(id_, scan, PATH, start, end, content_hash(text))


def checker(source: str | None = SOURCE) -> ClaimChecker:
    facts = [LocatedFact(PATH, f) for f in analyze_python(PATH, SOURCE.encode()).facts]
    items = [
        evidence("ev_import", 1, 1),
        evidence("ev_route", 5, 7),
        evidence("ev_other_scan", 5, 7, scan="scn_2"),
        Evidence("ev_bad_range", "scn_1", PATH, 5, 999, "0" * 64),
    ]
    return ClaimChecker("scn_1", {e.id: e for e in items}, facts, lambda _: source)


def test_matching_fact_in_cited_lines_is_supported() -> None:
    support = checker().check(["ev_route"], ROUTE)
    assert (support.status, support.reason) == ("supported", "FACT_MATCHED")
    assert support.evidence_ids == ["ev_route"]


def test_irrelevant_citations_are_dropped_from_a_supported_claim() -> None:
    assert checker().check(["ev_import", "ev_route"], ROUTE).evidence_ids == ["ev_route"]


def test_real_citation_for_the_wrong_lines_is_unverified() -> None:
    support = checker().check(["ev_import"], ROUTE)
    assert (support.status, support.reason) == ("unverified", "EVIDENCE_DOES_NOT_SHOW_FACT")


@pytest.mark.parametrize(
    "assertion",
    [
        RouteExists(method="POST", path="/health", handler="api.health"),
        RouteExists(method="GET", path="/health", handler="api.other"),
        ModuleImports(source="api", target="secrets"),
        SymbolDefined(kind="class", qualified_name="api.health"),
    ],
)
def test_invented_facts_are_unverified(assertion: Assertion) -> None:
    support = checker().check(["ev_route"], assertion)
    assert (support.status, support.reason) == ("unverified", "FACT_NOT_FOUND")


def test_free_text_never_becomes_supported() -> None:
    support = checker().check(["ev_route"], None)
    assert support.status == "partially_supported"


@pytest.mark.parametrize(
    ("ids", "reason"),
    [
        ([], "NO_EVIDENCE"),
        (["ev_invented"], "EVIDENCE_NOT_FOUND"),
        (["ev_route", "ev_invented"], "EVIDENCE_NOT_FOUND"),
        (["ev_other_scan"], "EVIDENCE_NOT_FOUND"),
        (["ev_bad_range"], "EVIDENCE_STALE"),
    ],
)
@pytest.mark.parametrize("assertion", [ROUTE, None])
def test_bad_citations_are_unverified(
    ids: list[str], reason: str, assertion: Assertion | None
) -> None:
    support = checker().check(ids, assertion)
    assert (support.status, support.reason) == ("unverified", reason)


@pytest.mark.parametrize("source", [SOURCE.replace("正常", "異常"), None])
def test_changed_or_missing_source_is_stale(source: str | None) -> None:
    assert checker(source).check(["ev_route"], ROUTE).reason == "EVIDENCE_STALE"


def test_supported_claims_are_worded_by_the_server() -> None:
    assert render_assertion(ROUTE, "en") == "GET /health is handled by api.health."
    assert render_assertion(ROUTE, "ja") == "「GET /health」は「api.health」が処理する。"


def test_model_output_with_unknown_fields_is_rejected() -> None:
    adapter: TypeAdapter[Assertion] = TypeAdapter(Assertion)
    with pytest.raises(ValidationError):
        adapter.validate_python({**ROUTE.model_dump(), "support_status": "supported"})
