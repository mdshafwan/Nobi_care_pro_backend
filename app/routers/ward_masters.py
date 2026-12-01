import logging
import uuid
from typing import Any, Dict, List, Optional, Set

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator
from pydantic.alias_generators import to_camel
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.security import require_roles
from app.models.domain import (
    AuditLog,
    HospitalBed,
    HospitalWard,
    InpatientAdmission,
    User,
    utc_now_naive,
)


logger = logging.getLogger("nobicare.ward_masters")

router = APIRouter(prefix="/api/ops/ward-masters", tags=["Ward & Bed Masters"])

ADMIN_ROLES = ["admin", "super_admin"]
VACANT = "VACANT"
OCCUPIED = "OCCUPIED"


# ---------------------------------------------------------
# Requests (camelCase in, same as the other routers)
# ---------------------------------------------------------

class _CamelInput(BaseModel):
    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
        extra="forbid",
    )


def _clean_required(value: str) -> str:
    value = value.strip()
    if not value:
        raise ValueError("This field must not be blank")
    return value


class WardInput(_CamelInput):
    """Used for both add and rename."""
    name: str = Field(..., min_length=1, max_length=100)

    @field_validator("name")
    @classmethod
    def name_required(cls, value: str) -> str:
        return _clean_required(value)


class BedCreate(_CamelInput):
    ward_id: str = Field(..., min_length=1, max_length=50)
    bed_number: str = Field(..., min_length=1, max_length=50)
    bed_type: str = Field(..., min_length=1, max_length=50)
    daily_rate: float = Field(..., ge=0, le=1000000)

    @field_validator("ward_id", "bed_number", "bed_type")
    @classmethod
    def required_text(cls, value: str) -> str:
        return _clean_required(value)


class BedUpdate(_CamelInput):
    # Only the fields that are sent are changed. Explicit null is refused in the router.
    ward_id: Optional[str] = Field(default=None, min_length=1, max_length=50)
    bed_number: Optional[str] = Field(default=None, min_length=1, max_length=50)
    bed_type: Optional[str] = Field(default=None, min_length=1, max_length=50)
    daily_rate: Optional[float] = Field(default=None, ge=0, le=1000000)

    @field_validator("ward_id", "bed_number", "bed_type")
    @classmethod
    def optional_text(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        return _clean_required(value)


# ---------------------------------------------------------
# Helpers
# ---------------------------------------------------------

def _new_id(prefix: str, length: int) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:length].upper()}"


def _text(value: Any, default: str = "") -> str:
    if value is None:
        return default
    text = str(value).strip()
    return text or default


def _money(value: Any) -> float:
    return round(float(value), 2) + 0.0


def _is_vacant(bed: HospitalBed) -> bool:
    return (bed.status or "").upper() == VACANT


def _bed_out(bed: HospitalBed, has_history: bool) -> Dict[str, Any]:
    vacant = _is_vacant(bed)
    return {
        "id": bed.id,
        "ward": bed.ward_name,
        "bedNumber": bed.bed_number,
        "bedType": bed.bed_type,
        "status": bed.status,
        "assignedPatientMrn": bed.current_patient_mrn,
        "assignedPatientName": bed.current_patient_name,
        "dailyRate": float(bed.daily_rate or 0.0),
        "hasHistory": has_history,
        "canEdit": vacant,
        "canDelete": vacant and not has_history,
    }


def _ward_out(ward: HospitalWard, beds: List[HospitalBed], used_bed_ids: Set[str]) -> Dict[str, Any]:
    return {
        "id": ward.id,
        "name": ward.name,
        "bedCount": len(beds),
        "beds": [_bed_out(b, b.id in used_bed_ids) for b in beds],
    }


async def _used_bed_ids(db: AsyncSession, bed_ids: List[str]) -> Set[str]:
    """Bed ids that appear on at least one admission. Those beds cannot be deleted."""
    if not bed_ids:
        return set()
    res = await db.execute(
        select(InpatientAdmission.bed_id)
        .where(InpatientAdmission.bed_id.in_(bed_ids))
        .distinct()
    )
    return {row for row in res.scalars().all() if row}


async def _bed_has_history(db: AsyncSession, bed_id: str) -> bool:
    res = await db.execute(
        select(InpatientAdmission.id).where(InpatientAdmission.bed_id == bed_id).limit(1)
    )
    return res.first() is not None


