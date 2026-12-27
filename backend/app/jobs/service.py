import base64
import time
from datetime import timedelta
from typing import Any

import structlog
from fastapi import BackgroundTasks, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.audit.service import record_audit_event, verify_audit_chain
from app.core.auth import Actor
from app.core.config import Settings
from app.core.telemetry import record_worker_run, set_audit_chain_health
from app.db.base import utcnow
from app.db.models import ApprovalRequest, Claim, CoverageVerification, IngestionJob, Policy
from app.intake.service import ingest_uploaded_policy_file
from app.jobs.celery_app import BEAT_SCHEDULE_BY_KEY, BEAT_SCHEDULE_SPECS, get_celery_app
from app.jobs.schemas import (
    IngestionJobOut,
    WorkerScheduleOut,
    WorkerSchedulesOut,
    WorkerTaskRunOut,
)
from app.llm.router import LLMRouter

logger = structlog.get_logger(__name__)


def serialize_job(job: IngestionJob) -> IngestionJobOut:
    return IngestionJobOut(
        id=job.id,
        job_type=job.job_type,
        status=job.status,
        filename=job.filename,
        policy_id=job.policy_id,
        requested_by=job.requested_by,
        progress_pct=job.progress_pct,
        result=job.result_json,
        error_message=job.error_message,
        created_at=job.created_at,
        started_at=job.started_at,
        completed_at=job.completed_at,
    )


async def create_ingestion_job(
    db: AsyncSession,
    *,
    filename: str,
    actor: Actor,
) -> IngestionJob:
    """Create and persist a queued ingestion job record."""
    job = IngestionJob(
        job_type="policy_upload",
        status="queued",
        filename=filename,
        requested_by=actor.email,
        progress_pct=0,
        result_json={},
    )
    db.add(job)
    await db.commit()
    await db.refresh(job)
    return job


async def execute_ingestion_job(
    *,
    job_id: str,
    filename: str,
    data: bytes,
    actor: Actor,
    session_factory: async_sessionmaker[AsyncSession],
    llm_router: LLMRouter,
    settings: Settings,
) -> IngestionJob:
    """Execute background policy ingestion and persist completion or failure state."""
    started = time.monotonic()
    mode = "celery" if actor.auth_method == "celery_worker" else "inline"
    async with session_factory() as session:
        job = await session.get(IngestionJob, job_id)
        if job is None:
            raise RuntimeError(f"Ingestion job '{job_id}' not found.")
        job.status = "running"
        job.progress_pct = 25
        job.started_at = utcnow()
        await session.commit()

        try:
            policy = await ingest_uploaded_policy_file(
                session,
                filename=filename,
                data=data,
                actor=actor,
                llm_router=llm_router,
                settings=settings,
            )
            job.status = "completed"
            job.progress_pct = 100
            job.policy_id = policy.id
            job.completed_at = utcnow()
            job.result_json = {
                "policy_id": policy.id,
                "policy_number": policy.policy_number,
                "clause_count": len(policy.clauses),
            }
            await session.commit()
            await session.refresh(job)
            record_worker_run(
                task_key="policy_ingestion",
                mode=mode,
                status="completed",
                duration_seconds=time.monotonic() - started,
            )
            return job
        except Exception as exc:
            await session.rollback()
            refreshed = await session.get(IngestionJob, job_id)
            if refreshed is None:
                raise
            refreshed.status = "failed"
            refreshed.progress_pct = 100
            refreshed.completed_at = utcnow()
            refreshed.error_message = str(exc)
            await session.commit()
            await session.refresh(refreshed)
            record_worker_run(
                task_key="policy_ingestion",
                mode=mode,
                status="failed",
                duration_seconds=time.monotonic() - started,
            )
            logger.warning("ingestion_job_failed", job_id=job_id, error=str(exc))
            return refreshed


