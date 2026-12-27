import re
from datetime import date, timedelta
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from app.core.config import Settings
from app.jobs import celery_app as celery_module
from app.jobs.celery_app import BEAT_SCHEDULE_SPECS, get_celery_app, reset_celery_app
from tests.conftest import ADJUSTER_HEADERS, MANAGER_HEADERS, VIEWER_HEADERS, make_test_app


def _extract_metric_value(metrics_text: str, metric_name: str) -> float | None:
    """Extract a scalar Prometheus gauge/counter value with no labels."""
    pattern = re.compile(rf"^{re.escape(metric_name)}\s+([0-9eE.+\-]+)$", re.MULTILINE)
    match = pattern.search(metrics_text)
    if match is None:
        return None
    return float(match.group(1))


def _sum_labeled_metric(metrics_text: str, metric_name: str, label_fragment: str = "") -> float:
    """Sum all matching Prometheus series values for a labeled metric."""
    total = 0.0
    for line in metrics_text.splitlines():
        if not line.startswith(metric_name):
            continue
        if label_fragment and label_fragment not in line:
            continue
        parts = line.rsplit(" ", 1)
        if len(parts) == 2:
            try:
                total += float(parts[1])
            except ValueError:
                continue
    return total


@pytest.mark.asyncio
async def test_prometheus_metrics_exemption_counters_and_live_audit_gauge(
    tmp_path: Path,
) -> None:
    test_app = make_test_app(
        tmp_path,
        rate_limit_enabled=True,
        rate_limit_requests_per_minute=20,
        rate_limit_auth_per_minute=10,
    )
    transport = ASGITransport(app=test_app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # Seed realistic claims, policies, approvals, and audit events
        seed_resp = await client.post(
            "/api/v1/seed/demo",
            headers=MANAGER_HEADERS,
            json={"reset": False},
        )
        assert seed_resp.status_code == 200

        # Approve one pending approval to verify approved gauge + decision counter increment
        approvals_resp = await client.get(
            "/api/v1/audit/approvals?status=pending",
            headers=MANAGER_HEADERS,
        )
        assert approvals_resp.status_code == 200
        pending_approvals = approvals_resp.json()
        assert len(pending_approvals) >= 2
        initial_pending_count = len(pending_approvals)

        target_approval = next(
            a for a in pending_approvals if a["entity_type"] == "claim_reserve"
        )
        decide_resp = await client.post(
            f"/api/v1/audit/approvals/{target_approval['id']}/decide",
            headers=MANAGER_HEADERS,
            json={"decision": "approved", "notes": "Approved for telemetry verification"},
        )
        assert decide_resp.status_code == 200

        # Scrape /metrics and assert canonical Prometheus exposition + domain/live metrics
        metrics_resp = await client.get("/metrics")
        assert metrics_resp.status_code == 200
        assert "text/plain" in metrics_resp.headers["content-type"]
        body = metrics_resp.text

        assert 'ai_insurance_ops_app_info{environment="development",version="1.1.0"} 1.0' in body
        assert "ai_insurance_ops_http_requests_total{" in body
        assert "ai_insurance_ops_http_request_duration_seconds_bucket{" in body
        assert _sum_labeled_metric(body, "ai_insurance_ops_claims_triaged_total") >= 4.0
        assert _sum_labeled_metric(body, "ai_insurance_ops_siu_high_risk_claims_total") >= 1.0
        assert (_extract_metric_value(body, "ai_insurance_ops_claims_siu_flagged") or 0.0) >= 1.0

        assert _extract_metric_value(body, "ai_insurance_ops_hitl_approvals_pending") == float(
            initial_pending_count - 1
        )
        assert _extract_metric_value(body, "ai_insurance_ops_hitl_approvals_approved") == 1.0
        assert (
            _sum_labeled_metric(
                body,
                "ai_insurance_ops_hitl_approvals_decided_total",
                'decision="approved"',
            )
            >= 1.0
        )

        # Audit-chain health gauge is 1.0 when intact
        assert _extract_metric_value(body, "ai_insurance_ops_audit_chain_valid") == 1.0
        assert (_extract_metric_value(body, "ai_insurance_ops_audit_events_total") or 0.0) >= 10.0

        # Tamper with sequence_no=2 and confirm live gauge flips to 0.0
        async with test_app.state.session_factory() as session:
            await session.execute(
                text("UPDATE audit_events SET action = 'tampered_v11' WHERE sequence_no = 2")
            )
            await session.commit()

        tampered_metrics = await client.get("/metrics")
        assert tampered_metrics.status_code == 200
        assert (
            _extract_metric_value(tampered_metrics.text, "ai_insurance_ops_audit_chain_valid")
            == 0.0
        )


@pytest.mark.asyncio
async def test_metrics_endpoint_is_exempt_from_rate_limiting(tmp_path: Path) -> None:
    test_app = make_test_app(
        tmp_path,
        rate_limit_enabled=True,
        rate_limit_requests_per_minute=2,
        rate_limit_auth_per_minute=2,
    )
    transport = ASGITransport(app=test_app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        for _ in range(5):
            resp = await client.get("/metrics")
            assert resp.status_code == 200
            assert "x-ratelimit-limit" not in resp.headers


@pytest.mark.asyncio
async def test_worker_schedules_offline_execution_rbac_and_metrics(tmp_path: Path) -> None:
    test_app = make_test_app(tmp_path)
    transport = ASGITransport(app=test_app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        seed_resp = await client.post(
            "/api/v1/seed/demo",
            headers=MANAGER_HEADERS,
            json={"reset": False},
        )
        assert seed_resp.status_code == 200

        # Add a policy expiring in 15 days so the renewal audit detects it
        soon_exp = (date.today() + timedelta(days=15)).isoformat()
        eff_date = (date.today() - timedelta(days=350)).isoformat()
        pol_resp = await client.post(
            "/api/v1/intake/policies",
            headers=MANAGER_HEADERS,
            json={
                "policy_number": "POL-RENEW-2026-999",
                "carrier_name": "Meridian Commercial",
                "named_insured": "Northport Logistics LLC",
                "line_of_business": "commercial_property",
                "effective_date": eff_date,
                "expiration_date": soon_exp,
                "per_occurrence_limit": 500000.0,
                "aggregate_limit": 1000000.0,
                "deductible": 2500.0,
                "annual_premium": 12000.0,
                "clauses": [
                    {
                        "clause_type": "coverage_grant",
                        "section_ref": "Section I.A",
                        "page_number": 1,
                        "title": "Property Grant",
                        "clause_text": "Covers warehouse buildings and contents.",
                        "monetary_limit": 500000.0,
                    }
                ],
            },
        )
        assert pol_resp.status_code == 201

        # GET /api/v1/workers/schedules returns all 3 periodic Beat tasks
        sched_resp = await client.get("/api/v1/workers/schedules", headers=VIEWER_HEADERS)
        assert sched_resp.status_code == 200
        sched_data = sched_resp.json()
        assert sched_data["execution_mode"] == "inline"
        assert sched_data["timezone"] == "UTC"
        keys = {item["task_key"] for item in sched_data["schedules"]}
        assert keys == {
            "siu_triage_sweep",
            "policy_renewal_coverage_audit",
            "audit_chain_verification",
        }

        # RBAC: viewer and adjuster cannot trigger worker tasks
        for forbidden_headers in (VIEWER_HEADERS, ADJUSTER_HEADERS):
            denied = await client.post(
                "/api/v1/workers/tasks/siu_triage_sweep/run",
                headers=forbidden_headers,
            )
            assert denied.status_code == 403

        # Unknown task returns 404
        missing = await client.post(
            "/api/v1/workers/tasks/nonexistent_task/run",
            headers=MANAGER_HEADERS,
        )
        assert missing.status_code == 404

        # 1. Execute siu_triage_sweep offline
        siu_run = await client.post(
            "/api/v1/workers/tasks/siu_triage_sweep/run",
            headers=MANAGER_HEADERS,
            json={"mode": "inline"},
        )
        assert siu_run.status_code == 200
        siu_body = siu_run.json()
        assert siu_body["status"] == "completed"
        assert siu_body["execution_mode"] == "inline"
        assert siu_body["result"]["claims_scanned"] == 4
        assert siu_body["result"]["siu_high_risk_claims"] >= 1
        assert siu_body["result"]["pending_siu_approvals"] >= 1

        # 2. Execute policy_renewal_coverage_audit offline
        renewal_run = await client.post(
            "/api/v1/workers/tasks/policy_renewal_coverage_audit/run",
            headers=MANAGER_HEADERS,
        )
        assert renewal_run.status_code == 200
        renewal_body = renewal_run.json()
        assert renewal_body["status"] == "completed"
        assert renewal_body["result"]["policies_audited"] == 4
        assert "POL-RENEW-2026-999" in renewal_body["result"]["expiring_within_60d_policies"]

        # 3. Execute audit_chain_verification offline (intact)
        audit_run = await client.post(
            "/api/v1/workers/tasks/audit_chain_verification/run",
            headers=MANAGER_HEADERS,
        )
        assert audit_run.status_code == 200
        audit_body = audit_run.json()
        assert audit_body["status"] == "completed"
        assert audit_body["result"]["valid"] is True
        assert audit_body["result"]["total_events"] >= 12

        # Metrics reflect worker run counters and intact audit health
        metrics_resp = await client.get("/metrics")
        assert metrics_resp.status_code == 200
        metrics_text = metrics_resp.text
        for task_key in (
            "siu_triage_sweep",
            "policy_renewal_coverage_audit",
            "audit_chain_verification",
        ):
            count = _sum_labeled_metric(
                metrics_text,
                "ai_insurance_ops_worker_runs_total",
                f'task_key="{task_key}"',
            )
            assert count >= 1.0

        # Tamper audit chain and verify audit_chain_verification reports invalid without masking
        async with test_app.state.session_factory() as session:
            await session.execute(
                text("UPDATE audit_events SET action = 'tampered_worker' WHERE sequence_no = 2")
            )
            await session.commit()

        broken_run = await client.post(
            "/api/v1/workers/tasks/audit_chain_verification/run",
            headers=MANAGER_HEADERS,
        )
        assert broken_run.status_code == 200
        assert broken_run.json()["result"]["valid"] is False
        assert broken_run.json()["result"]["broken_sequence_no"] == 2


def test_celery_beat_schedule_configuration() -> None:
    reset_celery_app()
    cfg = Settings(
        celery_broker_url="redis://localhost:6379/0",
        celery_result_backend="redis://localhost:6379/1",
    )
    app_instance = get_celery_app(cfg)
    assert app_instance.conf.timezone == "UTC"
    assert app_instance.conf.enable_utc is True

    beat_schedule = app_instance.conf.beat_schedule
    expected_schedule_names = {spec.schedule_name for spec in BEAT_SCHEDULE_SPECS}
    assert expected_schedule_names.issubset(set(beat_schedule.keys()))

    for spec in BEAT_SCHEDULE_SPECS:
        entry = beat_schedule[spec.schedule_name]
        assert entry["task"] == spec.celery_task_name
        assert entry["options"]["queue"] == spec.queue
        assert spec.celery_task_name in app_instance.tasks

    assert "app.jobs.ingest_policy_document" in app_instance.tasks

    # Verify PEP 562 module attribute resolution used by docker-compose celery CLI
    resolved = celery_module.celery_app
    assert resolved.conf.beat_schedule is not None
    reset_celery_app()
