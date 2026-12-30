"""Durable job queue on PostgreSQL row locks.

A claim gives the worker a lease and a fresh token. If the worker dies, the lease expires
and another worker claims the job with a new token. Every later write checks the token, so
a slow worker that lost its lease cannot overwrite the new owner's results.

Callers own the transaction. Write a job's outputs in the same transaction as `complete`,
so both are saved or neither is.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import ColumnElement, and_, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from legacylens.core.models import Job, Json, new_id


class LeaseLostError(Exception):
    """Another worker owns this job now, or it is already finished."""


class IdempotencyConflictError(Exception):
    """The idempotency key was already used for a different request."""


@dataclass(frozen=True)
class ClaimedJob:
    id: str
    project_id: str
    job_type: str
    payload: Json
    attempt: int
    lease_token: str


def _now() -> ColumnElement[datetime]:
    # Unlike now(), this is not frozen at the start of the transaction.
    return func.clock_timestamp()


def enqueue(
    session: Session,
    project_id: str,
    job_type: str,
    payload: Json,
    *,
    idempotency_key: str | None = None,
    max_attempts: int = 3,
) -> Job:
    job_id = new_id("job")
    inserted = session.scalar(
        insert(Job)
        .values(
            id=job_id,
            project_id=project_id,
            job_type=job_type,
            payload=payload,
            idempotency_key=idempotency_key,
            max_attempts=max_attempts,
            created_at=_now(),
        )
        .on_conflict_do_nothing(index_elements=["project_id", "idempotency_key"])
        .returning(Job.id)
    )
    if inserted is not None:
        return session.get_one(Job, job_id)

    existing = session.scalars(
        select(Job).where(Job.project_id == project_id, Job.idempotency_key == idempotency_key)
    ).one()
    if existing.job_type != job_type or existing.payload != payload:
        raise IdempotencyConflictError(idempotency_key)
    return existing


def claim(session: Session, *, lease_seconds: int) -> ClaimedJob | None:
    """Claim the oldest available job, or return None when there is nothing to do."""
    _close_abandoned_jobs(session)
    expired = and_(Job.state == "running", Job.lease_until < _now())
    job = session.scalars(
        select(Job)
        .where(or_(Job.state == "queued", expired))
        .order_by(Job.created_at, Job.id)
        .limit(1)
        .with_for_update(skip_locked=True)
        .execution_options(populate_existing=True)
    ).one_or_none()
    if job is None:
        return None

    token = new_id("lse")
    attempt = job.attempts + 1
    session.execute(
        update(Job)
        .where(Job.id == job.id)
        .values(
            state="running",
            attempts=attempt,
            lease_token=token,
            lease_until=_now() + timedelta(seconds=lease_seconds),
            heartbeat_at=_now(),
        )
        .execution_options(synchronize_session=False)
    )
    return ClaimedJob(job.id, job.project_id, job.job_type, job.payload, attempt, token)


def _close_abandoned_jobs(session: Session) -> None:
    """Finish expired jobs that must not run again: cancelled, or out of attempts."""
    abandoned = session.scalars(
        select(Job)
        .where(
            Job.state == "running",
            Job.lease_until < _now(),
            or_(Job.cancel_requested, Job.attempts >= Job.max_attempts),
        )
        .with_for_update(skip_locked=True)
        .execution_options(populate_existing=True)
    ).all()
    for job in abandoned:
        if job.cancel_requested:
            _finish(session, job, "cancelled")
        else:
            _finish(session, job, "failed", error_code="WORKER_LOST")


def heartbeat(session: Session, claimed: ClaimedJob, *, lease_seconds: int) -> bool:
    """Extend the lease. Returns True when the job should stop because it was cancelled."""
    job = _owned(session, claimed)
    session.execute(
        update(Job)
        .where(Job.id == job.id)
        .values(lease_until=_now() + timedelta(seconds=lease_seconds), heartbeat_at=_now())
        .execution_options(synchronize_session=False)
    )
    return job.cancel_requested


def complete(session: Session, claimed: ClaimedJob, result: Json) -> None:
    _finish(session, _owned(session, claimed), "succeeded", result=result)


def cancel(session: Session, claimed: ClaimedJob) -> None:
    _finish(session, _owned(session, claimed), "cancelled")


def fail(session: Session, claimed: ClaimedJob, error_code: str, *, retryable: bool) -> None:
    job = _owned(session, claimed)
    if retryable and job.attempts < job.max_attempts and not job.cancel_requested:
        job.state = "queued"
        job.error_code = error_code
        job.lease_token = None
        job.lease_until = None
        session.flush()
        return
    _finish(session, job, "failed", error_code=error_code)


def request_cancel(session: Session, job_id: str) -> Job:
    """Cancel a queued job now, or ask the worker to stop a running one."""
    job = session.get_one(Job, job_id, with_for_update=True, populate_existing=True)
    if job.state == "queued":
        _finish(session, job, "cancelled")
    elif job.state == "running":
        job.cancel_requested = True
        session.flush()
    return job


def _owned(session: Session, claimed: ClaimedJob) -> Job:
    """Lock the job row and prove that this claim still owns it."""
    job = session.get(Job, claimed.id, with_for_update=True, populate_existing=True)
    if job is None or job.state != "running" or job.lease_token != claimed.lease_token:
        raise LeaseLostError(claimed.id)
    return job


def _finish(
    session: Session,
    job: Job,
    state: str,
    *,
    result: Json | None = None,
    error_code: str | None = None,
) -> None:
    session.execute(
        update(Job)
        .where(Job.id == job.id)
        .values(
            state=state,
            result=result,
            error_code=error_code,
            lease_token=None,
            lease_until=None,
            finished_at=_now(),
        )
        .execution_options(synchronize_session=False)
    )
    session.expire(job)