async def _beds_for_ward(db: AsyncSession, ward_name: str) -> List[HospitalBed]:
    res = await db.execute(
        select(HospitalBed)
        .where(func.lower(HospitalBed.ward_name) == ward_name.lower())
        .order_by(HospitalBed.bed_number.asc())
    )
    return list(res.scalars().all())


async def _ward_payload(db: AsyncSession, ward: HospitalWard) -> Dict[str, Any]:
    beds = await _beds_for_ward(db, ward.name)
    used = await _used_bed_ids(db, [b.id for b in beds])
    return _ward_out(ward, beds, used)


async def _audit(db: AsyncSession, actor: User, action: str) -> None:
    """Written in the same transaction as the change. If the change rolls back, this rolls back too."""
    db.add(
        AuditLog(
            actor_id=_text(actor.staff_or_mrn_id, _text(actor.username, "unknown"))[:50],
            role=_text(actor.role, "unknown")[:30],
            action=action[:255],
            timestamp=utc_now_naive(),
        )
    )


async def _ward_or_404(db: AsyncSession, ward_id: str, lock: bool = False) -> HospitalWard:
    query = select(HospitalWard).where(HospitalWard.id == ward_id)
    if lock:
        query = query.with_for_update()
    ward = (await db.execute(query)).scalar_one_or_none()
    if ward is None:
        raise HTTPException(status_code=404, detail="Ward not found. Nothing was changed.")
    return ward


async def _bed_or_404(db: AsyncSession, bed_id: str, lock: bool = False) -> HospitalBed:
    query = select(HospitalBed).where(HospitalBed.id == bed_id)
    if lock:
        query = query.with_for_update()
    bed = (await db.execute(query)).scalar_one_or_none()
    if bed is None:
        raise HTTPException(status_code=404, detail="Bed not found. Nothing was changed.")
    return bed


async def _ensure_ward_name_free(db: AsyncSession, name: str, exclude_id: Optional[str] = None) -> None:
    query = select(HospitalWard.id).where(func.lower(HospitalWard.name) == name.lower())
    if exclude_id is not None:
        query = query.where(HospitalWard.id != exclude_id)
    if (await db.execute(query)).first() is not None:
        raise HTTPException(
            status_code=409,
            detail=f"A ward called '{name}' already exists. Nothing was changed.",
        )


async def _ensure_bed_number_free(db: AsyncSession, bed_number: str, exclude_id: Optional[str] = None) -> None:
    query = select(HospitalBed.id).where(func.lower(HospitalBed.bed_number) == bed_number.lower())
    if exclude_id is not None:
        query = query.where(HospitalBed.id != exclude_id)
    if (await db.execute(query)).first() is not None:
        raise HTTPException(
            status_code=409,
            detail=f"Bed number '{bed_number}' is already used. Nothing was changed.",
        )


def _refuse_empty_fields(changes: Dict[str, Any], fields: tuple) -> None:
    for field in fields:
        if field in changes and changes[field] is None:
            raise HTTPException(
                status_code=422,
                detail="A field that was sent is empty. Nothing was changed.",
            )


# ---------------------------------------------------------
# Startup backfill (called from main.py after init_db)
# ---------------------------------------------------------

async def backfill_wards_from_beds(db: AsyncSession) -> int:
    """
    Creates a hospital_wards row for each ward name used on a bed that has no ward row yet.
    Safe to run on every start. A second run creates nothing.
    """
    bed_names = (await db.execute(select(HospitalBed.ward_name).distinct())).scalars().all()
    existing = {
        _text(name).lower()
        for name in (await db.execute(select(HospitalWard.name))).scalars().all()
    }
    created = 0
    for raw in bed_names:
        name = _text(raw)
        if not name or name.lower() in existing:
            continue
        db.add(HospitalWard(id=_new_id("WRD", 8), name=name, created_at=utc_now_naive()))
        existing.add(name.lower())
        created += 1
    if created:
        await db.commit()
    return created


# ---------------------------------------------------------
# 1. List wards with their beds
# ---------------------------------------------------------

@router.get("")
async def list_ward_masters(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(ADMIN_ROLES)),
):
    wards = (
        await db.execute(select(HospitalWard).order_by(HospitalWard.name.asc()))
    ).scalars().all()
    beds = (
        await db.execute(select(HospitalBed).order_by(HospitalBed.bed_number.asc()))
    ).scalars().all()
    used = await _used_bed_ids(db, [b.id for b in beds])
    beds_by_ward: Dict[str, List[HospitalBed]] = {}
    for bed in beds:
        beds_by_ward.setdefault(_text(bed.ward_name).lower(), []).append(bed)
    return [
        _ward_out(ward, beds_by_ward.get(ward.name.lower(), []), used)
        for ward in wards
    ]


