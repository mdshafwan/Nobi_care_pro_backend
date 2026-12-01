import logging
import re
from typing import Annotated, Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from pydantic.alias_generators import to_camel
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.security import require_roles
from app.models.domain import AuditLog, DiseaseMaster, SymptomMaster, User, utc_now_naive


logger = logging.getLogger("nobicare.clinical_masters")


router = APIRouter(prefix="/api/ops/clinical-masters", tags=["Clinical Masters"])


ADMIN_ROLES = ["admin", "super_admin"]
# Format: one letter, two characters, then an optional dot and up to four more characters. Examples: A09, J06.9, E11.9
ICD10_PATTERN = re.compile(r"^[A-Z][0-9][0-9A-Z](\.[0-9A-Z]{1,4})?$")


DisplayName = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=150),
]


# ---------------------------------------------------------
# Request models
# ---------------------------------------------------------


class _CamelInput(BaseModel):
    """
    Requests come in as camelCase. Unknown fields are refused, so a request that
    tries to change a locked field (for example originalName) gets a 422.
    """

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
        extra="forbid",
    )


class DiseaseCreate(_CamelInput):
    # original_name is set from the display name and locks after creation.
    display_name: DisplayName


class DiseaseUpdate(_CamelInput):
    # No original_name field on purpose. Sending it returns 422.
    # Only fields that are sent are changed. An empty icd10_code clears the code.
    display_name: Optional[DisplayName] = None
    icd10_code: Optional[str] = Field(default=None, max_length=20)
    is_active: Optional[bool] = None


class SymptomCreate(_CamelInput):
    display_name: DisplayName


class SymptomUpdate(_CamelInput):
    # No original_name field on purpose. Sending it returns 422.
    display_name: Optional[DisplayName] = None
    is_active: Optional[bool] = None


# ---------------------------------------------------------
# Helpers
# ---------------------------------------------------------


def _clean_name(value: str) -> str:
    """Trims and collapses repeated spaces inside a display name."""
    return " ".join(value.split())


def _clean_icd10(value: Optional[str]) -> Optional[str]:
    """Only a code a person typed is stored. An empty value means no code."""
    if value is None:
        return None
    text = value.strip().upper()
    if text == "":
        return None
    if not ICD10_PATTERN.match(text):
        raise HTTPException(
            status_code=422,
            detail="The ICD-10 code must look like A09 or J06.9. Nothing was changed.",
        )
    return text


def _changes_text(changes: Dict[str, Any]) -> str:
    return ", ".join(f"{key}={value}" for key, value in changes.items())


async def _audit(db: AsyncSession, actor: User, action: str) -> None:
    """Written in the same transaction as the change. If the change rolls back, the audit row rolls back too."""
    db.add(
        AuditLog(
            actor_id=str(actor.staff_or_mrn_id or actor.username or "unknown")[:50],
            role=str(actor.role or "unknown")[:30],
            action=action[:255],
            timestamp=utc_now_naive(),
        )
    )


async def _row_or_404(db: AsyncSession, model, row_id: int, label: str, lock: bool = False):
    query = select(model).where(model.id == row_id)
    if lock:
        query = query.with_for_update()
    row = (await db.execute(query)).scalar_one_or_none()
    if row is None:
        raise HTTPException(
            status_code=404,
            detail=f"This {label} was not found. Nothing was changed.",
        )
    return row


async def _ensure_display_name_free(
    db: AsyncSession,
    model,
    label: str,
    name: str,
    exclude_id: Optional[int] = None,
) -> None:
    """Display names are unique across all rows, ignoring case, so a pick is never ambiguous."""
    query = select(model.id).where(func.lower(model.display_name) == name.lower())
    if exclude_id is not None:
        query = query.where(model.id != exclude_id)
    if (await db.execute(query)).first() is not None:
        raise HTTPException(
            status_code=409,
            detail=f"A {label} called '{name}' already exists. Nothing was changed.",
        )


