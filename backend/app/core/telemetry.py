"""Prometheus metrics registry, request instrumentation, and live DB health gauges."""

import re

from fastapi import FastAPI
from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
)
from sqlalchemy import func, select
from starlette.types import Scope

from app import APP_VERSION
from app.core.config import Settings, get_settings
from app.db.models import ApprovalRequest, Claim
from app.db.session import ensure_db_initialized

_UUID_SEGMENT_RE = re.compile(
    r"/[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}(?=/|$)"
)
_NUMERIC_SEGMENT_RE = re.compile(r"/\d+(?=/|$)")

METRICS_REGISTRY = CollectorRegistry()

APP_INFO_GAUGE = Gauge(
    "ai_insurance_ops_app_info",
    "Application version and environment metadata.",
    ["version", "environment"],
    registry=METRICS_REGISTRY,
)

HTTP_REQUESTS_TOTAL = Counter(
    "ai_insurance_ops_http_requests_total",
    "Total HTTP requests served by method, route path, and status code.",
    ["method", "path", "status_code"],
    registry=METRICS_REGISTRY,
)

HTTP_REQUEST_DURATION_SECONDS = Histogram(
    "ai_insurance_ops_http_request_duration_seconds",
    "HTTP request latency distribution in seconds.",
    ["method", "path"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0),
    registry=METRICS_REGISTRY,
)

CLAIMS_TRIAGED_TOTAL = Counter(
    "ai_insurance_ops_claims_triaged_total",
    "Total FNOL claims triaged by severity tier and adjuster queue.",
    ["severity_tier", "adjuster_queue"],
    registry=METRICS_REGISTRY,
)

SIU_HIGH_RISK_CLAIMS_TOTAL = Counter(
    "ai_insurance_ops_siu_high_risk_claims_total",
    "Total FNOL claims flagged as high-risk SIU fraud candidates.",
    ["queue"],
    registry=METRICS_REGISTRY,
)

SIU_FLAGGED_CLAIMS_GAUGE = Gauge(
    "ai_insurance_ops_claims_siu_flagged",
    "Current count of claims flagged in the SIU investigation queue or above SIU threshold.",
    registry=METRICS_REGISTRY,
)

HITL_APPROVALS_CREATED_TOTAL = Counter(
    "ai_insurance_ops_hitl_approvals_created_total",
    "Total HITL approval gates created by entity type and risk level.",
    ["entity_type", "risk_level"],
    registry=METRICS_REGISTRY,
)

HITL_APPROVALS_DECIDED_TOTAL = Counter(
    "ai_insurance_ops_hitl_approvals_decided_total",
    "Total HITL approval gates decided by entity type and decision outcome.",
    ["entity_type", "decision"],
    registry=METRICS_REGISTRY,
)

HITL_APPROVALS_PENDING_GAUGE = Gauge(
    "ai_insurance_ops_hitl_approvals_pending",
    "Current count of pending HITL approval requests awaiting human review.",
    registry=METRICS_REGISTRY,
)

HITL_APPROVALS_APPROVED_GAUGE = Gauge(
    "ai_insurance_ops_hitl_approvals_approved",
    "Current count of approved HITL approval requests.",
    registry=METRICS_REGISTRY,
)

HITL_APPROVALS_REJECTED_GAUGE = Gauge(
    "ai_insurance_ops_hitl_approvals_rejected",
    "Current count of rejected HITL approval requests.",
    registry=METRICS_REGISTRY,
)

WORKER_RUNS_TOTAL = Counter(
    "ai_insurance_ops_worker_runs_total",
    "Total background and scheduled Celery/inline worker executions by task, mode, and status.",
    ["task_key", "mode", "status"],
    registry=METRICS_REGISTRY,
)

WORKER_RUN_DURATION_SECONDS = Histogram(
    "ai_insurance_ops_worker_run_duration_seconds",
    "Background and scheduled worker execution duration in seconds.",
    ["task_key", "mode"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 15.0, 60.0),
    registry=METRICS_REGISTRY,
)

AUDIT_CHAIN_VALID_GAUGE = Gauge(
    "ai_insurance_ops_audit_chain_valid",
    "Live SHA-256 cryptographic audit-chain integrity gauge (1 = intact, 0 = broken).",
    registry=METRICS_REGISTRY,
)

AUDIT_EVENTS_GAUGE = Gauge(
    "ai_insurance_ops_audit_events_total",
    "Current total number of immutable events in the SHA-256 audit ledger.",
    registry=METRICS_REGISTRY,
)

# Initialize default gauge values so metrics are immediately visible on cold scrapes.
AUDIT_CHAIN_VALID_GAUGE.set(1.0)
AUDIT_EVENTS_GAUGE.set(0.0)
HITL_APPROVALS_PENDING_GAUGE.set(0.0)
HITL_APPROVALS_APPROVED_GAUGE.set(0.0)
HITL_APPROVALS_REJECTED_GAUGE.set(0.0)
SIU_FLAGGED_CLAIMS_GAUGE.set(0.0)


