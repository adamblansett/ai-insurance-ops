import asyncio
import hashlib
import json
from decimal import Decimal
from typing import Any, Literal

from fastapi import HTTPException, status
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.schemas import AuditChainVerifyOut
from app.core.auth import Actor
from app.core.telemetry import record_approval_created, record_approval_decided
from app.db.base import quantize_money, utcnow
from app.db.models import (
    ApprovalRequest,
    AuditEvent,
    Claim,
    CoverageVerification,
    UnderwritingSubmission,
)


def compute_event_hash(
    *,
    sequence_no: int,
    event_type: str,
    actor_email: str,
    actor_role: str,
    entity_type: str,
    entity_id: str,
    action: str,
    details: dict[str, Any],
    prev_hash: str,
) -> str:
    """Compute a deterministic SHA-256 hash chaining an audit event to prev_hash."""
    canonical = json.dumps(
        {
            "sequence_no": sequence_no,
            "event_type": event_type,
            "actor_email": actor_email,
            "actor_role": actor_role,
            "entity_type": entity_type,
            "entity_id": entity_id,
            "action": action,
            "details": details,
            "prev_hash": prev_hash,
        },
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


_AUDIT_WRITE_LOCK = asyncio.Lock()


async def record_audit_event(
    db: AsyncSession,
    *,
    event_type: str,
    actor: Actor,
    entity_type: str,
    entity_id: str,
    action: str,
    details: dict[str, Any] | None = None,
) -> AuditEvent:
    """Append an immutable hash-chained event to the insurance operations audit log."""
    clean_details = details or {}
    bind = db.get_bind()
    dialect_name = bind.dialect.name if bind is not None else "sqlite"

    async with _AUDIT_WRITE_LOCK:
        for attempt in range(3):
            if dialect_name == "postgresql":
                await db.execute(text("SELECT pg_advisory_xact_lock(72819401)"))

            stmt = select(AuditEvent).order_by(AuditEvent.sequence_no.desc()).limit(1)
            latest = (await db.execute(stmt)).scalar_one_or_none()

            next_seq = (latest.sequence_no + 1) if latest is not None else 1
            prev_hash = latest.event_hash if latest is not None else "GENESIS"

            event_hash = compute_event_hash(
                sequence_no=next_seq,
                event_type=event_type,
                actor_email=actor.email,
                actor_role=actor.role,
                entity_type=entity_type,
                entity_id=entity_id,
                action=action,
                details=clean_details,
                prev_hash=prev_hash,
            )
            event = AuditEvent(
                sequence_no=next_seq,
                event_type=event_type,
                actor_email=actor.email,
                actor_role=actor.role,
                entity_type=entity_type,
                entity_id=entity_id,
                action=action,
                details_json=clean_details,
                prev_hash=prev_hash,
                event_hash=event_hash,
            )
            try:
                async with db.begin_nested():
                    db.add(event)
                    await db.flush()
                return event
            except IntegrityError:
                if attempt == 2:
                    raise
    raise RuntimeError("Failed to append audit event after retries.")


async def verify_audit_chain(db: AsyncSession) -> AuditChainVerifyOut:
    """Recompute every SHA-256 link in audit_events and report integrity status."""
    stmt = select(AuditEvent).order_by(AuditEvent.sequence_no.asc())
    events = list((await db.execute(stmt)).scalars().all())
    if not events:
        return AuditChainVerifyOut(
            valid=True,
            total_events=0,
            head_hash="GENESIS",
            broken_sequence_no=None,
            message="Audit trail is empty (GENESIS state verified).",
        )

    expected_prev = "GENESIS"
    expected_seq = 1
    for ev in events:
        if ev.sequence_no != expected_seq or ev.prev_hash != expected_prev:
            return AuditChainVerifyOut(
                valid=False,
                total_events=len(events),
                head_hash=events[-1].event_hash,
                broken_sequence_no=ev.sequence_no,
                message=(
                    f"Chain linkage mismatch at sequence #{ev.sequence_no}: "
                    f"expected prev_hash={expected_prev[:12]}..."
                ),
            )
        recomputed = compute_event_hash(
            sequence_no=ev.sequence_no,
            event_type=ev.event_type,
            actor_email=ev.actor_email,
            actor_role=ev.actor_role,
            entity_type=ev.entity_type,
            entity_id=ev.entity_id,
            action=ev.action,
            details=ev.details_json,
            prev_hash=ev.prev_hash,
        )
        if ev.event_hash != recomputed:
            return AuditChainVerifyOut(
                valid=False,
                total_events=len(events),
                head_hash=events[-1].event_hash,
                broken_sequence_no=ev.sequence_no,
                message=f"Hash tamper detected at sequence #{ev.sequence_no}.",
            )
        expected_prev = ev.event_hash
        expected_seq += 1

    return AuditChainVerifyOut(
        valid=True,
        total_events=len(events),
        head_hash=events[-1].event_hash,
        broken_sequence_no=None,
        message=f"All {len(events)} audit events verified intact.",
    )


async def create_approval_request(
    db: AsyncSession,
    *,
    entity_type: str,
    entity_id: str,
    action_requested: str,
    summary: str,
    financial_exposure: Decimal,
    risk_level: str,
    requested_by: str,
) -> ApprovalRequest:
    """Create a pending human-in-the-loop approval request."""
    approval = ApprovalRequest(
        entity_type=entity_type,
        entity_id=entity_id,
        action_requested=action_requested,
        summary=summary,
        financial_exposure=quantize_money(financial_exposure),
        risk_level=risk_level,
        status="pending",
        requested_by=requested_by,
    )
    db.add(approval)
    await db.flush()
    record_approval_created(entity_type=entity_type, risk_level=risk_level)
    return approval


def _authorize_approval_decision(entity_type: str, actor: Actor) -> None:
    if actor.role in ("claims_manager", "admin"):
        return
    if actor.role == "underwriter" and entity_type == "underwriting_decision":
        return
    required = (
        "underwriter, claims_manager, admin"
        if entity_type == "underwriting_decision"
        else "claims_manager, admin"
    )
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail=(
            f"Role '{actor.role}' cannot decide '{entity_type}' approvals; "
            f"required role: {required}."
        ),
    )