async def _ensure_original_name_free(db: AsyncSession, model, label: str, name: str) -> None:
    """A new row's original name must not match any existing original name, ignoring case."""
    query = select(model.id).where(func.lower(model.original_name) == name.lower())
    if (await db.execute(query)).first() is not None:
        raise HTTPException(
            status_code=409,
            detail=f"The name '{name}' is already used by another {label}. Choose a different name. Nothing was changed.",
        )


def _disease_out(row: DiseaseMaster) -> Dict[str, Any]:
    return {
        "id": row.id,
        "originalName": row.original_name,
        "displayName": row.display_name,
        "icd10Code": row.icd10_code,
        "isActive": bool(row.is_active),
    }


def _symptom_out(row: SymptomMaster) -> Dict[str, Any]:
    return {
        "id": row.id,
        "originalName": row.original_name,
        "displayName": row.display_name,
        "isActive": bool(row.is_active),
    }


# ---------------------------------------------------------
# Diseases
# ---------------------------------------------------------


@router.get("/diseases")
async def list_diseases(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(ADMIN_ROLES)),
):
    """Every disease, active and off. Precautions are not part of this screen."""
    result = await db.execute(
        select(DiseaseMaster).order_by(DiseaseMaster.display_name.asc())
    )
    return [_disease_out(row) for row in result.scalars().all()]


@router.post("/diseases", status_code=201)
async def create_disease(
    payload: DiseaseCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(ADMIN_ROLES)),
):
    try:
        name = _clean_name(payload.display_name)
        await _ensure_display_name_free(db, DiseaseMaster, "disease", name)
        await _ensure_original_name_free(db, DiseaseMaster, "disease", name)
        row = DiseaseMaster(
            original_name=name,
            display_name=name,
            icd10_code=None,
            is_active=True,
        )
        db.add(row)
        await db.flush()
        await _audit(db, current_user, f"Disease {row.id} created: {row.display_name}")
        response = _disease_out(row)
        await db.commit()
    except HTTPException:
        await db.rollback()
        raise
    except IntegrityError:
        await db.rollback()
        logger.exception("Disease create conflict for %s", payload.display_name)
        raise HTTPException(
            status_code=409,
            detail="Another change was saved at the same time. Nothing was changed. Please refresh and try again.",
        )
    except Exception:
        await db.rollback()
        logger.exception("Disease create failed for %s", payload.display_name)
        raise HTTPException(
            status_code=500,
            detail="The disease could not be saved. Nothing was changed. Please try again.",
        )
    return response


@router.patch("/diseases/{disease_id}")
async def update_disease(
    disease_id: int,
    payload: DiseaseUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(ADMIN_ROLES)),
):
    """
    Changes only the fields that were sent. Nothing is deleted.
    Turning a disease off hides it from new picks only. Saved diagnoses are not changed.
    """
    changes = payload.model_dump(exclude_unset=True)
    if ("display_name" in changes and changes["display_name"] is None) or (
        "is_active" in changes and changes["is_active"] is None
    ):
        raise HTTPException(
            status_code=422,
            detail="A field that was sent is empty. Nothing was changed.",
        )
    try:
        row = await _row_or_404(db, DiseaseMaster, disease_id, "disease", lock=True)

        if "display_name" in changes:
            name = _clean_name(changes["display_name"])
            await _ensure_display_name_free(db, DiseaseMaster, "disease", name, exclude_id=row.id)
            row.display_name = name
            changes["display_name"] = name

        if "icd10_code" in changes:
            code = _clean_icd10(changes["icd10_code"])
            row.icd10_code = code
            changes["icd10_code"] = code

        if "is_active" in changes:
            row.is_active = bool(changes["is_active"])

        if changes:
            await _audit(
                db,
                current_user,
                f"Disease {row.id} ({row.original_name}) updated: {_changes_text(changes)}",
            )
        await db.flush()
        response = _disease_out(row)
        await db.commit()
    except HTTPException:
        await db.rollback()
        raise
    except IntegrityError:
        await db.rollback()
        logger.exception("Disease update conflict for %s", disease_id)
        raise HTTPException(
            status_code=409,
            detail="Another change was saved at the same time. Nothing was changed. Please refresh and try again.",
        )
    except Exception:
        await db.rollback()
        logger.exception("Disease update failed for %s", disease_id)
        raise HTTPException(
            status_code=500,
            detail="The disease could not be saved. Nothing was changed. Please try again.",
        )
    return response


