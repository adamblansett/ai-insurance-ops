from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import Actor, get_current_actor, require_roles
from app.core.config import Settings, get_settings
from app.db.models import IngestionJob
from app.db.session import ensure_db_initialized, get_db
from app.jobs.schemas import (
    IngestionJobOut,
    WorkerSchedulesOut,
    WorkerTaskRunIn,
    WorkerTaskRunOut,
)
from app.jobs.service import (
    dispatch_scheduled_worker_task,
    list_worker_schedules,
    serialize_job,
)

router = APIRouter(prefix="/jobs", tags=["jobs"])
workers_router = APIRouter(prefix="/workers", tags=["workers"])


def _resolve_settings(request: Request, fallback: Settings) -> Settings:
    app_cfg = getattr(request.app.state, "settings", None)
    return app_cfg if isinstance(app_cfg, Settings) else fallback


@router.get("", response_model=list[IngestionJobOut])
async def list_jobs(
    limit: int = Query(default=25, ge=1, le=100),
    _: Actor = Depends(get_current_actor),
    db: AsyncSession = Depends(get_db),
) -> list[IngestionJobOut]:
    """List recent asynchronous policy ingestion jobs."""
    stmt = select(IngestionJob).order_by(IngestionJob.created_at.desc()).limit(limit)
    rows = (await db.execute(stmt)).scalars().all()
    return [serialize_job(row) for row in rows]


@router.get("/{job_id}", response_model=IngestionJobOut)
async def get_job(
    job_id: str,
    _: Actor = Depends(get_current_actor),
    db: AsyncSession = Depends(get_db),
) -> IngestionJobOut:
    """Fetch status and result metadata for a single asynchronous ingestion job."""
    job = await db.get(IngestionJob, job_id)
    if job is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Ingestion job '{job_id}' not found.",
        )
    return serialize_job(job)


@workers_router.get("/schedules", response_model=WorkerSchedulesOut)
async def get_worker_schedules(
    request: Request,
    _: Actor = Depends(get_current_actor),
    settings: Settings = Depends(get_settings),
) -> WorkerSchedulesOut:
    """List configured Celery Beat periodic maintenance schedules and worker mode."""
    cfg = _resolve_settings(request, settings)
    return list_worker_schedules(cfg)


@workers_router.post("/tasks/{task_key}/run", response_model=WorkerTaskRunOut)
async def trigger_worker_task(
    task_key: str,
    request: Request,
    payload: WorkerTaskRunIn | None = Body(default=None),
    actor: Actor = Depends(require_roles("claims_manager", "admin")),
    settings: Settings = Depends(get_settings),
) -> WorkerTaskRunOut:
    """Trigger a scheduled insurance-ops worker task inline or via Celery."""
    await ensure_db_initialized(request.app)
    cfg = _resolve_settings(request, settings)
    requested_mode = payload.mode if payload is not None else "auto"
    return await dispatch_scheduled_worker_task(
        task_key=task_key.strip(),
        mode=requested_mode,
        session_factory=request.app.state.session_factory,
        settings=cfg,
        actor=actor,
    )