def dispatch_policy_upload_job(
    *,
    background_tasks: BackgroundTasks,
    job_id: str,
    filename: str,
    data: bytes,
    actor: Actor,
    session_factory: async_sessionmaker[AsyncSession],
    llm_router: LLMRouter,
    settings: Settings,
) -> None:
    """Dispatch background policy upload via FastAPI BackgroundTasks or Celery."""
    if settings.task_execution_mode == "celery":
        celery_app = get_celery_app(settings)
        encoded = base64.b64encode(data).decode("ascii")
        celery_app.send_task(
            "app.jobs.ingest_policy_document",
            args=[job_id, filename, encoded, actor.email, actor.role],
        )
        return

    background_tasks.add_task(
        execute_ingestion_job,
        job_id=job_id,
        filename=filename,
        data=data,
        actor=actor,
        session_factory=session_factory,
        llm_router=llm_router,
        settings=settings,
    )


def list_worker_schedules(settings: Settings) -> WorkerSchedulesOut:
    """Return configured Celery Beat periodic maintenance schedules and runtime mode."""
    schedules = [
        WorkerScheduleOut(
            task_key=spec.task_key,
            schedule_name=spec.schedule_name,
            celery_task_name=spec.celery_task_name,
            cron_expression=spec.cron_expression,
            interval_seconds=spec.interval_seconds,
            queue=spec.queue,
            description=spec.description,
            enabled=True,
        )
        for spec in BEAT_SCHEDULE_SPECS
    ]
    return WorkerSchedulesOut(
        execution_mode=settings.task_execution_mode,
        timezone="UTC",
        broker_configured=bool(settings.celery_broker_url.strip()),
        schedules=schedules,
    )


async def _execute_siu_triage_sweep(
    session: AsyncSession,
    *,
    settings: Settings,
    actor: Actor,
) -> dict[str, Any]:
    claims = list((await session.execute(select(Claim))).scalars().all())
    pending_siu_approvals = list(
        (
            await session.execute(
                select(ApprovalRequest).where(
                    ApprovalRequest.entity_type == "siu_referral",
                    ApprovalRequest.status == "pending",
                )
            )
        )
        .scalars()
        .all()
    )
    high_risk = [c for c in claims if c.fraud_score >= settings.fraud_siu_threshold]
    siu_queue = [c for c in claims if c.adjuster_queue == "siu_investigation"]
    unescalated = [
        c.claim_number
        for c in high_risk
        if c.adjuster_queue != "siu_investigation" and c.triage_status != "siu_referred"
    ]
    summary: dict[str, Any] = {
        "claims_scanned": len(claims),
        "siu_high_risk_claims": len(high_risk),
        "siu_queue_claims": len(siu_queue),
        "pending_siu_approvals": len(pending_siu_approvals),
        "unescalated_high_risk_claims": unescalated,
        "fraud_siu_threshold": settings.fraud_siu_threshold,
    }
    await record_audit_event(
        session,
        event_type="worker.siu_triage_sweep",
        actor=actor,
        entity_type="worker_task",
        entity_id="siu_triage_sweep",
        action="completed",
        details=summary,
    )
    await session.commit()
    return summary


async def _execute_policy_renewal_coverage_audit(
    session: AsyncSession,
    *,
    actor: Actor,
) -> dict[str, Any]:
    policies = list((await session.execute(select(Policy))).scalars().all())
    claims = list((await session.execute(select(Claim))).scalars().all())
    verified_claim_ids = set(
        (await session.execute(select(CoverageVerification.claim_id))).scalars().all()
    )

    today = utcnow().date()
    renewal_horizon = today + timedelta(days=60)
    expired_active: list[str] = []
    expiring_soon: list[str] = []
    for pol in policies:
        if pol.status.lower() != "active":
            continue
        if pol.expiration_date < today:
            expired_active.append(pol.policy_number)
        elif pol.expiration_date <= renewal_horizon:
            expiring_soon.append(pol.policy_number)

    unverified_claims = [c.claim_number for c in claims if c.id not in verified_claim_ids]
    summary: dict[str, Any] = {
        "policies_audited": len(policies),
        "expired_but_active_policies": expired_active,
        "expiring_within_60d_policies": expiring_soon,
        "claims_audited": len(claims),
        "claims_missing_coverage_verification": unverified_claims,
    }
    await record_audit_event(
        session,
        event_type="worker.policy_renewal_coverage_audit",
        actor=actor,
        entity_type="worker_task",
        entity_id="policy_renewal_coverage_audit",
        action="completed",
        details=summary,
    )
    await session.commit()
    return summary


