"""
Care message cleanup.
Runs once per hour from main.py.



1. Stamp closed_at on threads that have just closed.
2. Remove viewed messages whose 24-hour window has passed. Saved messages are kept.
3. Remove unread, unsaved messages older than 7 days.
4. Remove all messages in threads closed for more than 7 days.
5. Remove closed threads that have no messages left.
"""
import logging
from datetime import timedelta



from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession



from app.models.care import (
    UNREAD_LIFETIME,
    VIEW_WINDOW,
    CareMessage,
    CareThread,
    thread_is_closed,
    utc_now_naive,
)
from app.models.domain import InpatientAdmission, OpdQueue



logger = logging.getLogger(__name__)



RETENTION = timedelta(days=7)  # closed threads and their messages




async def run_care_cleanup(db: AsyncSession) -> dict:
    now = utc_now_naive()
    closed_cutoff = now - RETENTION
    view_cutoff = now - VIEW_WINDOW
    unread_cutoff = now - UNREAD_LIFETIME



    open_threads = (
        await db.execute(select(CareThread).where(CareThread.closed_at.is_(None)))
    ).scalars().all()



    token_ids = [t.opd_token_id for t in open_threads if t.opd_token_id]
    admission_ids = [t.admission_id for t in open_threads if t.admission_id]



    tokens: dict[str, OpdQueue] = {}
    admissions: dict[str, InpatientAdmission] = {}
    if token_ids:
        rows = await db.execute(select(OpdQueue).where(OpdQueue.id.in_(token_ids)))
        tokens = {r.id: r for r in rows.scalars().all()}
    if admission_ids:
        rows = await db.execute(select(InpatientAdmission).where(InpatientAdmission.id.in_(admission_ids)))
        admissions = {r.id: r for r in rows.scalars().all()}



    stamped = 0
    for thread in open_threads:
        if thread.thread_type == "STAFF":
            closing = thread.last_activity_at is not None and thread.last_activity_at < closed_cutoff
        else:
            token = tokens.get(thread.opd_token_id) if thread.opd_token_id else None
            admission = admissions.get(thread.admission_id) if thread.admission_id else None
            closing = thread_is_closed(thread, token, admission)
        if closing:
            thread.closed_at = now
            stamped += 1



    viewed_expired = (
        await db.execute(
            delete(CareMessage).where(
                CareMessage.is_saved.is_(False),
                CareMessage.viewed_at.is_not(None),
                CareMessage.viewed_at <= view_cutoff,
            )
        )
    ).rowcount



    unread_expired = (
        await db.execute(
            delete(CareMessage).where(
                CareMessage.is_saved.is_(False),
                CareMessage.viewed_at.is_(None),
                CareMessage.created_at < unread_cutoff,
            )
        )
    ).rowcount



    long_closed_threads = select(CareThread.id).where(
        CareThread.closed_at.is_not(None),
        CareThread.closed_at < closed_cutoff,
    )
    closed_messages = (
        await db.execute(delete(CareMessage).where(CareMessage.thread_id.in_(long_closed_threads)))
    ).rowcount



    has_messages = select(CareMessage.id).where(CareMessage.thread_id == CareThread.id).exists()
    empty_threads = (
        await db.execute(
            delete(CareThread).where(
                CareThread.closed_at.is_not(None),
                CareThread.closed_at < closed_cutoff,
                ~has_messages,
            )
        )
    ).rowcount



    await db.commit()



    counts = {
        "threads_closed": stamped,
        "viewed_expired": viewed_expired,
        "unread_expired": unread_expired,
        "closed_messages_removed": closed_messages,
        "empty_threads_removed": empty_threads,
    }
    logger.info("Care cleanup finished: %s", counts)
    return counts