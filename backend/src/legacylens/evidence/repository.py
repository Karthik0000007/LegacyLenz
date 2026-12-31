"""Load facts and evidence for one scan from the database."""

from dataclasses import dataclass
from functools import lru_cache

from sqlalchemy import select
from sqlalchemy.orm import Session

from legacylens.analyzers.facts import Fact
from legacylens.core.models import CodeFact, EvidenceChunk, Repository, ScanRun, SourceFile
from legacylens.core.storage import Storage
from legacylens.core.types import Json
from legacylens.evidence.claims import ClaimChecker, Evidence, LocatedFact, snippet
from legacylens.ingestion.secrets import redact
from legacylens.ingestion.text import decode_source


@dataclass(frozen=True)
class ScanEvidence:
    scan_run_id: str
    project_id: str
    facts: list[LocatedFact]
    evidence: dict[str, Evidence]
    checker: ClaimChecker
    source: "SnapshotReader"
    summary: Json

    @property
    def not_fully_parsed(self) -> list[dict[str, str]]:
        files: list[dict[str, str]] = self.summary["not_fully_parsed"]
        return files


class SnapshotReader:
    """Reads decoded source text from one immutable snapshot."""

    def __init__(self, storage: Storage, project_id: str, repository_id: str) -> None:
        self._storage = storage
        self._project_id = project_id
        self._repository_id = repository_id
        self.read = lru_cache(maxsize=256)(self._read)
        self._redacted = lru_cache(maxsize=256)(self._read_redacted)

    def _read(self, path: str) -> str | None:
        data = self._storage.read_file(self._project_id, self._repository_id, path)
        decoded = None if data is None else decode_source(data)
        return None if decoded is None else decoded.text

    def _read_redacted(self, path: str) -> str | None:
        text = self.read(path)
        return None if text is None else redact(text)[0]

    def redacted_snippet(self, path: str, start_line: int, end_line: int) -> str | None:
        """Text that is safe to show or send to a model.

        The whole file is redacted first, because a key block can start above the snippet.
        """
        text = self._redacted(path)
        return None if text is None else snippet(text, start_line, end_line)


def load_scan_evidence(session: Session, storage: Storage, scan_run_id: str) -> ScanEvidence:
    scan = session.get_one(ScanRun, scan_run_id)
    repository = session.get_one(Repository, scan.repository_id)
    facts = [
        LocatedFact(
            path,
            Fact(
                row.kind,
                row.name,
                row.qualified_name,
                row.start_line,
                row.end_line,
                row.attributes,
            ),
        )
        for row, path in session.execute(
            select(CodeFact, SourceFile.path)
            .join(SourceFile, SourceFile.id == CodeFact.file_id)
            .where(CodeFact.scan_run_id == scan_run_id)
            .order_by(SourceFile.path, CodeFact.start_line, CodeFact.kind, CodeFact.name)
        )
    ]
    evidence = {
        row.id: Evidence(
            row.id,
            scan_run_id,
            path,
            row.start_line,
            row.end_line,
            row.content_hash,
            row.chunk_type,
            language,
        )
        for row, path, language in session.execute(
            select(EvidenceChunk, SourceFile.path, SourceFile.language)
            .join(SourceFile, SourceFile.id == EvidenceChunk.file_id)
            .where(EvidenceChunk.scan_run_id == scan_run_id)
            .order_by(SourceFile.path, EvidenceChunk.start_line, EvidenceChunk.end_line)
        )
    }
    source = SnapshotReader(storage, repository.project_id, repository.id)
    checker = ClaimChecker(scan_run_id, evidence, facts, source.read)
    return ScanEvidence(
        scan_run_id=scan_run_id,
        project_id=repository.project_id,
        facts=facts,
        evidence=evidence,
        checker=checker,
        source=source,
        summary=scan.summary,
    )
