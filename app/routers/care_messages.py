"""
Care messages: OPD threads, ward threads and direct staff threads.

Access is checked per thread on every request.
Read rule:
- A staff message in a patient thread is viewed when the patient opens it.
- A patient message is viewed when any staff member opens it.
- In a direct staff thread, a message is viewed when the other participant opens it.
- A viewed message stays visible for 24 hours, then it is hidden and removed by cleanup.
- Saved messages stay while the thread is open. They are not hidden by the view rule.
"""
from dataclasses import dataclass
from typing import Optional


from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession


from app.core.database import get_db
from app.core.security import require_roles
from app.models.care import (
    CareMessage,
    CareThread,
    message_is_hidden,
    thread_is_closed,
    utc_now_naive,
    visible_message_clause,
)
from app.models.domain import AuditLog, InpatientAdmission, OpdQueue, PatientProfile, User


router = APIRouter(prefix="/api/care", tags=["Care Messages"])


# Four roles only. Super admin is removed.
STAFF_ROLES = {"receptionist", "doctor", "admin"}
STAFF_GATE = sorted(STAFF_ROLES)
ALL_GATE = sorted(STAFF_ROLES | {"patient"})
# Only front desk and admin may delete closed patient conversations.
DELETE_GATE = sorted({"receptionist", "admin"})


# Who may open a direct staff channel with whom. Symmetric by design.
DIRECT_RULES: dict[str, set[str]] = {
    "receptionist": {"doctor", "admin"},
    "doctor": {"receptionist", "admin"},
    "admin": {"doctor", "receptionist"},
}


class MessageIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    body: str = Field(min_length=1, max_length=1000)

    @field_validator("body")
    @classmethod
    def _clean_body(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Message cannot be empty.")
        return cleaned


class StaffThreadIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    recipient_user_id: int


@dataclass(frozen=True)
class Viewer:
    """Snapshot of the logged-in user, taken before any commit expires the ORM object."""
    id: int
    role: str
    name: str
    mrn: Optional[str]


@dataclass(frozen=True)
class People:
    """Names and roles needed to label threads. Loaded once per request."""
    patients: dict  # mrn -> full name
    users: dict     # user id -> {"full_name", "role", "staff_or_mrn_id"}


def _norm(raw) -> str:
    return (raw or "").lower().strip()


def _same_name(a, b) -> bool:
    return bool(a) and bool(b) and a.strip().lower() == b.strip().lower()


def _side(sender_role: str) -> str:
    return "patient" if sender_role == "patient" else "staff"


def _direct_allowed(role_a: str, role_b: str) -> bool:
    return role_b in DIRECT_RULES.get(role_a, set())


def _other_participant(thread, my_id: int) -> Optional[int]:
    if thread.staff_a_user_id == my_id:
        return thread.staff_b_user_id
    return thread.staff_a_user_id


def _token_for(tokens: dict[str, OpdQueue], thread: CareThread) -> Optional[OpdQueue]:
    key = thread.opd_token_id
    if not key:
        return None
    return tokens.get(key)


def _admission_for(admissions: dict[str, InpatientAdmission], thread: CareThread) -> Optional[InpatientAdmission]:
    key = thread.admission_id
    if not key:
        return None
    return admissions.get(key)


def _patient_label(people: People, mrn: Optional[str]) -> str:
    if not mrn:
        return ""
    return people.patients.get(mrn) or mrn


async def _viewer(db: AsyncSession, user: User) -> Viewer:
    role = _norm(user.role)
    mrn = None
    if role == "patient":
        result = await db.execute(select(PatientProfile.mrn).where(PatientProfile.user_id == user.id))
        mrn = result.scalars().first()
    return Viewer(id=user.id, role=role, name=user.full_name or "", mrn=mrn)


async def _tokens_and_admissions(
    db: AsyncSession,
    threads,
) -> tuple[dict[str, OpdQueue], dict[str, InpatientAdmission]]:
    token_ids = [t.opd_token_id for t in threads if t.opd_token_id]
    admission_ids = [t.admission_id for t in threads if t.admission_id]
    tokens: dict[str, OpdQueue] = {}
    admissions: dict[str, InpatientAdmission] = {}
    if token_ids:
        rows = await db.execute(select(OpdQueue).where(OpdQueue.id.in_(token_ids)))
        tokens = {r.id: r for r in rows.scalars().all()}
    if admission_ids:
        rows = await db.execute(select(InpatientAdmission).where(InpatientAdmission.id.in_(admission_ids)))
        admissions = {r.id: r for r in rows.scalars().all()}
    return tokens, admissions


async def _people_for(db: AsyncSession, threads) -> People:
    mrns = [t.patient_mrn for t in threads if t.patient_mrn]
    user_ids = [uid for t in threads for uid in (t.staff_a_user_id, t.staff_b_user_id) if uid]
    patients: dict = {}
    users: dict = {}
    if mrns:
        rows = await db.execute(
            select(PatientProfile.mrn, PatientProfile.full_name).where(PatientProfile.mrn.in_(mrns))
        )
        patients = {mrn: name for mrn, name in rows.all()}
    if user_ids:
        rows = await db.execute(
            select(User.id, User.full_name, User.role, User.staff_or_mrn_id).where(User.id.in_(user_ids))
        )
        users = {
            uid: {
                "full_name": name or "",
                "role": _norm(role),
                "staff_or_mrn_id": sid or "",
            }
            for uid, name, role, sid in rows.all()
        }
    return People(patients=patients, users=users)


def _can_see(thread, token, admission, me: Viewer, people: People) -> bool:
    if thread.thread_type == "STAFF":
        if me.id not in (thread.staff_a_user_id, thread.staff_b_user_id):
            return False
        other = people.users.get(_other_participant(thread, me.id))
        return other is not None and _direct_allowed(me.role, other["role"])
    if me.role == "patient":
        return bool(me.mrn) and thread.patient_mrn == me.mrn
    if me.role == "receptionist":
        return True  # front desk sees every OPD and ward thread
    if me.role == "doctor":
        if thread.thread_type == "OPD":
            return token is not None and _same_name(token.doctor_name, me.name)
        if thread.thread_type == "WARD":
            return admission is not None and _same_name(admission.attending_physician, me.name)
        return False
    return False  # admin: direct staff threads only


async def _ensure_threads_for(db: AsyncSession, me: Viewer) -> None:
    """Create OPD and ward threads for the open work this role can see."""
    if me.role not in ("receptionist", "doctor", "patient"):
        return
    if me.role == "patient" and not me.mrn:
        return

    added = False

    token_stmt = select(OpdQueue).where(OpdQueue.status != "COMPLETED")
    if me.role == "patient":
        token_stmt = token_stmt.where(OpdQueue.mrn == me.mrn)
    for token in (await db.execute(token_stmt)).scalars().all():
        if me.role == "doctor" and not _same_name(token.doctor_name, me.name):
            continue
        found = await db.execute(select(CareThread.id).where(CareThread.opd_token_id == token.id))
        if found.first() is None:
            db.add(CareThread(
                thread_type="OPD",
                opd_token_id=token.id,
                patient_mrn=token.mrn,
                last_activity_at=utc_now_naive(),
            ))
            added = True

    adm_stmt = select(InpatientAdmission).where(InpatientAdmission.is_active.is_(True))
    if me.role == "patient":
        adm_stmt = adm_stmt.where(InpatientAdmission.mrn == me.mrn)
    for adm in (await db.execute(adm_stmt)).scalars().all():
        if me.role == "doctor" and not _same_name(adm.attending_physician, me.name):
            continue
        found = await db.execute(select(CareThread.id).where(CareThread.admission_id == adm.id))
        if found.first() is None:
            db.add(CareThread(
                thread_type="WARD",
                admission_id=adm.id,
                patient_mrn=adm.mrn,
                last_activity_at=utc_now_naive(),
            ))
            added = True

    if added:
        try:
            await db.commit()
        except IntegrityError:
            # Another request created the same thread first. Nothing is lost.
            await db.rollback()


async def _load_visible_thread(db: AsyncSession, thread_id: int, me: Viewer):
    thread = await db.get(CareThread, thread_id)
    if thread is None:
        raise HTTPException(status_code=404, detail="Conversation not found.")
    tokens, admissions = await _tokens_and_admissions(db, [thread])
    token = _token_for(tokens, thread)
    admission = _admission_for(admissions, thread)
    people = await _people_for(db, [thread])
    if not _can_see(thread, token, admission, me, people):
        raise HTTPException(status_code=403, detail="You do not have access to this conversation.")
    return thread, token, admission, people


def _iso(dt) -> Optional[str]:
    return dt.isoformat() if dt else None


def _thread_out(thread, token, admission, viewer_id: int, people: People) -> dict:
    if thread.thread_type == "OPD":
        title = _patient_label(people, thread.patient_mrn)
        title_id = thread.patient_mrn or ""
        title_role = "patient"
        subtitle = f"OPD • {token.department} • Token {token.token_number}" if token else "OPD"
    elif thread.thread_type == "WARD":
        title = _patient_label(people, thread.patient_mrn)
        title_id = thread.patient_mrn or ""
        title_role = "patient"
        subtitle = f"{admission.ward} • {admission.bed_number}" if admission else "Ward"
    else:
        other = people.users.get(_other_participant(thread, viewer_id)) or {}
        title = other.get("full_name") or "Staff"
        title_id = other.get("staff_or_mrn_id", "")
        title_role = other.get("role", "")
        subtitle = "Direct staff channel"

    return {
        "id": thread.id,
        "thread_type": thread.thread_type,
        "patient_mrn": thread.patient_mrn,
        "title": title,
        "title_id": title_id,
        "title_role": title_role,
        "subtitle": subtitle,
        "is_closed": thread_is_closed(thread, token, admission),
        "last_activity_at": _iso(thread.last_activity_at),
    }


def _message_out(msg: CareMessage, viewer_id: int) -> dict:
    return {
        "id": msg.id,
        "sender_user_id": msg.sender_user_id,
        "sender_role": msg.sender_role,
        "sender_name": msg.sender_name,
        "body": msg.body,
        "is_saved": msg.is_saved,
        "mine": msg.sender_user_id == viewer_id,
        "created_at": _iso(msg.created_at),
    }


@router.get("/threads")
async def list_threads(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(ALL_GATE)),
):
    me = await _viewer(db, current_user)
    await _ensure_threads_for(db, me)

    threads = (
        await db.execute(select(CareThread).order_by(CareThread.last_activity_at.desc()))
    ).scalars().all()
    tokens, admissions = await _tokens_and_admissions(db, threads)
    people = await _people_for(db, threads)

    visible = [
        t for t in threads
        if _can_see(t, _token_for(tokens, t), _admission_for(admissions, t), me, people)
    ]
    return [
        _thread_out(
            t,
            _token_for(tokens, t),
            _admission_for(admissions, t),
            me.id,
            people,
        )
        for t in visible
    ]


