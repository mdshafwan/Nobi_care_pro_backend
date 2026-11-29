import logging
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.security import get_current_user, require_roles
from app.core.websocket import ws_manager
from app.models.domain import User, PatientProfile, TokenRequest, OpdQueue, FinancialLedger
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


DESK_ROLES = ["receptionist", "admin", "super_admin"]
STATUS_UPDATE_ROLES = ["receptionist", "doctor", "admin", "super_admin"]
ALLOWED_QUEUE_STATUSES = {
    "WAITING",
    "IN_CONSULTATION",
    "COMPLETED",
    "CANCELLED",
    "DISPATCHED_TO_ER",
    "EMERGENCY",
}
ACTIVE_QUEUE_STATUSES = [
    "WAITING",
    "IN_CONSULTATION",
    "IN CONSULTATION",
    "DISPATCHED TO ER",
    "DISPATCHED_TO_ER",
    "EMERGENCY",
]
CLOSED_QUEUE_STATUSES = ["COMPLETED", "CANCELLED"]


async def get_own_patient_profile(db: AsyncSession, user: User) -> PatientProfile:
    """Return the PatientProfile linked to the logged-in patient account."""
    result = await db.execute(
        select(PatientProfile).where(PatientProfile.user_id == user.id)
    )
    profile = result.scalar_one_or_none()
    if profile is None:
        raise HTTPException(
            status_code=404,
            detail="No patient profile is linked to this account.",
        )
    return profile


async def find_pending_request(db: AsyncSession, mrn: str) -> Optional[TokenRequest]:
    """The patient's newest request still waiting for the receptionist."""
    result = await db.execute(
        select(TokenRequest)
        .where(
            func.upper(TokenRequest.mrn) == (mrn or "").upper(),
            func.upper(TokenRequest.status) == "PENDING",
        )
        .order_by(TokenRequest.created_at.desc())
    )
    return result.scalars().first()


async def find_active_token(db: AsyncSession, mrn: str) -> Optional[OpdQueue]:
    """The patient's newest token that is not COMPLETED or CANCELLED."""
    result = await db.execute(
        select(OpdQueue)
        .where(
            func.upper(OpdQueue.mrn) == (mrn or "").upper(),
            ~func.upper(OpdQueue.status).in_(CLOSED_QUEUE_STATUSES),
        )
        .order_by(OpdQueue.created_at.desc())
    )
    return result.scalars().first()



@router.get(
    "/requests",
    response_model=List[TokenRequestOut],
    dependencies=[Depends(require_roles(DESK_ROLES))],
)
async def list_token_requests(
    status_filter: Optional[str] = None,
    db: AsyncSession = Depends(get_db),
):
    """Desk view: all token booking requests (receptionist, admin, super_admin only)."""
    query = select(TokenRequest).order_by(TokenRequest.created_at.desc())
    if status_filter:
        query = query.where(func.upper(TokenRequest.status) == status_filter.upper())
    result = await db.execute(query)
    return result.scalars().all()



