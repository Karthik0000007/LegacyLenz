"""Database schema. PostgreSQL is the source of truth for everything except file contents."""

from datetime import datetime
from uuid import uuid4

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from legacylens.core.types import Json as Json

CONVERSION_MODES = ("DETERMINISTIC", "LLM_SUGGESTED", "ENGINEER_SUPPLIED", "MANUAL_REQUIRED")


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid4().hex}"


def one_of(column: str, *values: str) -> CheckConstraint:
    allowed = ", ".join(f"'{value}'" for value in values)
    return CheckConstraint(f"{column} IN ({allowed})", name=f"{column}_allowed")


class Base(DeclarativeBase):
    type_annotation_map = {  # noqa: RUF012  # SQLAlchemy defines this attribute's type
        datetime: DateTime(timezone=True),
        Json: JSONB,
        list[str]: JSONB,
    }


class User(Base):
    __tablename__ = "users"
    __table_args__ = (one_of("role", "ADMIN", "REVIEWER", "VIEWER"),)

    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("usr"))
    email: Mapped[str] = mapped_column(String(320), unique=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    role: Mapped[str] = mapped_column(String(16))
    is_active: Mapped[bool] = mapped_column(default=True)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class Project(Base):
    __tablename__ = "projects"
    __table_args__ = (one_of("status", "active", "archived", "deleting", "deleted"),)

    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("prj"))
    name: Mapped[str] = mapped_column(String(200))
    description: Mapped[str] = mapped_column(Text, default="")
    owner_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    status: Mapped[str] = mapped_column(String(16), default="active")
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    deleted_at: Mapped[datetime | None]


class ProjectMember(Base):
    __tablename__ = "project_members"
    __table_args__ = (one_of("access", "read", "write"),)

    project_id: Mapped[str] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True
    )
    user_id: Mapped[str] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    access: Mapped[str] = mapped_column(String(8))


class Repository(Base):
    """One immutable imported snapshot."""

    __tablename__ = "repositories"

    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("rep"))
    project_id: Mapped[str] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), index=True
    )
    snapshot_hash: Mapped[str] = mapped_column(String(64))
    storage_path: Mapped[str] = mapped_column(String(255))
    source_type: Mapped[str] = mapped_column(String(16), default="zip")
    manifest: Mapped[Json]
    imported_at: Mapped[datetime] = mapped_column(server_default=func.now())


class SourceFile(Base):
    __tablename__ = "source_files"
    __table_args__ = (UniqueConstraint("repository_id", "path"),)

    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("fil"))
    repository_id: Mapped[str] = mapped_column(ForeignKey("repositories.id", ondelete="CASCADE"))
    path: Mapped[str] = mapped_column(Text)
    content_hash: Mapped[str] = mapped_column(String(64))
    language: Mapped[str | None] = mapped_column(String(32))
    size_bytes: Mapped[int] = mapped_column(BigInteger)


class ScanRun(Base):
    __tablename__ = "scan_runs"
    __table_args__ = (one_of("status", "running", "succeeded", "partial", "failed"),)

    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("scn"))
    repository_id: Mapped[str] = mapped_column(
        ForeignKey("repositories.id", ondelete="CASCADE"), index=True
    )
    # One job produces at most one scan, so a retried job cannot create a duplicate.
    job_id: Mapped[str] = mapped_column(String(40), unique=True)
    status: Mapped[str] = mapped_column(String(16), default="running")
    parser_versions: Mapped[Json]
    summary: Mapped[Json]
    started_at: Mapped[datetime] = mapped_column(server_default=func.now())
    finished_at: Mapped[datetime | None]


class CodeFact(Base):
    """Something a parser established: a symbol, import, route, table, column or reference."""

    __tablename__ = "code_facts"
    __table_args__ = (Index("ix_code_facts_lookup", "scan_run_id", "kind", "qualified_name"),)

    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("fct"))
    scan_run_id: Mapped[str] = mapped_column(ForeignKey("scan_runs.id", ondelete="CASCADE"))
    file_id: Mapped[str] = mapped_column(ForeignKey("source_files.id", ondelete="CASCADE"))
    kind: Mapped[str] = mapped_column(String(32))
    name: Mapped[str] = mapped_column(Text)
    qualified_name: Mapped[str] = mapped_column(Text)
    start_line: Mapped[int]
    end_line: Mapped[int]
    attributes: Mapped[Json]


