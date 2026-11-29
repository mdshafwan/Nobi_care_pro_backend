import re
from datetime import date
from typing import List

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.security import get_current_user, require_roles
from app.models.domain import User, PatientProfile

router = APIRouter(prefix="/api/patients", tags=["Patient Lookup"])


def _age_from_dob(dob_value) -> int | None:
    """dob is stored as VARCHAR (ISO date string), so parse it safely."""
    if not dob_value:
        return None
    try:
        dob = date.fromisoformat(str(dob_value)[:10])
    except ValueError:
        return None
    today = date.today()
    return today.year - dob.year - ((today.month, today.day) < (dob.month, dob.day))


@router.get(
    "/search",
    dependencies=[Depends(require_roles(["receptionist", "admin", "super_admin"]))],
)
async def search_patients_by_phone(
    phone: str = Query(..., min_length=7, description="Digits of the phone number"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Live phone lookup for the receptionist intake form.
    Ignores formatting: '+1 (555) 902-1101' and '5559021101' both match.
    Partial input matches too, so typing 7 digits shows every close match.
    """
    digits = re.sub(r"\D", "", phone)
    if len(digits) < 7:
        return []

    # Strip non-digits from the stored phone in SQL, then compare digits only.
    stored_digits = func.regexp_replace(PatientProfile.phone, r"\D", "", "g")

    result = await db.execute(
        select(PatientProfile, User.email, User.username)
        .outerjoin(User, User.id == PatientProfile.user_id)
        .where(stored_digits.like(f"%{digits}%"))
        .order_by(PatientProfile.created_at.desc())
        .limit(5)
    )

    matches: List[dict] = []
    for profile, email, username in result.all():
        matches.append(
            {
                "mrn": profile.mrn,
                "name": profile.full_name,
                "phone": profile.phone,
                "dob": profile.dob,
                "age": _age_from_dob(profile.dob),
                "gender": profile.gender,
                "bloodGroup": profile.blood_group,
                "allergies": profile.allergies,
                "emergencyContact": profile.emergency_contact,
                "email": email or "",
                "username": username or "",
            }
        )
    return matches