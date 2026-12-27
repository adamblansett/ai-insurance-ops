import asyncio
import base64
from dataclasses import dataclass
from typing import Any

from app.core.auth import Actor
from app.core.config import Settings, get_settings
from app.db.session import build_engine, build_session_factory
from app.llm.router import LLMRouter


@dataclass(frozen=True)
class ScheduledTaskSpec:
    """Declarative specification for a periodic Celery Beat insurance operations task."""

    task_key: str
    schedule_name: str
    celery_task_name: str
    cron_expression: str
    interval_seconds: int
    queue: str
    description: str
    crontab_kwargs: dict[str, str]


BEAT_SCHEDULE_SPECS: tuple[ScheduledTaskSpec, ...] = (
    ScheduledTaskSpec(
        task_key="siu_triage_sweep",
        schedule_name="siu-triage-sweep",
        celery_task_name="app.jobs.siu_triage_sweep",
        cron_expression="*/30 * * * *",
        interval_seconds=1800,
        queue="insurance_ops",
        description=(
            "Scan open FNOL claims for high-risk SIU fraud scores, unescalated queues, "
            "and pending SIU referral approvals."
        ),
        crontab_kwargs={"minute": "*/30"},
    ),
    ScheduledTaskSpec(
        task_key="policy_renewal_coverage_audit",
        schedule_name="policy-renewal-coverage-audit",
        celery_task_name="app.jobs.policy_renewal_coverage_audit",
        cron_expression="0 2 * * *",
        interval_seconds=86400,
        queue="insurance_ops",
        description=(
            "Audit active policies expiring within 60 days and identify open claims "
            "lacking citation-grounded coverage verification."
        ),
        crontab_kwargs={"minute": "0", "hour": "2"},
    ),
    ScheduledTaskSpec(
        task_key="audit_chain_verification",
        schedule_name="audit-chain-verification",
        celery_task_name="app.jobs.audit_chain_verification",
        cron_expression="0 * * * *",
        interval_seconds=3600,
        queue="audit_compliance",
        description=(
            "Verify cryptographic SHA-256 hash-chain integrity across the immutable "
            "audit ledger and refresh Prometheus audit-chain health gauges."
        ),
        crontab_kwargs={"minute": "0"},
    ),
)

BEAT_SCHEDULE_BY_KEY: dict[str, ScheduledTaskSpec] = {
    spec.task_key: spec for spec in BEAT_SCHEDULE_SPECS
}

_CELERY_APP: Any = None


def reset_celery_app() -> None:
    """Clear the cached Celery application instance (useful for deterministic tests)."""
    global _CELERY_APP
    _CELERY_APP = None


def _run_scheduled_task_in_worker(
    *,
    task_key: str,
    cfg: Settings,
    actor_email: str,
    actor_role: str,
) -> dict[str, Any]:
    from app.jobs.service import run_scheduled_worker_task

    actor = Actor(
        email=actor_email,
        role=actor_role,  # type: ignore[arg-type]
        auth_method="celery_worker",
    )
    engine = build_engine(cfg.database_url)
    session_factory = build_session_factory(engine)

    async def _run() -> dict[str, Any]:
        try:
            outcome = await run_scheduled_worker_task(
                task_key=task_key,
                session_factory=session_factory,
                settings=cfg,
                actor=actor,
                execution_mode="celery",
            )
            return outcome.model_dump(mode="json")
        finally:
            await engine.dispose()

    return asyncio.run(_run())


def get_celery_app(settings: Settings | None = None) -> Any:
    """Lazily construct a Celery app with Beat schedules when worker extras are installed."""
    global _CELERY_APP
    if _CELERY_APP is not None and settings is None:
        return _CELERY_APP

    try:
        from celery import Celery
        from celery.schedules import crontab
    except ImportError as exc:
        raise RuntimeError(
            "Celery worker extra is not installed. Run `pip install -e '.[worker]'` "
            "or set TASK_EXECUTION_MODE=inline."
        ) from exc

    cfg = settings or get_settings()
    app = Celery(
        "ai_insurance_ops",
        broker=cfg.celery_broker_url,
        backend=cfg.celery_result_backend,
    )
    app.conf.task_serializer = "json"
    app.conf.result_serializer = "json"
    app.conf.accept_content = ["json"]
    app.conf.timezone = "UTC"
    app.conf.enable_utc = True
    app.conf.beat_schedule = {
        spec.schedule_name: {
            "task": spec.celery_task_name,
            "schedule": crontab(**spec.crontab_kwargs),
            "options": {"queue": spec.queue},
        }
        for spec in BEAT_SCHEDULE_SPECS
    }

    @app.task(name="app.jobs.ingest_policy_document")
    def ingest_policy_document_task(
        job_id: str,
        filename: str,
        data_b64: str,
        actor_email: str,
        actor_role: str,
    ) -> dict[str, Any]:
        from app.jobs.service import execute_ingestion_job

        raw_bytes = base64.b64decode(data_b64.encode("ascii"))
        actor = Actor(
            email=actor_email,
            role=actor_role,  # type: ignore[arg-type]
            auth_method="celery_worker",
        )
        engine = build_engine(cfg.database_url)
        session_factory = build_session_factory(engine)
        llm_router = LLMRouter(cfg)

        async def _run() -> dict[str, Any]:
            try:
                job = await execute_ingestion_job(
                    job_id=job_id,
                    filename=filename,
                    data=raw_bytes,
                    actor=actor,
                    session_factory=session_factory,
                    llm_router=llm_router,
                    settings=cfg,
                )
                return {"job_id": job.id, "status": job.status, "policy_id": job.policy_id}
            finally:
                await engine.dispose()

        return asyncio.run(_run())

    @app.task(name="app.jobs.siu_triage_sweep")
    def siu_triage_sweep_task(
        actor_email: str = "celery-beat@acme-insops.local",
        actor_role: str = "admin",
    ) -> dict[str, Any]:
        return _run_scheduled_task_in_worker(
            task_key="siu_triage_sweep",
            cfg=cfg,
            actor_email=actor_email,
            actor_role=actor_role,
        )

    @app.task(name="app.jobs.policy_renewal_coverage_audit")
    def policy_renewal_coverage_audit_task(
        actor_email: str = "celery-beat@acme-insops.local",
        actor_role: str = "admin",
    ) -> dict[str, Any]:
        return _run_scheduled_task_in_worker(
            task_key="policy_renewal_coverage_audit",
            cfg=cfg,
            actor_email=actor_email,
            actor_role=actor_role,
        )

    @app.task(name="app.jobs.audit_chain_verification")
    def audit_chain_verification_task(
        actor_email: str = "celery-beat@acme-insops.local",
        actor_role: str = "admin",
    ) -> dict[str, Any]:
        return _run_scheduled_task_in_worker(
            task_key="audit_chain_verification",
            cfg=cfg,
            actor_email=actor_email,
            actor_role=actor_role,
        )

    if settings is None:
        _CELERY_APP = app
    return app


def __getattr__(name: str) -> Any:
    """Support `celery -A app.jobs.celery_app:celery_app` without eager Celery import."""
    if name == "celery_app":
        return get_celery_app()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