# ---------------------------------------------------------
# 2. Wards
# ---------------------------------------------------------

@router.post("/wards", status_code=201)
async def create_ward(
    payload: WardInput,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(ADMIN_ROLES)),
):
    try:
        await _ensure_ward_name_free(db, payload.name)
        ward = HospitalWard(id=_new_id("WRD", 8), name=payload.name, created_at=utc_now_naive())
        db.add(ward)
        await db.flush()
        await _audit(db, current_user, f"Ward added: {payload.name}")
        response = {
            "success": True,
            "message": f"Ward {payload.name} added.",
            "ward": _ward_out(ward, [], set()),
        }
        await db.commit()
    except HTTPException:
        await db.rollback()
        raise
    except IntegrityError:
        await db.rollback()
        logger.exception("Ward create conflict for %s", payload.name)
        raise HTTPException(
            status_code=409,
            detail="Another change was saved at the same time. Nothing was changed. Please refresh and try again.",
        )
    except Exception:
        await db.rollback()
        logger.exception("Ward create failed for %s", payload.name)
        raise HTTPException(
            status_code=500,
            detail="The ward could not be saved. Nothing was changed. Please try again.",
        )
    return response


@router.patch("/wards/{ward_id}")
async def rename_ward(
    ward_id: str,
    payload: WardInput,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(ADMIN_ROLES)),
):
    """
    Renames a ward and updates the ward name on its beds, in one transaction.
    Past admissions keep the ward name they were saved with.
    """
    try:
        ward = await _ward_or_404(db, ward_id, lock=True)
        old_name = ward.name
        new_name = payload.name
        if new_name != old_name:
            await _ensure_ward_name_free(db, new_name, exclude_id=ward.id)
            await db.execute(
                update(HospitalBed)
                .where(func.lower(HospitalBed.ward_name) == old_name.lower())
                .values(ward_name=new_name)
            )
            ward.name = new_name
            await _audit(db, current_user, f"Ward renamed: {old_name} to {new_name}")
        await db.flush()
        response = {
            "success": True,
            "message": f"Ward renamed to {new_name}.",
            "ward": await _ward_payload(db, ward),
        }
        await db.commit()
    except HTTPException:
        await db.rollback()
        raise
    except IntegrityError:
        await db.rollback()
        logger.exception("Ward rename conflict for %s", ward_id)
        raise HTTPException(
            status_code=409,
            detail="Another change was saved at the same time. Nothing was changed. Please refresh and try again.",
        )
    except Exception:
        await db.rollback()
        logger.exception("Ward rename failed for %s", ward_id)
        raise HTTPException(
            status_code=500,
            detail="The ward could not be saved. Nothing was changed. Please try again.",
        )
    return response


@router.delete("/wards/{ward_id}")
async def delete_ward(
    ward_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(ADMIN_ROLES)),
):
    """Deletes a ward only when no bed is in it."""
    try:
        ward = await _ward_or_404(db, ward_id, lock=True)
        bed_count = (
            await db.execute(
                select(func.count(HospitalBed.id)).where(
                    func.lower(HospitalBed.ward_name) == ward.name.lower()
                )
            )
        ).scalar() or 0
        if bed_count:
            raise HTTPException(
                status_code=409,
                detail=f"Ward {ward.name} still has {bed_count} bed(s). Delete or move them first. Nothing was changed.",
            )
        name = ward.name
        await db.delete(ward)
        await _audit(db, current_user, f"Ward deleted: {name}")
        response = {"success": True, "message": f"Ward {name} deleted.", "id": ward_id}
        await db.commit()
    except HTTPException:
        await db.rollback()
        raise
    except Exception:
        await db.rollback()
        logger.exception("Ward delete failed for %s", ward_id)
        raise HTTPException(
            status_code=500,
            detail="The ward could not be deleted. Nothing was changed. Please try again.",
        )
    return response


# ---------------------------------------------------------
# 3. Beds
# ---------------------------------------------------------