class EvidenceChunk(Base):
    __tablename__ = "evidence_chunks"
    __table_args__ = (
        CheckConstraint("start_line >= 1 AND end_line >= start_line", name="line_range_valid"),
    )

    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("ev"))
    scan_run_id: Mapped[str] = mapped_column(
        ForeignKey("scan_runs.id", ondelete="CASCADE"), index=True
    )
    file_id: Mapped[str] = mapped_column(ForeignKey("source_files.id", ondelete="CASCADE"))
    start_line: Mapped[int]
    end_line: Mapped[int]
    content_hash: Mapped[str] = mapped_column(String(64))
    chunk_type: Mapped[str] = mapped_column(String(32))
    extractor_version: Mapped[str] = mapped_column(String(64))
    vector_ref: Mapped[int | None]


class DocArtifact(Base):
    __tablename__ = "doc_artifacts"
    __table_args__ = (
        one_of("status", "draft", "in_review", "approved", "rejected", "superseded"),
        UniqueConstraint("project_id", "artifact_type", "version"),
    )

    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("doc"))
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))
    scan_run_id: Mapped[str] = mapped_column(ForeignKey("scan_runs.id", ondelete="CASCADE"))
    job_id: Mapped[str | None] = mapped_column(String(40), unique=True)
    artifact_type: Mapped[str] = mapped_column(String(32))
    version: Mapped[int]
    status: Mapped[str] = mapped_column(String(16), default="draft")
    body: Mapped[Json]
    generation: Mapped[Json]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class DocClaim(Base):
    __tablename__ = "doc_claims"
    __table_args__ = (
        one_of("support_status", "supported", "partially_supported", "unverified"),
        one_of("reviewer_status", "pending", "confirmed", "rejected"),
    )

    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("clm"))
    artifact_id: Mapped[str] = mapped_column(
        ForeignKey("doc_artifacts.id", ondelete="CASCADE"), index=True
    )
    position: Mapped[int]
    text_en: Mapped[str] = mapped_column(Text)
    text_ja: Mapped[str] = mapped_column(Text, default="")
    assertion: Mapped[Json | None]
    evidence_ids: Mapped[list[str]]
    support_status: Mapped[str] = mapped_column(String(24))
    support_reason: Mapped[str] = mapped_column(String(64))
    reviewer_status: Mapped[str] = mapped_column(String(16), default="pending")