async def decide_approval(
    db: AsyncSession,
    *,
    approval_id: str,
    decision: Literal["approved", "rejected"],
    notes: str,
    actor: Actor,
) -> ApprovalRequest:
    """Approve or reject a pending HITL gate and apply domain side effects atomically."""
    approval = await db.get(ApprovalRequest, approval_id)
    if approval is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Approval request '{approval_id}' not found.",
        )

    _authorize_approval_decision(approval.entity_type, actor)

    if approval.status != "pending":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Approval request '{approval_id}' is already '{approval.status}'.",
        )

    approval.status = decision
    approval.decided_by = actor.email
    approval.decision_notes = notes.strip() or f"{decision} by {actor.email}"
    approval.decided_at = utcnow()

    if approval.entity_type == "claim_reserve":
        claim = await db.get(Claim, approval.entity_id)
        if claim is None:
            claim = (
                await db.execute(select(Claim).where(Claim.approval_id == approval.id))
            ).scalar_one_or_none()
        if claim is not None:
            claim.triage_status = "approved" if decision == "approved" else "intake"

    elif approval.entity_type == "siu_referral":
        claim = await db.get(Claim, approval.entity_id)
        if claim is None:
            claim = (
                await db.execute(select(Claim).where(Claim.approval_id == approval.id))
            ).scalar_one_or_none()
        if claim is not None:
            if decision == "approved":
                claim.triage_status = "siu_referred"
            else:
                claim.triage_status = "triaged"
                if claim.adjuster_queue == "siu_investigation":
                    claim.adjuster_queue = "field_property"

    elif approval.entity_type == "coverage_determination":
        verification = await db.get(CoverageVerification, approval.entity_id)
        if verification is None:
            verification = (
                await db.execute(
                    select(CoverageVerification).where(
                        CoverageVerification.approval_id == approval.id
                    )
                )
            ).scalar_one_or_none()
        if verification is not None:
            verification.status = decision

    elif approval.entity_type == "underwriting_decision":
        submission = await db.get(UnderwritingSubmission, approval.entity_id)
        if submission is None:
            submission = (
                await db.execute(
                    select(UnderwritingSubmission).where(
                        UnderwritingSubmission.approval_id == approval.id
                    )
                )
            ).scalar_one_or_none()
        if submission is not None:
            if decision == "approved":
                submission.status = (
                    "declined" if submission.recommended_action == "decline" else "approved"
                )
            else:
                submission.status = "reviewed"

    await record_audit_event(
        db,
        event_type="approval.decided",
        actor=actor,
        entity_type=approval.entity_type,
        entity_id=approval.entity_id,
        action=decision,
        details={
            "approval_id": approval.id,
            "decision": decision,
            "notes": approval.decision_notes,
            "financial_exposure": float(approval.financial_exposure),
        },
    )
    await db.commit()
    await db.refresh(approval)
    record_approval_decided(entity_type=approval.entity_type, decision=decision)
    return approval
