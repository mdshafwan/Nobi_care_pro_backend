import logging
from typing import List, Optional
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func, or_

from app.core.database import get_db
from app.core.security import get_current_user, require_roles
from app.core.websocket import ws_manager
from app.models.domain import User, TokenRequest, OpdQueue, FinancialLedger
from app.schemas.api_schemas import (
    TokenRequestCreate,
    TokenRequestApprove,
    TokenRequestOut,
    OpdQueueOut,
    QueueStatusUpdate,
)
from app.utils.helpers import (
    generate_request_id,
    generate_queue_id,
    generate_token_number,
    generate_tx_id,
    get_current_time_str,
    get_current_date_str,
)

logger = logging.getLogger("nobi_care.queue")
router = APIRouter(prefix="/api/queue", tags=["OPD Live Queue & Token Requests"])


@router.get("/requests", response_model=List[TokenRequestOut])
async def list_token_requests(
    status_filter: Optional[str] = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Fetch token booking requests (e.g. for /receptionist-requests)"""
    query = select(TokenRequest).order_by(TokenRequest.created_at.desc())
    if status_filter:
        query = query.where(func.upper(TokenRequest.status) == status_filter.upper())
    result = await db.execute(query)
    return result.scalars().all()


@router.post("/requests", response_model=TokenRequestOut)
async def create_token_request(
    data: TokenRequestCreate,
    db: AsyncSession = Depends(get_db),
):
    """Patient publishes consultation booking request from self-service portal or symptom checker"""
    new_req = TokenRequest(
        id=generate_request_id(),
        mrn=data.mrn,
        patient_name=data.patient_name,
        phone=data.phone or "+1 (555) 234-5678",
        symptoms=data.symptoms,
        raw_symptoms=data.raw_symptoms,
        preferred_doctor=data.preferred_doctor,
        urgency=data.urgency.upper() if data.urgency else "NORMAL",
        status="PENDING",
        requested_at=get_current_time_str(),
        requested_date=get_current_date_str(),
        notes=data.notes,
    )
    db.add(new_req)
    await db.commit()
    await db.refresh(new_req)

    # Real-time WebSocket broadcast to reception desk
    try:
        await ws_manager.broadcast(
            "queue",
            "REQUEST_SUBMITTED",
            {
                "id": new_req.id,
                "mrn": new_req.mrn,
                "patientName": new_req.patient_name,
                "urgency": new_req.urgency,
                "status": new_req.status,
            },
        )
    except Exception as ws_err:
        logger.warning(f"WebSocket broadcast skipped: {ws_err}")

    return new_req


@router.post(
    "/requests/{request_id}/approve",
    response_model=OpdQueueOut,
    dependencies=[Depends(require_roles(["receptionist", "admin", "super_admin"]))],
)
async def approve_and_issue_token(
    request_id: str,
    approval: TokenRequestApprove,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Receptionist approves pending request and moves patient to live OPD Queue"""
    req_res = await db.execute(select(TokenRequest).where(TokenRequest.id == request_id))
    token_req = req_res.scalar_one_or_none()

    if not token_req:
        raise HTTPException(status_code=404, detail="Token request not found")

    token_req.status = "APPROVED"
    token_req.doctor_assigned = approval.doctor_assigned

    # Determine sequence number for today's token
    count_res = await db.execute(select(func.count(OpdQueue.id)))
    total_tokens = count_res.scalar() or 0
    token_str = generate_token_number(total_tokens + 1)
    queue_id = generate_queue_id()

    new_queue_entry = OpdQueue(
        id=queue_id,
        token_number=token_str,
        patient_name=token_req.patient_name,
        mrn=token_req.mrn,
        doctor_name=approval.doctor_assigned,
        department=approval.department,
        chamber=approval.chamber,
        fee=approval.fee,
        status="WAITING",
        priority=approval.priority or token_req.urgency,
        token_issued_at=get_current_time_str(),
        estimated_time="10-15 mins",
    )
    db.add(new_queue_entry)

    # Financial Ledger Entry
    ledger_entry = FinancialLedger(
        id=generate_tx_id(),
        mrn=token_req.mrn,
        patient_name=token_req.patient_name,
        transaction_type="OPD Consultation Fee",
        amount=approval.fee,
        payment_method="Card / Front Desk",
        status="PAID",
    )
    db.add(ledger_entry)

    await db.commit()
    await db.refresh(new_queue_entry)

    # Broadcast Live Token Issued via WebSockets
    try:
        await ws_manager.broadcast(
            "queue",
            "TOKEN_ISSUED",
            {
                "id": new_queue_entry.id,
                "tokenNumber": new_queue_entry.token_number,
                "patientName": new_queue_entry.patient_name,
                "mrn": new_queue_entry.mrn,
                "doctorName": new_queue_entry.doctor_name,
                "chamber": new_queue_entry.chamber,
                "status": new_queue_entry.status,
            },
        )
    except Exception as ws_err:
        logger.warning(f"WebSocket broadcast skipped: {ws_err}")

    return new_queue_entry


@router.post(
    "/requests/{request_id}/reject",
    dependencies=[Depends(require_roles(["receptionist", "admin", "super_admin"]))],
)
async def reject_token_request(
    request_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Receptionist rejects a booking request"""
    req_res = await db.execute(select(TokenRequest).where(TokenRequest.id == request_id))
    token_req = req_res.scalar_one_or_none()

    if not token_req:
        raise HTTPException(status_code=404, detail="Token request not found")

    token_req.status = "REJECTED"
    await db.commit()

    try:
        await ws_manager.broadcast(
            "queue",
            "REQUEST_REJECTED",
            {"id": token_req.id, "mrn": token_req.mrn, "status": "REJECTED"},
        )
    except Exception as ws_err:
        logger.warning(f"WebSocket broadcast skipped: {ws_err}")

    return {"status": "success", "message": f"Request {request_id} rejected."}


@router.get("/active", response_model=List[OpdQueueOut])
async def get_active_opd_queue(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Fetch active live OPD Queue (Case-insensitive matching for WAITING, IN_CONSULTATION, ER)"""
    result = await db.execute(
        select(OpdQueue)
        .where(
            func.upper(OpdQueue.status).in_([
                "WAITING",
                "IN_CONSULTATION",
                "IN CONSULTATION",
                "DISPATCHED TO ER",
                "DISPATCHED_TO_ER",
                "EMERGENCY",
            ])
        )
        .order_by(OpdQueue.created_at.asc())
    )
    return result.scalars().all()


@router.get("/patient/{mrn}", response_model=Optional[OpdQueueOut])
async def get_patient_live_token(
    mrn: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Fetches the latest OPD token for a patient (case-insensitive MRN)"""
    clean_mrn = mrn.strip().upper()
    result = await db.execute(
        select(OpdQueue)
        .where(func.upper(OpdQueue.mrn) == clean_mrn)
        .order_by(OpdQueue.created_at.desc())
    )
    return result.scalars().first()


@router.patch("/{queue_id}/status", response_model=OpdQueueOut)
async def update_token_status(
    queue_id: str,
    status_update: QueueStatusUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Updates OPD Token status.
    Accepts lookup by Queue ID (e.g. Q-1001), Token Number (e.g. OPD-101), or MRN.
    """
    clean_id = queue_id.strip()
    result = await db.execute(
        select(OpdQueue).where(
            or_(
                OpdQueue.id == clean_id,
                func.upper(OpdQueue.token_number) == clean_id.upper(),
                func.upper(OpdQueue.mrn) == clean_id.upper(),
            )
        )
    )
    entry = result.scalar_one_or_none()

    if not entry:
        raise HTTPException(status_code=404, detail=f"Queue token '{queue_id}' not found")

    # Normalize status to uppercase canonical form
    norm_status = status_update.status.strip().upper().replace(" ", "_")
    if norm_status in ["WAITING", "IN_CONSULTATION", "COMPLETED", "CANCELLED"]:
        entry.status = norm_status
    else:
        entry.status = status_update.status.upper()

    await db.commit()
    await db.refresh(entry)

    # Broadcast event type based on new state
    event_name = f"TOKEN_{entry.status}"
    if entry.status == "IN_CONSULTATION":
        event_name = "CONSULTATION_STARTED"
    elif entry.status == "COMPLETED":
        event_name = "CONSULTATION_COMPLETED"

    try:
        await ws_manager.broadcast(
            "queue",
            event_name,
            {
                "id": entry.id,
                "tokenNumber": entry.token_number,
                "status": entry.status,
            },
        )
    except Exception as ws_err:
        logger.warning(f"WebSocket broadcast skipped: {ws_err}")

    return entry