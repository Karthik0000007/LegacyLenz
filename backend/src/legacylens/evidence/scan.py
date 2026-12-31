"""Turn snapshot files into facts and citable evidence. Nothing here touches the database."""

from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace

from legacylens.analyzers.facts import Fact, ParseIssue, ParseResult
from legacylens.analyzers.java import analyze_java
from legacylens.analyzers.manifests import MANIFESTS
from legacylens.analyzers.python import analyze_python
from legacylens.analyzers.sql import analyze_sql
from legacylens.analyzers.typescript import (
    analyze_javascript,
    analyze_tsx,
    analyze_typescript,
)
from legacylens.core.types import Json
from legacylens.evidence.claims import content_hash, snippet
from legacylens.ingestion.secrets import SecretFinding, redact
from legacylens.ingestion.text import decode_source

EXTRACTOR_VERSION = "evidence/2"
MAX_CHUNK_LINES = 80
TEXT_CHUNK_LINES = 40

Analyzer = Callable[[str, str], ParseResult]
ANALYZERS: dict[str, Analyzer] = {
    "java": analyze_java,
    "javascript": analyze_javascript,
    "python": analyze_python,
    "sql": analyze_sql,
    "tsx": analyze_tsx,
    "typescript": analyze_typescript,
}


def find_analyzer(path: str, language: str | None) -> Analyzer | None:
    return MANIFESTS.get(path.rsplit("/", 1)[-1].lower()) or ANALYZERS.get(language or "")


@dataclass(frozen=True)
class Chunk:
    start_line: int
    end_line: int
    content_hash: str
    chunk_type: str


@dataclass(frozen=True)
class FileScan:
    path: str
    language: str | None
    # parsed, partial, failed, text_only or unreadable
    status: str
    encoding: str | None = None
    parser: str | None = None
    facts: list[Fact] = field(default_factory=list)
    chunks: list[Chunk] = field(default_factory=list)
    issues: list[ParseIssue] = field(default_factory=list)
    secrets: list[SecretFinding] = field(default_factory=list)

    @property
    def analyzable(self) -> bool:
        return find_analyzer(self.path, self.language) is not None

    def with_issues(self, issues: list[ParseIssue]) -> "FileScan":
        status = "partial" if self.status == "parsed" else self.status
        return replace(self, status=status, issues=[*self.issues, *issues]) if issues else self


def scan_file(path: str, language: str | None, data: bytes) -> FileScan:
    decoded = decode_source(data)
    if decoded is None:
        issue = ParseIssue("ENCODING_UNSUPPORTED", "The file is not readable text.")
        return FileScan(path, language, "unreadable", issues=[issue])
    text = decoded.text
    _, secrets = redact(text)

    analyzer = find_analyzer(path, language)
    if analyzer is None:
        return FileScan(
            path,
            language,
            "text_only",
            decoded.encoding,
            chunks=_text_chunks(text),
            secrets=secrets,
        )
    result = analyzer(path, text)
    # A file that cannot be parsed can still be cited as plain text.
    chunks = _fact_chunks(text, result.facts) or _text_chunks(text)
    return FileScan(
        path,
        language,
        result.status,
        decoded.encoding,
        result.parser,
        result.facts,
        chunks,
        result.issues,
        secrets,
    )


def _fact_chunks(text: str, facts: Iterable[Fact]) -> list[Chunk]:
    chunks: dict[tuple[int, int], Chunk] = {}
    for fact in facts:
        limit = TEXT_CHUNK_LINES if fact.kind == "module" else MAX_CHUNK_LINES
        end = min(fact.end_line, fact.start_line + limit - 1)
        body = snippet(text, fact.start_line, end)
        key = (fact.start_line, end)
        if body is not None and body.strip() and key not in chunks:
            chunks[key] = Chunk(*key, content_hash(body), fact.kind)
    return [chunks[key] for key in sorted(chunks)]


def _text_chunks(text: str) -> list[Chunk]:
    total = text.count("\n") + 1
    chunks: list[Chunk] = []
    for start in range(1, total + 1, TEXT_CHUNK_LINES):
        end = min(start + TEXT_CHUNK_LINES - 1, total)
        body = snippet(text, start, end)
        if body is not None and body.strip():
            chunks.append(Chunk(start, end, content_hash(body), "text"))
    return chunks


def summarize(scans: list[FileScan]) -> Json:
    """Coverage with denominators, so a partial scan can never look complete."""
    by_language: dict[str, Counter[str]] = {}
    for scan in scans:
        by_language.setdefault(scan.language or "unknown", Counter())[scan.status] += 1
    analyzable = [scan for scan in scans if scan.analyzable]
    return {
        "files_total": len(scans),
        "files_analyzable": len(analyzable),
        "files_parsed": sum(scan.status == "parsed" for scan in analyzable),
        "files_partial": sum(scan.status == "partial" for scan in analyzable),
        # Named one by one, so that documents can say what they do not cover.
        "not_fully_parsed": [
            {"path": scan.path, "status": scan.status}
            for scan in analyzable
            if scan.status != "parsed"
        ],
        "files_by_language": {name: dict(count) for name, count in sorted(by_language.items())},
        "facts_by_kind": dict(sorted(Counter(f.kind for s in scans for f in s.facts).items())),
        "encodings": dict(sorted(Counter(s.encoding for s in scans if s.encoding).items())),
        "issues": [
            {"path": s.path, "code": i.code, "message": i.message, "line": i.line}
            for s in scans
            for i in s.issues
        ],
        "secrets": [
            {"path": s.path, "rule": f.rule, "line": f.line} for s in scans for f in s.secrets
        ],
    }


def is_complete(summary: Json) -> bool:
    return bool(summary["files_analyzable"] == summary["files_parsed"] and not summary["issues"])
