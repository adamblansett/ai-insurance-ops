from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel


class IngestionJobOut(BaseModel):
    """Serialized asynchronous policy ingestion job status."""

    id: str
    job_type: str
    status: str
    filename: str
    policy_id: str | None
    requested_by: str
    progress_pct: int
    result: dict[str, Any]
    error_message: str | None
    created_at: datetime
    started_at: datetime | None
    completed_at: datetime | None


class WorkerScheduleOut(BaseModel):
    """Metadata describing a configured Celery Beat periodic maintenance task."""

    task_key: str
    schedule_name: str
    celery_task_name: str
    cron_expression: str
    interval_seconds: int
    queue: str
    description: str
    enabled: bool = True


class WorkerSchedulesOut(BaseModel):
    """Active worker execution configuration and registered Beat schedules."""

    execution_mode: str
    timezone: str
    broker_configured: bool
    schedules: list[WorkerScheduleOut]


class WorkerTaskRunIn(BaseModel):
    """Optional overrides when triggering a scheduled worker task manually."""

    mode: Literal["auto", "inline", "celery"] = "auto"


class WorkerTaskRunOut(BaseModel):
    """Execution or dispatch result for a scheduled worker task."""

    task_key: str
    celery_task_name: str
    execution_mode: str
    status: str
    celery_task_id: str | None = None
    duration_ms: float
    executed_at: datetime
    result: dict[str, Any]
