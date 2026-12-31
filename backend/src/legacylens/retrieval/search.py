"""Find evidence for a question: exact names first, then keywords and meaning.

Every hit says why it was found, so a merely similar file can never look like an exact match.
"""

import re
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from legacylens.evidence.claims import Evidence
from legacylens.evidence.repository import ScanEvidence
from legacylens.retrieval.lexical import LexicalIndex
from legacylens.retrieval.vectors import Embedder, EmbeddingError, VectorIndex

# Smaller pieces such as single columns or imports are already part of one of these.
SEARCHABLE = {
    "module", "class", "interface", "enum", "record", "type", "function", "method", "constructor",
    "route", "table", "view", "table_access", "text",
}  # fmt: skip
MAX_TEXT_CHARS = 3000
CANDIDATES = 30
# Reciprocal rank fusion: a common constant that keeps one list from dominating.
RANK_OFFSET = 60
MIN_SIMILARITY = 0.5
MIN_COVERAGE = 0.5

_CODE_NAME = re.compile(
    r"[`\"「『]([^`\"」』\s]+)[`\"」』]|(/[A-Za-z0-9_{}/.-]+|[A-Za-z_]\w*(?:[./]\w+)+"
    r"|[A-Za-z]\w*_\w+|[A-Za-z]*[a-z][A-Z]\w*)",
    re.ASCII,
)


@dataclass(frozen=True)
class SearchFilter:
    language: str | None = None
    path_prefix: str = ""
    kind: str | None = None


@dataclass
class Hit:
    evidence: Evidence
    score: float = 0.0
    # "name" is an exact match. "words" and "meaning" are only similar.
    reasons: dict[str, str | float] = field(default_factory=dict)


class SearchIndex:
    def __init__(self, scan: ScanEvidence) -> None:
        self._scan = scan
        items = _searchable(scan)
        self._names: dict[str, set[tuple[str, int]]] = defaultdict(set)
        labels: dict[tuple[str, int], list[str]] = defaultdict(list)
        for located in scan.facts:
            fact = located.fact
            place = (located.path, fact.start_line)
            labels[place].append(fact.qualified_name)
            for name in {fact.name, fact.qualified_name, *_route_names(fact.attributes)}:
                self._names[name.casefold()].add(place)
        for path in {item.path for item in items}:
            for name in {path, path.rsplit("/", 1)[-1]}:
                self._names[name.casefold()].add((path, 1))
        self.texts: dict[str, str] = {}
        for item in items:
            source = scan.source.redacted_snippet(item.path, item.start_line, item.end_line) or ""
            names = " ".join(labels[(item.path, item.start_line)])
            self.texts[item.id] = f"{item.path} {names}\n{source[:MAX_TEXT_CHARS]}"
        self._ids = list(self.texts)
        self._lexical = LexicalIndex(list(self.texts.values()))

    def search(
        self,
        query: str,
        limit: int,
        vectors: VectorIndex | None = None,
        embedder: Embedder | None = None,
        only: SearchFilter | None = None,
    ) -> list[Hit]:
        hits: dict[str, Hit] = {}

        def hit(evidence_id: str) -> Hit:
            return hits.setdefault(evidence_id, Hit(self._scan.evidence[evidence_id]))

        for name in self._mentioned(query):
            for evidence_id in self._showing(self._names[name.casefold()]):
                hit(evidence_id).score += 1
                hit(evidence_id).reasons["name"] = name
        for rank, (position, _) in enumerate(self._lexical.search(query)[:CANDIDATES]):
            coverage = self._lexical.coverage(query, position)
            found = hit(self._ids[position])
            found.score += 1 / (RANK_OFFSET + rank)
            found.reasons["words"] = round(coverage, 2)
        if vectors is not None and embedder is not None:
            similar = vectors.search(embedder.embed([query]), CANDIDATES)
            for rank, (evidence_id, similarity) in enumerate(similar):
                if evidence_id in self.texts:
                    found = hit(evidence_id)
                    found.score += 1 / (RANK_OFFSET + rank)
                    found.reasons["meaning"] = round(similarity, 2)

        ranked = sorted(
            (item for item in hits.values() if _allowed(item.evidence, only)),
            key=lambda h: (-h.score, h.evidence.path, h.evidence.start_line),
        )
        return _without_overlap(ranked, limit)

    def _mentioned(self, query: str) -> list[str]:
        """Names from the source that the query spells out like code."""
        found = [quoted or plain for quoted, plain in _CODE_NAME.findall(query)]
        words = [name.rstrip(".") for name in found]
        return [word for word in dict.fromkeys(words) if word.casefold() in self._names]

    def _showing(self, places: set[tuple[str, int]]) -> list[str]:
        result = []
        for path, line in sorted(places):
            containing = [
                e
                for e in self._scan.evidence.values()
                if e.path == path and e.start_line <= line <= e.end_line and e.id in self.texts
            ]
            if containing:
                result.append(min(containing, key=lambda e: e.end_line - e.start_line).id)
        return result


def is_relevant(hits: list[Hit]) -> bool:
    """False when nothing found is closely related, so that no answer should be attempted."""
    return any(
        "name" in hit.reasons
        or float(hit.reasons.get("meaning", 0)) >= MIN_SIMILARITY
        or float(hit.reasons.get("words", 0)) >= MIN_COVERAGE
        for hit in hits
    )


def open_vectors(index: SearchIndex, folder: Path, embedder: Embedder) -> VectorIndex | None:
    """Load the stored vectors, or create them. None means that the model is unavailable."""
    vectors = VectorIndex.load(folder, embedder.name)
    if vectors is not None or not index.texts:
        return vectors
    try:
        vectors = VectorIndex.build(embedder, index.texts)
    except EmbeddingError:
        return None
    vectors.save(folder)
    return vectors


def _searchable(scan: ScanEvidence) -> list[Evidence]:
    """Skip a route when its handler is there as well, because the handler shows more."""
    items = [e for e in scan.evidence.values() if e.chunk_type in SEARCHABLE]
    handlers = {(e.path, e.start_line) for e in items if e.chunk_type in {"function", "method"}}
    return [e for e in items if e.chunk_type != "route" or (e.path, e.start_line) not in handlers]


def _route_names(attributes: Mapping[str, object]) -> set[str]:
    return {str(attributes["path"])} if "handler" in attributes else set()


def _allowed(evidence: Evidence, only: SearchFilter | None) -> bool:
    if only is None:
        return True
    return (
        (only.language is None or evidence.language == only.language)
        and evidence.path.startswith(only.path_prefix)
        and (only.kind is None or evidence.chunk_type == only.kind)
    )


def _without_overlap(ranked: list[Hit], limit: int) -> list[Hit]:
    """Keep the best hit when several cover the same lines, such as a class and its method."""
    kept: list[Hit] = []
    for hit in ranked:
        item = hit.evidence
        overlaps = any(
            other.evidence.path == item.path
            and other.evidence.start_line <= item.end_line
            and item.start_line <= other.evidence.end_line
            for other in kept
        )
        if not overlaps:
            kept.append(hit)
        if len(kept) == limit:
            break
    return kept
