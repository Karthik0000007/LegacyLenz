"""Review rules for generated documents.

An approved version never changes. Editing creates a new version, and every edited claim goes
through the claim checker again.
"""

from dataclasses import dataclass
from typing import Literal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from legacylens.core import audit
from legacylens.core.models import DocArtifact, DocClaim, Json, Project, ReviewDecision, User
from legacylens.evidence.claims import ClaimChecker
from legacylens.evidence.repository import ScanEvidence
from legacylens.generation.drafting import Draft, check_edit

Decision = Literal["approve", "reject", "request_changes"]
REVIEWER_ROLES = {"REVIEWER", "ADMIN"}
OPEN_STATES = {"draft", "in_review"}


class ReviewError(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class ClaimEdit:
    claim_id: str
    text_en: str
    text_ja: str
    evidence_ids: list[str]


def create_version(
    session: Session,
    *,
    project_id: str,
    scan_run_id: str,
    artifact_type: str,
    draft: Draft,
    artifact_id: str | None = None,
    job_id: str | None = None,
) -> DocArtifact:
    # Locking the project makes concurrent version numbers impossible.
    session.get_one(Project, project_id, with_for_update=True)
    latest = session.scalar(
        select(func.max(DocArtifact.version)).where(
            DocArtifact.project_id == project_id, DocArtifact.artifact_type == artifact_type
        )
    )
    _supersede(session, project_id, artifact_type, OPEN_STATES)
    artifact = DocArtifact(
        project_id=project_id,
        scan_run_id=scan_run_id,
        artifact_type=artifact_type,
        version=(latest or 0) + 1,
        body=draft.body,
        generation=draft.generation,
        job_id=job_id,
    )
    if artifact_id is not None:
        artifact.id = artifact_id
    session.add(artifact)
    session.flush()
    session.add_all(
        DocClaim(
            artifact_id=artifact.id,
            position=position,
            text_en=claim.text_en,
            text_ja=claim.text_ja,
            assertion=claim.assertion.model_dump() if claim.assertion else None,
            evidence_ids=claim.support.evidence_ids,
            support_status=claim.support.status,
            support_reason=claim.support.reason,
        )
        for position, claim in enumerate(draft.claims)
    )
    session.flush()
    return artifact


def claims_of(session: Session, artifact_id: str) -> list[DocClaim]:
    return list(
        session.scalars(
            select(DocClaim).where(DocClaim.artifact_id == artifact_id).order_by(DocClaim.position)
        )
    )


def approval_blockers(claims: list[DocClaim]) -> Json:
    """Claim ids that must be resolved before approval, grouped by reason."""
    return {
        "unverified": [c.id for c in claims if c.support_status == "unverified"],
        "unconfirmed": [
            c.id
            for c in claims
            if c.support_status == "partially_supported" and c.reviewer_status == "pending"
        ],
        "rejected": [c.id for c in claims if c.reviewer_status == "rejected"],
    }


def review_claim(
    session: Session, reviewer: User, artifact_id: str, claim_id: str, *, confirmed: bool
) -> DocClaim:
    artifact = _open_artifact(session, reviewer, artifact_id)
    claim = session.get(DocClaim, claim_id)
    if claim is None or claim.artifact_id != artifact.id:
        raise ReviewError("CLAIM_NOT_FOUND")
    if confirmed and claim.support_status == "unverified":
        raise ReviewError("CLAIM_UNVERIFIED")
    claim.reviewer_status = "confirmed" if confirmed else "rejected"
    artifact.status = "in_review"
    audit.record(
        session,
        "claim.confirmed" if confirmed else "claim.rejected",
        target_type="doc_claim",
        target_id=claim.id,
        project_id=artifact.project_id,
        actor_id=reviewer.id,
        details={"artifact_id": artifact.id, "version": artifact.version},
    )
    return claim


def decide(
    session: Session,
    reviewer: User,
    artifact_id: str,
    decision: Decision,
    note: str,
    checker: ClaimChecker,
) -> DocArtifact:
    artifact = _open_artifact(session, reviewer, artifact_id)
    if decision == "approve":
        claims = claims_of(session, artifact.id)
        if any(approval_blockers(claims).values()):
            raise ReviewError("REVIEW_REQUIRED")
        # Check the evidence once more, against the snapshot as it is now.
        if any(checker.check(c.evidence_ids, None).status == "unverified" for c in claims):
            raise ReviewError("EVIDENCE_STALE")
        _supersede(session, artifact.project_id, artifact.artifact_type, {"approved"})
        artifact.status = "approved"
    elif not note.strip():
        raise ReviewError("NOTE_REQUIRED")
    else:
        artifact.status = "rejected" if decision == "reject" else "draft"

    session.add(
        ReviewDecision(
            project_id=artifact.project_id,
            artifact_type=artifact.artifact_type,
            artifact_id=artifact.id,
            artifact_version=artifact.version,
            reviewer_id=reviewer.id,
            decision=decision,
            note=note.strip(),
        )
    )
    audit.record(
        session,
        f"document.{decision}",
        target_type="doc_artifact",
        target_id=artifact.id,
        project_id=artifact.project_id,
        actor_id=reviewer.id,
        details={"version": artifact.version, "artifact_type": artifact.artifact_type},
    )
    session.flush()
    return artifact


def edit(
    session: Session,
    editor: User,
    artifact_id: str,
    edits: list[ClaimEdit],
    removed: set[str],
    scan: ScanEvidence,
) -> DocArtifact:
    """Create a new draft with changed or removed claims. The original version is kept.

    Decisions on untouched claims carry over: the text, evidence and scan are the same ones the
    reviewer judged. A changed claim has to be reviewed again.
    """
    original = session.get_one(DocArtifact, artifact_id, with_for_update=True)
    if original.status == "superseded":
        raise ReviewError("ARTIFACT_SUPERSEDED")
    claims = claims_of(session, artifact_id)
    changes = {item.claim_id: item for item in edits}
    if not (changes.keys() | removed) <= {claim.id for claim in claims}:
        raise ReviewError("CLAIM_NOT_FOUND")

    original_status = original.status
    kept = [claim for claim in claims if claim.id not in removed]
    position = {claim.position: index for index, claim in enumerate(kept)}
    body = {
        **original.body,
        "sections": [
            {**section, "claims": [position[p] for p in section["claims"] if p in position]}
            for section in original.body["sections"]
        ],
    }
    artifact = create_version(
        session,
        project_id=original.project_id,
        scan_run_id=original.scan_run_id,
        artifact_type=original.artifact_type,
        draft=Draft(body=body, generation={**original.generation, "edited_from": original.id}),
    )
    for index, claim in enumerate(kept):
        change = changes.get(claim.id)
        copy = DocClaim(
            artifact_id=artifact.id,
            position=index,
            text_en=claim.text_en,
            text_ja=claim.text_ja,
            assertion=claim.assertion,
            evidence_ids=claim.evidence_ids,
            support_status=claim.support_status,
            support_reason=claim.support_reason,
            reviewer_status=claim.reviewer_status,
        )
        if change is not None:
            # Edited wording is free text, so it can no longer rest on the parsed fact.
            known = f"{claim.text_en}\n{claim.text_ja}"
            support = check_edit(
                scan,
                change.text_en,
                change.text_ja,
                change.evidence_ids,
                known if claim.support_status != "unverified" else "",
            )
            copy.text_en, copy.text_ja = change.text_en, change.text_ja
            copy.assertion = None
            copy.evidence_ids = support.evidence_ids
            copy.support_status, copy.support_reason = support.status, support.reason
            copy.reviewer_status = "pending"
        session.add(copy)
    audit.record(
        session,
        "document.edited",
        target_type="doc_artifact",
        target_id=artifact.id,
        project_id=artifact.project_id,
        actor_id=editor.id,
        details={
            "from_version": original.version,
            "from_status": original_status,
            "version": artifact.version,
            "edited": len(changes),
            "removed": len(removed),
        },
    )
    session.flush()
    return artifact


def _open_artifact(session: Session, reviewer: User, artifact_id: str) -> DocArtifact:
    if reviewer.role not in REVIEWER_ROLES or not reviewer.is_active:
        raise ReviewError("REVIEWER_ROLE_REQUIRED")
    artifact = session.get_one(DocArtifact, artifact_id, with_for_update=True)
    if artifact.status not in OPEN_STATES:
        raise ReviewError("ARTIFACT_CLOSED")
    return artifact


def _supersede(session: Session, project_id: str, artifact_type: str, states: set[str]) -> None:
    for artifact in session.scalars(
        select(DocArtifact).where(
            DocArtifact.project_id == project_id,
            DocArtifact.artifact_type == artifact_type,
            DocArtifact.status.in_(states),
        )
    ):
        artifact.status = "superseded"
    session.flush()
