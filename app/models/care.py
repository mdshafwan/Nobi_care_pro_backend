from datetime import datetime, timedelta, timezone
from typing import Optional


from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, UniqueConstraint, or_
from sqlalchemy.orm import Mapped, mapped_column


from app.core.database import Base



VIEW_WINDOW = timedelta(hours=24)  # a viewed message stays this long after the other side opens it
UNREAD_LIFETIME = timedelta(days=7)  # an unread, unsaved message is removed this long after it was sent



def utc_now_naive() -> datetime:
    """UTC time without tzinfo, to match the existing DateTime columns."""
    return datetime.now(timezone.utc).replace(tzinfo=None)



def thread_is_closed(thread, token, admission) -> bool:
    """
    OPD: closed when the token is completed (or missing).
    WARD: closed when the admission is no longer active (or missing).
    STAFF: closed only by the cleanup job after 7 days of inactivity.
    """
    if thread.thread_type == "STAFF":
        return thread.closed_at is not None
    if thread.thread_type == "OPD":
        return token is None or token.status == "COMPLETED"
    if thread.thread_type == "WARD":
        return admission is None or not admission.is_active
    return True



class CareThread(Base):
    __tablename__ = "care_threads"
    __table_args__ = (
        UniqueConstraint("staff_a_user_id", "staff_b_user_id", name="uq_care_threads_staff_pair"),
    )


    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    thread_type: Mapped[str] = mapped_column(String(10), index=True)  # OPD | WARD | STAFF
    opd_token_id: Mapped[Optional[str]] = mapped_column(
        String(50), ForeignKey("opd_queue.id"), unique=True, nullable=True
    )
    admission_id: Mapped[Optional[str]] = mapped_column(
        String(50), ForeignKey("admissions.id"), unique=True, nullable=True
    )
    patient_mrn: Mapped[Optional[str]] = mapped_column(String(50), index=True, nullable=True)
    # STAFF threads only. staff_a_user_id is always the smaller id, so each pair has one thread.
    staff_a_user_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("users.id"), nullable=True)
    staff_b_user_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("users.id"), nullable=True)
    last_activity_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now_naive)
    closed_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now_naive)



class CareMessage(Base):
    __tablename__ = "care_messages"


    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    thread_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("care_threads.id", ondelete="CASCADE"), index=True
    )
    sender_user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id"))
    sender_role: Mapped[str] = mapped_column(String(30))
    sender_name: Mapped[str] = mapped_column(String(150))
    body: Mapped[str] = mapped_column(String(1000))
    is_saved: Mapped[bool] = mapped_column(Boolean, default=False)
    saved_by_user_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("users.id"), nullable=True)
    saved_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    # Set the first time the other side opens the message. Hidden 24 hours later, deleted by cleanup.
    viewed_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now_naive, index=True)



def message_is_hidden(msg, now: datetime) -> bool:
    """True when a message was viewed more than VIEW_WINDOW ago and was never saved."""
    if msg.is_saved or msg.viewed_at is None:
        return False
    return msg.viewed_at <= now - VIEW_WINDOW



def visible_message_clause(now: datetime):
    """SQL filter that matches message_is_hidden(): keep saved, unviewed, or recently viewed."""
    return or_(
        CareMessage.is_saved.is_(True),
        CareMessage.viewed_at.is_(None),
        CareMessage.viewed_at > now - VIEW_WINDOW,
    )