@router.get("/threads/{thread_id}/messages")
async def list_messages(
    thread_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(ALL_GATE)),
):
    me = await _viewer(db, current_user)
    thread, token, admission, people = await _load_visible_thread(db, thread_id, me)
    now = utc_now_naive()

    rows = (
        await db.execute(
            select(CareMessage)
            .where(CareMessage.thread_id == thread.id, visible_message_clause(now))
            .order_by(CareMessage.created_at, CareMessage.id)
        )
    ).scalars().all()

    return {
        "thread": _thread_out(thread, token, admission, me.id, people),
        "messages": [_message_out(m, me.id) for m in rows],
    }


@router.post("/threads/{thread_id}/read")
async def mark_read(
    thread_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(ALL_GATE)),
):
    me = await _viewer(db, current_user)
    thread, _, _, _ = await _load_visible_thread(db, thread_id, me)

    # Only messages not yet viewed. A message keeps its first view time, so polling never restarts the 24 hours.
    rows = (
        await db.execute(
            select(CareMessage).where(
                CareMessage.thread_id == thread.id,
                CareMessage.viewed_at.is_(None),
                CareMessage.is_saved.is_(False),
                CareMessage.sender_user_id != me.id,
            )
        )
    ).scalars().all()

    my_side = _side(me.role)
    now = utc_now_naive()
    cleared = 0
    for msg in rows:
        if thread.thread_type == "STAFF" or _side(msg.sender_role) != my_side:
            msg.viewed_at = now
            cleared += 1

    if cleared:
        await db.commit()
    return {"cleared": cleared}


@router.post("/threads/{thread_id}/messages", status_code=201)
async def send_message(
    thread_id: int,
    payload: MessageIn,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(ALL_GATE)),
):
    me = await _viewer(db, current_user)
    thread, token, admission, _ = await _load_visible_thread(db, thread_id, me)

    if thread.thread_type != "STAFF" and thread_is_closed(thread, token, admission):
        raise HTTPException(status_code=409, detail="This conversation is closed. Messages are read-only.")

    now = utc_now_naive()
    if thread.thread_type == "STAFF":
        thread.closed_at = None  # new activity reopens a direct staff channel
    thread.last_activity_at = now

    msg = CareMessage(
        thread_id=thread.id,
        sender_user_id=me.id,
        sender_role=me.role,
        sender_name=me.name,
        body=payload.body,
        is_saved=False,
        created_at=now,
    )
    db.add(msg)
    await db.commit()
    await db.refresh(msg)
    return _message_out(msg, me.id)