# ---------------------------------------------------------
# Symptoms
# ---------------------------------------------------------


@router.get("/symptoms")
async def list_symptoms(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(ADMIN_ROLES)),
):
    """Every symptom, active and off."""
    result = await db.execute(
        select(SymptomMaster).order_by(SymptomMaster.display_name.asc())
    )
    return [_symptom_out(row) for row in result.scalars().all()]


@router.post("/symptoms", status_code=201)
async def create_symptom(
    payload: SymptomCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(ADMIN_ROLES)),
):
    try:
        name = _clean_name(payload.display_name)
        await _ensure_display_name_free(db, SymptomMaster, "symptom", name)
        await _ensure_original_name_free(db, SymptomMaster, "symptom", name)
        row = SymptomMaster(
            original_name=name,
            display_name=name,
            is_active=True,
        )
        db.add(row)
        await db.flush()
        await _audit(db, current_user, f"Symptom {row.id} created: {row.display_name}")
        response = _symptom_out(row)
        await db.commit()
    except HTTPException:
        await db.rollback()
        raise
    except IntegrityError:
        await db.rollback()
        logger.exception("Symptom create conflict for %s", payload.display_name)
        raise HTTPException(
            status_code=409,
            detail="Another change was saved at the same time. Nothing was changed. Please refresh and try again.",
        )
    except Exception:
        await db.rollback()
        logger.exception("Symptom create failed for %s", payload.display_name)
        raise HTTPException(
            status_code=500,
            detail="The symptom could not be saved. Nothing was changed. Please try again.",
        )
    return response


@router.patch("/symptoms/{symptom_id}")
async def update_symptom(
    symptom_id: int,
    payload: SymptomUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(ADMIN_ROLES)),
):
    """
    Changes the display name or on/off only. original_name is locked, because the symptom checker matches on it.
    Turning a symptom off hides it from new picks only.
    """
    changes = payload.model_dump(exclude_unset=True)
    if ("display_name" in changes and changes["display_name"] is None) or (
        "is_active" in changes and changes["is_active"] is None
    ):
        raise HTTPException(
            status_code=422,
            detail="A field that was sent is empty. Nothing was changed.",
        )
    try:
        row = await _row_or_404(db, SymptomMaster, symptom_id, "symptom", lock=True)

        if "display_name" in changes:
            name = _clean_name(changes["display_name"])
            await _ensure_display_name_free(db, SymptomMaster, "symptom", name, exclude_id=row.id)
            row.display_name = name
            changes["display_name"] = name

        if "is_active" in changes:
            row.is_active = bool(changes["is_active"])

        if changes:
            await _audit(
                db,
                current_user,
                f"Symptom {row.id} ({row.original_name}) updated: {_changes_text(changes)}",
            )
        await db.flush()
        response = _symptom_out(row)
        await db.commit()
    except HTTPException:
        await db.rollback()
        raise
    except IntegrityError:
        await db.rollback()
        logger.exception("Symptom update conflict for %s", symptom_id)
        raise HTTPException(
            status_code=409,
            detail="Another change was saved at the same time. Nothing was changed. Please refresh and try again.",
        )
    except Exception:
        await db.rollback()
        logger.exception("Symptom update failed for %s", symptom_id)
        raise HTTPException(
            status_code=500,
            detail="The symptom could not be saved. Nothing was changed. Please try again.",
        )
    return response