def normalize_metric_path(scope: Scope) -> str:
    """Resolve a low-cardinality route template path from ASGI scope."""
    route = scope.get("route")
    route_path = getattr(route, "path", None)
    if isinstance(route_path, str) and route_path:
        return route_path

    raw_path = str(scope.get("path", "") or "/")
    normalized = _UUID_SEGMENT_RE.sub("/{id}", raw_path)
    normalized = _NUMERIC_SEGMENT_RE.sub("/{id}", normalized)
    return normalized


def record_http_request(
    *,
    method: str,
    path: str,
    status_code: int,
    duration_seconds: float,
) -> None:
    """Record HTTP request count and duration metrics."""
    clean_method = method.upper()
    HTTP_REQUESTS_TOTAL.labels(
        method=clean_method,
        path=path,
        status_code=str(status_code),
    ).inc()
    HTTP_REQUEST_DURATION_SECONDS.labels(
        method=clean_method,
        path=path,
    ).observe(max(0.0, duration_seconds))


def record_claim_triaged(
    *,
    severity_tier: str,
    adjuster_queue: str,
    is_siu_high_risk: bool,
) -> None:
    """Increment FNOL claims triage and optional SIU high-risk counters."""
    CLAIMS_TRIAGED_TOTAL.labels(
        severity_tier=severity_tier,
        adjuster_queue=adjuster_queue,
    ).inc()
    if is_siu_high_risk:
        SIU_HIGH_RISK_CLAIMS_TOTAL.labels(queue=adjuster_queue).inc()


def record_approval_created(*, entity_type: str, risk_level: str) -> None:
    """Increment HITL approval creation counter."""
    HITL_APPROVALS_CREATED_TOTAL.labels(
        entity_type=entity_type,
        risk_level=risk_level,
    ).inc()


def record_approval_decided(*, entity_type: str, decision: str) -> None:
    """Increment HITL approval decision counter."""
    HITL_APPROVALS_DECIDED_TOTAL.labels(
        entity_type=entity_type,
        decision=decision,
    ).inc()


def record_worker_run(
    *,
    task_key: str,
    mode: str,
    status: str,
    duration_seconds: float,
) -> None:
    """Record background or scheduled worker execution counts and latency."""
    WORKER_RUNS_TOTAL.labels(task_key=task_key, mode=mode, status=status).inc()
    WORKER_RUN_DURATION_SECONDS.labels(task_key=task_key, mode=mode).observe(
        max(0.0, duration_seconds)
    )


def set_audit_chain_health(*, valid: bool, total_events: int) -> None:
    """Update live SHA-256 audit-chain integrity gauges."""
    AUDIT_CHAIN_VALID_GAUGE.set(1.0 if valid else 0.0)
    AUDIT_EVENTS_GAUGE.set(float(total_events))


async def refresh_live_metrics(application: FastAPI) -> None:
    """Refresh live DB-backed gauges (HITL approvals, SIU claims, audit-chain health)."""
    from app.audit.service import verify_audit_chain

    await ensure_db_initialized(application)
    cfg = getattr(application.state, "settings", None)
    settings = cfg if isinstance(cfg, Settings) else get_settings()

    APP_INFO_GAUGE.labels(version=APP_VERSION, environment=settings.app_env).set(1.0)

    session_factory = application.state.session_factory
    async with session_factory() as session:
        approval_rows = (
            await session.execute(
                select(ApprovalRequest.status, func.count(ApprovalRequest.id)).group_by(
                    ApprovalRequest.status
                )
            )
        ).all()
        status_counts = {str(st): int(cnt) for st, cnt in approval_rows}
        HITL_APPROVALS_PENDING_GAUGE.set(float(status_counts.get("pending", 0)))
        HITL_APPROVALS_APPROVED_GAUGE.set(float(status_counts.get("approved", 0)))
        HITL_APPROVALS_REJECTED_GAUGE.set(float(status_counts.get("rejected", 0)))

        siu_count = int(
            (
                await session.execute(
                    select(func.count(Claim.id)).where(
                        (Claim.adjuster_queue == "siu_investigation")
                        | (Claim.fraud_score >= settings.fraud_siu_threshold)
                    )
                )
            ).scalar()
            or 0
        )
        SIU_FLAGGED_CLAIMS_GAUGE.set(float(siu_count))

        chain_check = await verify_audit_chain(session)
        set_audit_chain_health(
            valid=chain_check.valid,
            total_events=chain_check.total_events,
        )


def render_prometheus_metrics() -> tuple[bytes, str]:
    """Serialize the Prometheus registry into standard text exposition format."""
    return generate_latest(METRICS_REGISTRY), CONTENT_TYPE_LATEST