@router.post("/messages/{message_id}/save")
async def save_message(
    message_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(ALL_GATE)),
):
    me = await _viewer(db, current_user)
    msg = await db.get(CareMessage, message_id)
    now = utc_now_naive()
    if msg is None or message_is_hidden(msg, now):
        raise HTTPException(status_code=404, detail="Message not found.")

    thread, token, admission, _ = await _load_visible_thread(db, msg.thread_id, me)
    if thread_is_closed(thread, token, admission):
        raise HTTPException(status_code=409, detail="This conversation is closed. Messages are read-only.")

    if not msg.is_saved:  # save is one-way and repeat saves are harmless
        msg.is_saved = True
        msg.saved_by_user_id = me.id
        msg.saved_at = now
        await db.commit()
        await db.refresh(msg)
    return _message_out(msg, me.id)


@router.delete("/threads/{thread_id}")
async def delete_thread(
    thread_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(DELETE_GATE)),
):
    """
    Permanently delete a CLOSED OPD or ward conversation and all its messages.
    Open conversations and direct staff channels cannot be deleted.
    The action is written to audit_logs.
    """
    me = await _viewer(db, current_user)
    thread, token, admission, _ = await _load_visible_thread(db, thread_id, me)

    if thread.thread_type == "STAFF" or not thread_is_closed(thread, token, admission):
        raise HTTPException(status_code=409, detail="Only closed patient conversations can be deleted.")

    # Capture values before the delete, so the audit row can describe what was removed.
    deleted_id = thread.id
    deleted_type = thread.thread_type
    deleted_mrn = thread.patient_mrn or "-"

    await db.execute(delete(CareMessage).where(CareMessage.thread_id == deleted_id))
    await db.delete(thread)
    db.add(AuditLog(
        actor_id=str(me.id),
        role=me.role,
        action=f"DELETE_CARE_THREAD thread={deleted_id} type={deleted_type} mrn={deleted_mrn}"[:255],
    ))
    await db.commit()
    return {"deleted": True, "thread_id": deleted_id}


@router.get("/staff-recipients")
async def staff_recipients(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(STAFF_GATE)),
):
    me = await _viewer(db, current_user)
    rows = (
        await db.execute(select(User).where(User.is_active.is_(True), User.id != me.id))
    ).scalars().all()

    recipients = []
    for u in rows:
        other_role = _norm(u.role)
        if _direct_allowed(me.role, other_role):
            recipients.append({
                "user_id": u.id,
                "full_name": u.full_name,
                "role": other_role,
                "staff_or_mrn_id": u.staff_or_mrn_id,
            })
    return recipients


@router.post("/staff-threads", status_code=201)
async def open_staff_thread(
    payload: StaffThreadIn,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(STAFF_GATE)),
):
    me = await _viewer(db, current_user)
    if payload.recipient_user_id == me.id:
        raise HTTPException(status_code=400, detail="You cannot start a conversation with yourself.")

    other = await db.get(User, payload.recipient_user_id)
    if other is None or not other.is_active:
        raise HTTPException(status_code=404, detail="Recipient not found.")

    other_id = other.id
    other_role = _norm(other.role)
    if not _direct_allowed(me.role, other_role):
        raise HTTPException(status_code=403, detail="Your role cannot message this staff member directly.")

    a, b = sorted([me.id, other_id])
    lookup = select(CareThread).where(CareThread.staff_a_user_id == a, CareThread.staff_b_user_id == b)
    thread = (await db.execute(lookup)).scalar_one_or_none()

    if thread is None:
        thread = CareThread(
            thread_type="STAFF",
            staff_a_user_id=a,
            staff_b_user_id=b,
            last_activity_at=utc_now_naive(),
        )
        db.add(thread)
        try:
            await db.commit()
            await db.refresh(thread)
        except IntegrityError:
            await db.rollback()
            thread = (await db.execute(lookup)).scalar_one()

    people = await _people_for(db, [thread])
    return _thread_out(thread, None, None, me.id, people)