async def _execute_audit_chain_verification(
    session: AsyncSession,
    *,
    actor: Actor,
) -> dict[str, Any]:
    check = await verify_audit_chain(session)
    total_events = check.total_events
    if check.valid:
        await record_audit_event(
            session,
            event_type="worker.audit_chain_verification",
            actor=actor,
            entity_type="audit_ledger",
            entity_id="sha256_chain",
            action="verified",
            details={
                "verified_events": check.total_events,
                "head_hash": check.head_hash,
            },
        )
        await session.commit()
        total_events += 1

    set_audit_chain_health(valid=check.valid, total_events=total_events)
    return {
        "valid": check.valid,
        "total_events": total_events,
        "head_hash": check.head_hash,
        "broken_sequence_no": check.broken_sequence_no,
        "message": check.message,
    }


async def run_scheduled_worker_task(
    *,
    task_key: str,
    session_factory: async_sessionmaker[AsyncSession],
    settings: Settings,
    actor: Actor,
    execution_mode: str = "inline",
) -> WorkerTaskRunOut:
    """Execute a registered periodic worker task immediately against the database."""
    spec = BEAT_SCHEDULE_BY_KEY.get(task_key)
    if spec is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=(
                f"Unknown worker task '{task_key}'. "
                f"Available tasks: {', '.join(BEAT_SCHEDULE_BY_KEY)}."
            ),
        )

    started = time.monotonic()
    try:
        async with session_factory() as session:
            if task_key == "siu_triage_sweep":
                result = await _execute_siu_triage_sweep(
                    session, settings=settings, actor=actor
                )
            elif task_key == "policy_renewal_coverage_audit":
                result = await _execute_policy_renewal_coverage_audit(
                    session, actor=actor
                )
            elif task_key == "audit_chain_verification":
                result = await _execute_audit_chain_verification(session, actor=actor)
            else:  # pragma: no cover - guarded by BEAT_SCHEDULE_BY_KEY lookup
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Unknown worker task '{task_key}'.",
                )
    except HTTPException:
        raise
    except Exception:
        record_worker_run(
            task_key=task_key,
            mode=execution_mode,
            status="failed",
            duration_seconds=time.monotonic() - started,
        )
        raise

    elapsed = time.monotonic() - started
    record_worker_run(
        task_key=task_key,
        mode=execution_mode,
        status="completed",
        duration_seconds=elapsed,
    )
    return WorkerTaskRunOut(
        task_key=spec.task_key,
        celery_task_name=spec.celery_task_name,
        execution_mode=execution_mode,
        status="completed",
        celery_task_id=None,
        duration_ms=round(elapsed * 1000.0, 2),
        executed_at=utcnow(),
        result=result,
    )


async def dispatch_scheduled_worker_task(
    *,
    task_key: str,
    mode: str,
    session_factory: async_sessionmaker[AsyncSession],
    settings: Settings,
    actor: Actor,
) -> WorkerTaskRunOut:
    """Run a scheduled worker task inline or enqueue it to Celery."""
    spec = BEAT_SCHEDULE_BY_KEY.get(task_key)
    if spec is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=(
                f"Unknown worker task '{task_key}'. "
                f"Available tasks: {', '.join(BEAT_SCHEDULE_BY_KEY)}."
            ),
        )

    effective_mode = settings.task_execution_mode if mode == "auto" else mode
    if effective_mode == "celery":
        started = time.monotonic()
        celery_app = get_celery_app(settings)
        async_result = celery_app.send_task(
            spec.celery_task_name,
            kwargs={"actor_email": actor.email, "actor_role": actor.role},
            queue=spec.queue,
        )
        elapsed = time.monotonic() - started
        record_worker_run(
            task_key=task_key,
            mode="celery",
            status="queued",
            duration_seconds=elapsed,
        )
        return WorkerTaskRunOut(
            task_key=spec.task_key,
            celery_task_name=spec.celery_task_name,
            execution_mode="celery",
            status="queued",
            celery_task_id=str(async_result.id),
            duration_ms=round(elapsed * 1000.0, 2),
            executed_at=utcnow(),
            result={"queue": spec.queue},
        )

    return await run_scheduled_worker_task(
        task_key=task_key,
        session_factory=session_factory,
        settings=settings,
        actor=actor,
        execution_mode="inline",
    )
