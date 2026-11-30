"""
Care message cleanup.
Runs once per hour from main.py (wiring comes in the next step).


1. Stamp closed_at on threads that have just closed.
2. Remove messages cleared by the other side.
3. Remove unsaved messages older than 7 days.
4. Remove all messages in threads closed for more than 7 days.
5. Remove closed threads that have no messages left.
"""
import logging
from datetime import timedelta


from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession


from app.models.care import CareMessage, CareThread, thread_is_closed, utc_now_naive
from app.models.domain import InpatientAdmission, OpdQueue


logger = logging.getLogger(__name__)


RETENTION = timedelta(days=7)



async def run_care_cleanup(db: AsyncSession) -> dict:
    now = utc_now_naive()
    cutoff = now - RETENTION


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
            closing = thread.last_activity_at is not None and thread.last_activity_at < cutoff
        else:
            token = tokens.get(thread.opd_token_id) if thread.opd_token_id else None
            admission = admissions.get(thread.admission_id) if thread.admission_id else None
            closing = thread_is_closed(thread, token, admission)
        if closing:
            thread.closed_at = now
            stamped += 1


    cleared = (
        await db.execute(delete(CareMessage).where(CareMessage.cleared_at.is_not(None)))
    ).rowcount


    unsaved_old = (
        await db.execute(
            delete(CareMessage).where(
                CareMessage.is_saved.is_(False),
                CareMessage.created_at < cutoff,
            )
        )
    ).rowcount


    long_closed_threads = select(CareThread.id).where(
        CareThread.closed_at.is_not(None),
        CareThread.closed_at < cutoff,
    )
    closed_messages = (
        await db.execute(delete(CareMessage).where(CareMessage.thread_id.in_(long_closed_threads)))
    ).rowcount


    has_messages = select(CareMessage.id).where(CareMessage.thread_id == CareThread.id).exists()
    empty_threads = (
        await db.execute(
            delete(CareThread).where(
                CareThread.closed_at.is_not(None),
                CareThread.closed_at < cutoff,
                ~has_messages,
            )
        )
    ).rowcount


    await db.commit()


    counts = {
        "threads_closed": stamped,
        "cleared_removed": cleared,
        "unsaved_expired": unsaved_old,
        "closed_messages_removed": closed_messages,
        "empty_threads_removed": empty_threads,
    }
    logger.info("Care cleanup finished: %s", counts)
    return counts