@router.post("/beds", status_code=201)
async def create_bed(
    payload: BedCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(ADMIN_ROLES)),
):
    """A new bed starts VACANT."""
    try:
        ward = await _ward_or_404(db, payload.ward_id, lock=True)
        await _ensure_bed_number_free(db, payload.bed_number)
        bed = HospitalBed(
            id=_new_id("BED", 8),
            ward_name=ward.name,
            bed_number=payload.bed_number,
            bed_type=payload.bed_type,
            status=VACANT,
            current_patient_mrn=None,
            current_patient_name=None,
            daily_rate=_money(payload.daily_rate),
        )
        db.add(bed)
        await db.flush()
        await _audit(db, current_user, f"Bed added: {bed.bed_number} in {ward.name}")
        response = {
            "success": True,
            "message": f"Bed {bed.bed_number} added to {ward.name}.",
            "bed": _bed_out(bed, False),
        }
        await db.commit()
    except HTTPException:
        await db.rollback()
        raise
    except IntegrityError:
        await db.rollback()
        logger.exception("Bed create conflict for %s", payload.bed_number)
        raise HTTPException(
            status_code=409,
            detail="Another change was saved at the same time. Nothing was changed. Please refresh and try again.",
        )
    except Exception:
        await db.rollback()
        logger.exception("Bed create failed for %s", payload.bed_number)
        raise HTTPException(
            status_code=500,
            detail="The bed could not be saved. Nothing was changed. Please try again.",
        )
    return response


@router.patch("/beds/{bed_id}")
async def update_bed(
    bed_id: str,
    payload: BedUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(ADMIN_ROLES)),
):
    """Edits a bed only while it is VACANT. Changes only the fields that were sent."""
    changes = payload.model_dump(exclude_unset=True)
    _refuse_empty_fields(changes, ("ward_id", "bed_number", "bed_type", "daily_rate"))
    try:
        bed = await _bed_or_404(db, bed_id, lock=True)
        if not _is_vacant(bed):
            raise HTTPException(
                status_code=409,
                detail=f"Bed {bed.bed_number} is occupied. Discharge the patient before editing it. Nothing was changed.",
            )
        if "ward_id" in changes:
            ward = await _ward_or_404(db, changes["ward_id"], lock=True)
            bed.ward_name = ward.name
        if "bed_number" in changes:
            await _ensure_bed_number_free(db, changes["bed_number"], exclude_id=bed.id)
            bed.bed_number = changes["bed_number"]
        if "bed_type" in changes:
            bed.bed_type = changes["bed_type"]
        if "daily_rate" in changes:
            bed.daily_rate = _money(changes["daily_rate"])
        if changes:
            await _audit(db, current_user, f"Bed {bed.id} updated: {', '.join(changes.keys())}")
        await db.flush()
        has_history = await _bed_has_history(db, bed.id)
        response = {
            "success": True,
            "message": f"Bed {bed.bed_number} updated.",
            "bed": _bed_out(bed, has_history),
        }
        await db.commit()
    except HTTPException:
        await db.rollback()
        raise
    except IntegrityError:
        await db.rollback()
        logger.exception("Bed update conflict for %s", bed_id)
        raise HTTPException(
            status_code=409,
            detail="Another change was saved at the same time. Nothing was changed. Please refresh and try again.",
        )
    except Exception:
        await db.rollback()
        logger.exception("Bed update failed for %s", bed_id)
        raise HTTPException(
            status_code=500,
            detail="The bed could not be saved. Nothing was changed. Please try again.",
        )
    return response


@router.delete("/beds/{bed_id}")
async def delete_bed(
    bed_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(ADMIN_ROLES)),
):
    """
    Deletes a bed only while it is VACANT and no admission has ever used it.
    Discharge is a separate action (release) and is never used here.
    """
    try:
        bed = await _bed_or_404(db, bed_id, lock=True)
        if not _is_vacant(bed):
            raise HTTPException(
                status_code=409,
                detail=f"Bed {bed.bed_number} is occupied. Discharge the patient before deleting it. Nothing was changed.",
            )
        if await _bed_has_history(db, bed.id):
            raise HTTPException(
                status_code=409,
                detail=f"Bed {bed.bed_number} has admission history, so it cannot be deleted. Nothing was changed.",
            )
        number = bed.bed_number
        await db.delete(bed)
        await _audit(db, current_user, f"Bed deleted: {number}")
        response = {"success": True, "message": f"Bed {number} deleted.", "id": bed_id}
        await db.commit()
    except HTTPException:
        await db.rollback()
        raise
    except Exception:
        await db.rollback()
        logger.exception("Bed delete failed for %s", bed_id)
        raise HTTPException(
            status_code=500,
            detail="The bed could not be deleted. Nothing was changed. Please try again.",
        )
    return response