@router.get(
    "/requests/mine",
    response_model=List[TokenRequestOut],
    dependencies=[Depends(require_roles(["patient"]))],
)
async def list_my_token_requests(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Patient view: only this patient's own booking requests."""
    profile = await get_own_patient_profile(db, current_user)
    result = await db.execute(
        select(TokenRequest)
        .where(TokenRequest.mrn == profile.mrn)
        .order_by(TokenRequest.created_at.desc())
    )
    return result.scalars().all()



@router.post(
    "/requests",
    response_model=TokenRequestOut,
    dependencies=[Depends(require_roles(["patient"]))],
)
async def create_token_request(
    data: TokenRequestCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Patient books a consultation request.
    Identity (MRN, name, phone) comes from the logged-in patient's profile.
    Any identity fields sent in the body are ignored.
    Blocked while the patient has a pending request or an active token.
    """
    profile = await get_own_patient_profile(db, current_user)

    pending = await find_pending_request(db, profile.mrn)
    if pending:
        raise HTTPException(
            status_code=409,
            detail="You already have a consultation request waiting for the receptionist. "
                   "Please wait for it to be reviewed.",
        )

    active = await find_active_token(db, profile.mrn)
    if active:
        raise HTTPException(
            status_code=409,
            detail=f"You already have an active token ({active.token_number}). "
                   "Please wait for your current visit to finish before booking another.",
        )

    new_req = TokenRequest(
        id=generate_request_id(),
        mrn=profile.mrn,
        patient_name=profile.full_name or current_user.full_name,
        phone=profile.phone or current_user.phone or "",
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
    dependencies=[Depends(require_roles(DESK_ROLES))],
)
async def approve_and_issue_token(
    request_id: str,
    approval: TokenRequestApprove,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Receptionist approves a pending request and moves the patient into the live OPD queue."""
    req_res = await db.execute(select(TokenRequest).where(TokenRequest.id == request_id))
    token_req = req_res.scalar_one_or_none()

    if not token_req:
        raise HTTPException(status_code=404, detail="Token request not found")

    if (token_req.status or "").upper() != "PENDING":
        raise HTTPException(
            status_code=409,
            detail=f"Request {request_id} is already {token_req.status}.",
        )

    active = await find_active_token(db, token_req.mrn)
    if active:
        raise HTTPException(
            status_code=409,
            detail=f"This patient already has an active token ({active.token_number}). "
                   "Complete that visit before issuing a new token.",
        )

    token_req.status = "APPROVED"
    token_req.doctor_assigned = approval.doctor_assigned

    # Sequence number for the new token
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

    # Financial ledger entry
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
    dependencies=[Depends(require_roles(DESK_ROLES))],
)
async def reject_token_request(
    request_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Receptionist declines a pending booking request."""
    req_res = await db.execute(select(TokenRequest).where(TokenRequest.id == request_id))
    token_req = req_res.scalar_one_or_none()

    if not token_req:
        raise HTTPException(status_code=404, detail="Token request not found")

    if (token_req.status or "").upper() != "PENDING":
        raise HTTPException(
            status_code=409,
            detail=f"Request {request_id} is already {token_req.status}.",
        )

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
    """
    Live OPD queue (WAITING, IN_CONSULTATION, ER statuses).
    Staff see every active token.
    Patients see only their own token, so other patients' details never leave the server.
    """
    query = (
        select(OpdQueue)
        .where(func.upper(OpdQueue.status).in_(ACTIVE_QUEUE_STATUSES))
        .order_by(OpdQueue.created_at.asc())
    )

    if current_user.role == "patient":
        profile = await get_own_patient_profile(db, current_user)
        query = query.where(func.upper(OpdQueue.mrn) == (profile.mrn or "").upper())

    result = await db.execute(query)
    return result.scalars().all()



@router.get("/patient/{mrn}", response_model=Optional[OpdQueueOut])
async def get_patient_live_token(
    mrn: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Latest OPD token for an MRN. Patients may only read their own."""
    clean_mrn = mrn.strip().upper()

    if current_user.role == "patient":
        profile = await get_own_patient_profile(db, current_user)
        if (profile.mrn or "").upper() != clean_mrn:
            raise HTTPException(status_code=403, detail="You can only view your own token.")

    result = await db.execute(
        select(OpdQueue)
        .where(func.upper(OpdQueue.mrn) == clean_mrn)
        .order_by(OpdQueue.created_at.desc())
    )
    return result.scalars().first()



@router.patch(
    "/{queue_id}/status",
    response_model=OpdQueueOut,
    dependencies=[Depends(require_roles(STATUS_UPDATE_ROLES))],
)
async def update_token_status(
    queue_id: str,
    status_update: QueueStatusUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Update an OPD token's status.
    Lookup order: queue ID, then token number, then MRN (latest non-finished row).
    """
    clean = queue_id.strip()
    entry: Optional[OpdQueue] = None

    # 1) Queue ID
    by_id = await db.execute(select(OpdQueue).where(OpdQueue.id == clean))
    entry = by_id.scalar_one_or_none()

    # 2) Token number
    if entry is None:
        by_token = await db.execute(
            select(OpdQueue).where(func.upper(OpdQueue.token_number) == clean.upper())
        )
        entry = by_token.scalars().first()

    # 3) MRN: prefer the row that is still active, otherwise the newest row
    if entry is None:
        by_mrn = await db.execute(
            select(OpdQueue)
            .where(func.upper(OpdQueue.mrn) == clean.upper())
            .order_by(OpdQueue.created_at.desc())
        )
        rows = by_mrn.scalars().all()
        if rows:
            entry = next(
                (r for r in rows if (r.status or "").upper() not in CLOSED_QUEUE_STATUSES),
                rows[0],
            )

    if entry is None:
        raise HTTPException(status_code=404, detail=f"Queue token '{queue_id}' not found")

    new_status = status_update.status.strip().upper().replace(" ", "_")
    if new_status not in ALLOWED_QUEUE_STATUSES:
        raise HTTPException(
            status_code=422,
            detail=f"Unsupported queue status '{status_update.status}'.",
        )
    entry.status = new_status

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