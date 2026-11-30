from typing import List

from fastapi import APIRouter, Depends, Query
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.security import get_current_user, require_roles
from app.models.domain import DiseaseMaster, SymptomMaster, User


router = APIRouter(prefix="/api/masters", tags=["Symptom Checker Masters"])

MAX_RESULTS = 20
SEARCH_ROLES = ["doctor", "receptionist", "admin", "super_admin"]



def _like_pattern(term: str) -> str:
    """Escape LIKE wildcards so a typed % or _ is matched literally."""
    escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"



@router.get(
    "/diseases",
    dependencies=[Depends(require_roles(SEARCH_ROLES))],
)
async def search_diseases(
    q: str = Query("", max_length=100, description="Text typed by the user"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Searchable disease list for the diagnosis dropdown.
    Precautions are returned only to doctors.
    Diseases without an ICD-10 code are returned with icd10Code null;
    the diagnosis endpoints decide whether they can be picked.
    """
    term = q.strip()
    stmt = select(DiseaseMaster).where(DiseaseMaster.is_active.is_(True))

    if term:
        pattern = _like_pattern(term)
        stmt = stmt.where(
            or_(
                DiseaseMaster.display_name.ilike(pattern, escape="\\"),
                DiseaseMaster.original_name.ilike(pattern, escape="\\"),
            )
        )

    stmt = stmt.order_by(DiseaseMaster.display_name).limit(MAX_RESULTS)
    result = await db.execute(stmt)

    is_doctor = current_user.role == "doctor"
    rows: List[dict] = []
    for disease in result.scalars().all():
        item = {
            "id": disease.id,
            "originalName": disease.original_name,
            "displayName": disease.display_name,
            "icd10Code": disease.icd10_code,
        }
        if is_doctor:
            item["precautions"] = [
                p
                for p in (
                    disease.precaution_1,
                    disease.precaution_2,
                    disease.precaution_3,
                    disease.precaution_4,
                )
                if p
            ]
        rows.append(item)
    return rows



@router.get(
    "/symptoms",
    dependencies=[Depends(require_roles(SEARCH_ROLES))],
)
async def search_symptoms(
    q: str = Query("", max_length=100, description="Text typed by the user"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Searchable symptom list for the symptom multi-select.
    originalName is the value stored on the encounter, so it matches the checker.
    """
    term = q.strip()
    stmt = select(SymptomMaster).where(SymptomMaster.is_active.is_(True))

    if term:
        pattern = _like_pattern(term)
        stmt = stmt.where(
            or_(
                SymptomMaster.display_name.ilike(pattern, escape="\\"),
                SymptomMaster.original_name.ilike(pattern, escape="\\"),
            )
        )

    stmt = stmt.order_by(SymptomMaster.display_name).limit(MAX_RESULTS)
    result = await db.execute(stmt)

    return [
        {
            "id": symptom.id,
            "originalName": symptom.original_name,
            "displayName": symptom.display_name,
        }
        for symptom in result.scalars().all()
    ]