class ReviewDecision(Base):
    __tablename__ = "review_decisions"
    __table_args__ = (one_of("decision", "approve", "reject", "request_changes"),)

    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("rev"))
    project_id: Mapped[str] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), index=True
    )
    artifact_type: Mapped[str] = mapped_column(String(32))
    artifact_id: Mapped[str] = mapped_column(String(40), index=True)
    artifact_version: Mapped[int]
    reviewer_id: Mapped[str] = mapped_column(ForeignKey("users.id"))
    decision: Mapped[str] = mapped_column(String(16))
    note: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class Question(Base):
    """A question about one scan, with a cited answer or the reason why there is none."""

    __tablename__ = "questions"
    __table_args__ = (one_of("status", "pending", "answered", "abstained"),)

    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("que"))
    project_id: Mapped[str] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), index=True
    )
    scan_run_id: Mapped[str] = mapped_column(
        ForeignKey("scan_runs.id", ondelete="CASCADE"), index=True
    )
    job_id: Mapped[str] = mapped_column(String(40))
    asked_by: Mapped[str] = mapped_column(String(40))
    text: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16), default="pending")
    reason: Mapped[str | None] = mapped_column(String(64))
    # Statements with their evidence, the sources found and how the answer was generated.
    answer: Mapped[Json | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class MigrationRun(Base):
    """One conversion of the SQL scripts in a snapshot."""

    __tablename__ = "migration_runs"
    __table_args__ = (one_of("status", "converted", "validated"),)

    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("mig"))
    project_id: Mapped[str] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), index=True
    )
    repository_id: Mapped[str] = mapped_column(ForeignKey("repositories.id", ondelete="CASCADE"))
    job_id: Mapped[str] = mapped_column(String(40), unique=True)
    source_dialect: Mapped[str] = mapped_column(String(16))
    target_dialect: Mapped[str] = mapped_column(String(16))
    status: Mapped[str] = mapped_column(String(16), default="converted")
    tool_versions: Mapped[Json]
    # Databases, test data and time of the last validation.
    validation: Mapped[Json | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class SqlArtifact(Base):
    """One version of a converted script. The statements are in a file at candidate_path."""

    __tablename__ = "sql_artifacts"
    __table_args__ = (
        one_of("conversion_mode", *CONVERSION_MODES),
        one_of("status", "converted", "validated", "failed", "approved", "rejected", "superseded"),
        UniqueConstraint("migration_run_id", "source_path", "version"),
    )

    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("sql"))
    migration_run_id: Mapped[str] = mapped_column(
        ForeignKey("migration_runs.id", ondelete="CASCADE")
    )
    source_path: Mapped[str] = mapped_column(Text)
    version: Mapped[int] = mapped_column(default=1)
    source_hash: Mapped[str] = mapped_column(String(64))
    candidate_path: Mapped[str] = mapped_column(String(255))
    candidate_hash: Mapped[str] = mapped_column(String(64))
    conversion_mode: Mapped[str] = mapped_column(String(24))
    status: Mapped[str] = mapped_column(String(16), default="converted")
    statement_count: Mapped[int]
    validation: Mapped[Json | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class SqlSuggestion(Base):
    """A candidate from the language model. It has no effect until an engineer accepts it."""

    __tablename__ = "sql_suggestions"
    __table_args__ = (one_of("status", "pending", "proposed", "invalid", "accepted"),)

    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("sug"))
    artifact_id: Mapped[str] = mapped_column(
        ForeignKey("sql_artifacts.id", ondelete="CASCADE"), index=True
    )
    statement: Mapped[int]
    job_id: Mapped[str] = mapped_column(String(40))
    status: Mapped[str] = mapped_column(String(16), default="pending")
    target_sql: Mapped[str] = mapped_column(Text, default="")
    explanation: Mapped[str] = mapped_column(Text, default="")
    # Rules that an invalid candidate breaks.
    problems: Mapped[list[str]]
    generation: Mapped[Json]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class QualityFinding(Base):
    """A finding of the converter, a scanner or an imported report."""

    __tablename__ = "quality_findings"
    __table_args__ = (
        one_of("severity", "blocker", "warning", "info"),
        one_of("status", "open", "resolved", "accepted"),
        Index("ix_quality_findings_run", "project_id", "run_id"),
    )

    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("fnd"))
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))
    run_id: Mapped[str] = mapped_column(String(40))
    artifact_id: Mapped[str | None] = mapped_column(String(40), index=True)
    tool: Mapped[str] = mapped_column(String(32))
    rule_id: Mapped[str] = mapped_column(String(128))
    severity: Mapped[str] = mapped_column(String(16))
    file_path: Mapped[str] = mapped_column(Text)
    line: Mapped[int | None]
    message: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16), default="open")
    details: Mapped[Json]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class ReportImport(Base):
    """A scanner report for one scan. Importing the same tool again replaces its findings."""

    __tablename__ = "report_imports"
    __table_args__ = (UniqueConstraint("scan_run_id", "tool"),)

    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("rpt"))
    scan_run_id: Mapped[str] = mapped_column(ForeignKey("scan_runs.id", ondelete="CASCADE"))
    tool: Mapped[str] = mapped_column(String(32))
    report_hash: Mapped[str] = mapped_column(String(64))
    finding_count: Mapped[int]
    # Findings about files that are not in the snapshot.
    unmatched_count: Mapped[int]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class Job(Base):
    __tablename__ = "jobs"
    __table_args__ = (
        one_of("state", "queued", "running", "succeeded", "failed", "cancelled"),
        UniqueConstraint("project_id", "idempotency_key"),
        Index(
            "ix_jobs_claimable",
            "created_at",
            postgresql_where=text("state IN ('queued', 'running')"),
        ),
    )

    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("job"))
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))
    job_type: Mapped[str] = mapped_column(String(32))
    state: Mapped[str] = mapped_column(String(16), default="queued")
    attempts: Mapped[int] = mapped_column(default=0)
    max_attempts: Mapped[int] = mapped_column(default=3)
    # A new token is issued on every claim. Only its holder may finish the job.
    lease_token: Mapped[str | None] = mapped_column(String(40))
    lease_until: Mapped[datetime | None]
    heartbeat_at: Mapped[datetime | None]
    cancel_requested: Mapped[bool] = mapped_column(default=False)
    idempotency_key: Mapped[str | None] = mapped_column(String(128))
    payload: Mapped[Json]
    result: Mapped[Json | None]
    error_code: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    finished_at: Mapped[datetime | None]


class AuditEvent(Base):
    """Append-only. A database trigger rejects updates and deletes.

    Ids are stored without foreign keys so the trail survives deletion of a project.
    """

    __tablename__ = "audit_events"
    __table_args__ = (Index("ix_audit_events_project", "project_id", "created_at"),)

    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("aud"))
    project_id: Mapped[str | None] = mapped_column(String(40))
    actor_id: Mapped[str | None] = mapped_column(String(40))
    action: Mapped[str] = mapped_column(String(64))
    target_type: Mapped[str] = mapped_column(String(32))
    target_id: Mapped[str] = mapped_column(String(40))
    details: Mapped[Json]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
