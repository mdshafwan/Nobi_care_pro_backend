import logging
import re
import secrets
from datetime import date, datetime
from typing import Literal, Optional


from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator
from pydantic.alias_generators import to_camel
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession


from app.core.database import get_db
from app.core.security import get_password_hash, require_roles
from app.models.domain import (
    AuditLog,
    InpatientAdmission,
    OpdQueue,
    PatientProfile,
    User,
    utc_now_naive,
)


logger = logging.getLogger("nobicare.staff_users")


router = APIRouter(prefix="/api/ops/staff-users", tags=["Staff & Patient Accounts"])


ADMIN_ROLES = ["admin"]
LISTED_ROLES = ["admin", "doctor", "receptionist", "patient"]
STAFF_ROLES = ["admin", "doctor", "receptionist"]
STAFF_PREFIX = {"admin": "ADM-", "doctor": "DOC-", "receptionist": "REC-"}
OPD_FEE_MAX = 999999.99
# A token in one of these statuses is finished. Any other status counts as open.
CLOSED_TOKEN_STATUSES = ["COMPLETED", "CANCELLED"]
GENDER_OPTIONS = {"male": "Male", "female": "Female", "other": "Other"}
USERNAME_PATTERN = re.compile(r"^[a-z0-9._-]{3,100}$")
# Patients registered without an email get this placeholder. The page never shows it.
INTERNAL_EMAIL_SUFFIX = "@patient.nobipro.internal"
TEMP_PASSWORD_MIN = 8
TEMP_PASSWORD_MAX_BYTES = 72






class _CamelInput(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, extra="forbid")






class StaffCreate(_CamelInput):
    full_name: str = Field(..., min_length=1, max_length=150)
    email: str = Field(..., min_length=3, max_length=150)
    password: str = Field(..., min_length=8, max_length=72)
    role: Literal["admin", "doctor", "receptionist"]
    specialty: Optional[str] = Field(default=None, max_length=100)
    chamber: Optional[str] = Field(default=None, max_length=50)





    @field_validator("full_name")
    @classmethod
    def _clean_name(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Enter the full name.")
        return cleaned





    @field_validator("email")
    @classmethod
    def _clean_email(cls, value: str) -> str:
        cleaned = value.strip().lower()
        at = cleaned.find("@")
        if at < 1 or "." not in cleaned[at + 1:] or cleaned.endswith("."):
            raise ValueError("Enter a valid email address.")
        return cleaned





    @field_validator("specialty", "chamber")
    @classmethod
    def _clean_optional(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        return value.strip() or None






class StaffStatusChange(_CamelInput):
    is_active: bool






class OpdFeeChange(_CamelInput):
    opd_fee: float = Field(..., gt=0, le=OPD_FEE_MAX)





    @field_validator("opd_fee")
    @classmethod
    def _round_fee(cls, value: float) -> float:
        return round(value, 2)






class StaffDetailsUpdate(_CamelInput):
    # Every field is optional. A field that is not sent keeps its saved value.
    # A blank text field clears an optional value.
    # Checked in the route, so the error text can be shown in the Edit box.
    full_name: Optional[str] = None
    email: Optional[str] = None
    username: Optional[str] = None
    phone: Optional[str] = None
    role: Optional[str] = None
    specialty: Optional[str] = None
    chamber: Optional[str] = None
    gender: Optional[str] = None
    dob: Optional[str] = None
    emergency_contact: Optional[str] = None
    address: Optional[str] = None
    attendant_name: Optional[str] = None
    attendant_relation: Optional[str] = None
    attendant_phone: Optional[str] = None






class TemporaryPasswordSet(_CamelInput):
    temporary_password: Optional[str] = None






def _row(user: User, current_user: User, profile: Optional[PatientProfile] = None) -> dict:
    # Patient fields come from the patients table.
    # Allergies and blood group are never sent to the page.
    return {
        "id": user.id,
        "staffOrMrnId": user.staff_or_mrn_id,
        "fullName": user.full_name,
        "role": user.role,
        "username": user.username,
        "email": user.email,
        "phone": profile.phone if profile is not None else user.phone,
        "department": user.department,
        "chamber": user.chamber,
        "opdFee": user.opd_fee if user.role == "doctor" else None,
        "gender": profile.gender if profile is not None else None,
        "dob": profile.dob if profile is not None else None,
        "address": profile.address if profile is not None else None,
        "emergencyContact": profile.emergency_contact if profile is not None else None,
        "attendantName": profile.attendant_name if profile is not None else None,
        "attendantRelation": profile.attendant_relation if profile is not None else None,
        "attendantPhone": profile.attendant_phone if profile is not None else None,
        "isActive": bool(user.is_active),
        "isOnDuty": bool(user.is_on_duty),
        "isCurrentUser": user.id == current_user.id,
        "createdAt": (user.created_at.isoformat() + "Z") if user.created_at else None,
    }






def _state(user: User, profile: Optional[PatientProfile]) -> tuple:
    # Snapshot of every saved field the Edit form can change. Used to tell whether anything changed.
    profile_part = None
    if profile is not None:
        profile_part = (
            profile.full_name,
            profile.phone,
            profile.gender,
            profile.dob,
            profile.emergency_contact,
            profile.address,
            profile.attendant_name,
            profile.attendant_relation,
            profile.attendant_phone,
        )
    return (
        user.full_name,
        user.email,
        user.username,
        user.phone,
        user.role,
        user.department,
        user.chamber,
        user.opd_fee,
        profile_part,
    )






async def _load_profile(db: AsyncSession, user: User) -> Optional[PatientProfile]:
    if user.role != "patient":
        return None
    result = await db.execute(select(PatientProfile).where(PatientProfile.user_id == user.id))
    return result.scalars().first()






def _audit(db: AsyncSession, actor: User, action: str) -> None:
    db.add(AuditLog(
        actor_id=actor.staff_or_mrn_id or actor.username,
        role=actor.role,
        action=action[:255],
        timestamp=utc_now_naive(),
    ))






def _valid_email(value: str) -> bool:
    # value must already be trimmed and lowercased
    at = value.find("@")
    return not (at < 1 or "." not in value[at + 1:] or value.endswith("."))






def _check_length(value: Optional[str], limit: int, label: str) -> None:
    if value is not None and len(value) > limit:
        raise HTTPException(
            status_code=422,
            detail=f"The {label} is too long. Nothing was changed.",
        )






def _keep_or_set(value: Optional[str], current: Optional[str]) -> Optional[str]:
    # None means the field was not sent, so the saved value is kept. A blank string clears it.
    if value is None:
        return current
    return value.strip() or None






def _parse_dob(value: str) -> str:
    try:
        parsed = datetime.strptime(value.strip(), "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(
            status_code=422,
            detail="Enter a valid date of birth. Nothing was changed.",
        )
    if parsed > date.today() or parsed.year < 1900:
        raise HTTPException(
            status_code=422,
            detail="Enter a valid date of birth. Nothing was changed.",
        )
    return parsed.isoformat()






async def _login_name_taken(db: AsyncSession, user_id: int, value: Optional[str]) -> bool:
    # True if another account already uses this value as an email, username or System ID.
    if not value:
        return False
    v = value.lower()
    result = await db.execute(
        select(User.id).where(
            User.id != user_id,
            or_(
                func.lower(User.email) == v,
                func.lower(User.username) == v,
                func.upper(User.staff_or_mrn_id) == v.upper(),
            ),
        ).limit(1)
    )
    return result.first() is not None






async def _doctor_has_open_work(db: AsyncSession, full_name: str) -> bool:
    # Tokens and admissions store the doctor's name as text, so the name is the link.
    token = await db.execute(
        select(OpdQueue.id).where(
            OpdQueue.doctor_name == full_name,
            ~OpdQueue.status.in_(CLOSED_TOKEN_STATUSES),
        ).limit(1)
    )
    if token.first() is not None:
        return True
    admission = await db.execute(
        select(InpatientAdmission.id).where(
            InpatientAdmission.attending_physician == full_name,
            InpatientAdmission.is_active.is_(True),
        ).limit(1)
    )
    return admission.first() is not None






@router.get("")
async def list_staff_and_patients(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(ADMIN_ROLES)),
):
    result = await db.execute(
        select(User, PatientProfile)
        .outerjoin(PatientProfile, PatientProfile.user_id == User.id)
        .where(User.role.in_(LISTED_ROLES))
        .order_by(User.role, User.full_name)
    )
    return [_row(u, current_user, p) for u, p in result.all()]






@router.post("", status_code=201)
async def create_staff_account(
    body: StaffCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(ADMIN_ROLES)),
):
    if body.role == "doctor" and not body.specialty:
        raise HTTPException(
            status_code=422,
            detail="Enter the specialty for a doctor. Nothing was changed.",
        )





    try:
        taken = await db.execute(
            select(User.id).where(
                or_(
                    func.lower(User.email) == body.email,
                    func.lower(User.username) == body.email,
                )
            )
        )
        if taken.first() is not None:
            raise HTTPException(
                status_code=409,
                detail="This email is already in use. Nothing was changed.",
            )





        staff_id = None
        for _ in range(20):
            candidate = f"{STAFF_PREFIX[body.role]}{secrets.randbelow(1000000):06d}"
            clash = await db.execute(
                select(User.id).where(User.staff_or_mrn_id == candidate)
            )
            if clash.first() is None:
                staff_id = candidate
                break
        if staff_id is None:
            raise HTTPException(
                status_code=500,
                detail="Could not make a unique staff ID. Nothing was changed. Please try again.",
            )





        user = User(
            staff_or_mrn_id=staff_id,
            role=body.role,
            username=body.email,
            password_hash=get_password_hash(body.password),
            full_name=body.full_name,
            email=body.email,
            department=body.specialty if body.role == "doctor" else None,
            chamber=body.chamber if body.role == "doctor" else None,
            # No fee at creation. A doctor's fee is set in System Masters, and
            # intake will not book a doctor until it is set.
            opd_fee=None,
            is_active=True,
        )
        db.add(user)
        _audit(db, current_user, f"Staff account created: {staff_id} ({body.role})")
        await db.commit()
        await db.refresh(user)





        return {
            "success": True,
            "message": f"{body.role.title()} account created. Staff ID: {staff_id}.",
            "user": _row(user, current_user),
        }





    except HTTPException:
        await db.rollback()
        raise
    except IntegrityError:
        await db.rollback()
        raise HTTPException(
            status_code=409,
            detail="Another change was saved at the same time. Nothing was changed. Please refresh and try again.",
        )
    except Exception:
        await db.rollback()
        logger.exception("Staff account create failed")
        raise HTTPException(
            status_code=500,
            detail="The account could not be saved. Nothing was changed. Please try again.",
        )






@router.patch("/{user_id}/status")
async def change_account_status(
    user_id: int,
    body: StaffStatusChange,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(ADMIN_ROLES)),
):
    try:
        user = await db.get(User, user_id)
        if user is None or user.role not in LISTED_ROLES:
            raise HTTPException(
                status_code=404,
                detail="This account was not found. Nothing was changed.",
            )
        if user.id == current_user.id and not body.is_active:
            raise HTTPException(
                status_code=409,
                detail="You cannot suspend your own account. Nothing was changed.",
            )





        word = "active" if body.is_active else "suspended"
        if bool(user.is_active) == body.is_active:
            message = f"{user.full_name} is already {word}. Nothing was changed."
        else:
            user.is_active = body.is_active
            _audit(
                db,
                current_user,
                f"Account {'activated' if body.is_active else 'suspended'}: {user.staff_or_mrn_id}",
            )
            await db.commit()
            await db.refresh(user)
            message = f"{user.full_name} is {word}."





        profile = await _load_profile(db, user)
        return {"success": True, "message": message, "user": _row(user, current_user, profile)}





    except HTTPException:
        await db.rollback()
        raise
    except IntegrityError:
        await db.rollback()
        raise HTTPException(
            status_code=409,
            detail="Another change was saved at the same time. Nothing was changed. Please refresh and try again.",
        )
    except Exception:
        await db.rollback()
        logger.exception("Staff account status change failed")
        raise HTTPException(
            status_code=500,
            detail="The status could not be changed. Nothing was changed. Please try again.",
        )






@router.patch("/{user_id}/opd-fee")
async def change_doctor_opd_fee(
    user_id: int,
    body: OpdFeeChange,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(ADMIN_ROLES)),
):
    try:
        user = await db.get(User, user_id)
        if user is None or user.role != "doctor":
            raise HTTPException(
                status_code=404,
                detail="This doctor was not found. Nothing was changed.",
            )





        new_fee = body.opd_fee
        if user.opd_fee is not None and round(float(user.opd_fee), 2) == new_fee:
            message = f"{user.full_name}'s OPD fee is already ₹{new_fee:,.2f}. Nothing was changed."
        else:
            user.opd_fee = new_fee
            _audit(
                db,
                current_user,
                f"OPD fee changed: {user.staff_or_mrn_id} to ₹{new_fee:.2f}",
            )
            await db.commit()
            await db.refresh(user)
            message = f"{user.full_name}'s OPD fee is now ₹{new_fee:,.2f}."





        return {"success": True, "message": message, "user": _row(user, current_user)}





    except HTTPException:
        await db.rollback()
        raise
    except IntegrityError:
        await db.rollback()
        raise HTTPException(
            status_code=409,
            detail="Another change was saved at the same time. Nothing was changed. Please refresh and try again.",
        )
    except Exception:
        await db.rollback()
        logger.exception("Doctor OPD fee change failed")
        raise HTTPException(
            status_code=500,
            detail="The OPD fee could not be saved. Nothing was changed. Please try again.",
        )






@router.patch("/{user_id}/details")
async def update_account_details(
    user_id: int,
    body: StaffDetailsUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(ADMIN_ROLES)),
):
    try:
        user = await db.get(User, user_id)
        if user is None or user.role not in LISTED_ROLES:
            raise HTTPException(
                status_code=404,
                detail="This account was not found. Nothing was changed.",
            )





        profile = await _load_profile(db, user)
        before = _state(user, profile)
        old_role = user.role
        old_name = user.full_name
        old_email = (user.email or "").lower()
        old_username = (user.username or "").lower()
        is_patient = old_role == "patient"





        # Name
        full_name = user.full_name if body.full_name is None else body.full_name.strip()
        if not full_name:
            raise HTTPException(
                status_code=422,
                detail="Enter the full name. Nothing was changed.",
            )
        _check_length(full_name, 150, "full name")





        # Role. System ID and MRN never change. Patients always stay patients.
        if is_patient:
            if body.role not in (None, "patient"):
                raise HTTPException(
                    status_code=422,
                    detail="Patient accounts keep the patient role. Nothing was changed.",
                )
            new_role = "patient"
        else:
            new_role = old_role if body.role is None else body.role.strip().lower()
            if new_role not in STAFF_ROLES:
                raise HTTPException(
                    status_code=422,
                    detail="Choose Hospital Administrator, Doctor or Receptionist. Nothing was changed.",
                )
            # Blocking your own role change also means the last active admin can never remove itself.
            if new_role != old_role and user.id == current_user.id:
                raise HTTPException(
                    status_code=409,
                    detail="You cannot change your own role. Nothing was changed.",
                )





        # A doctor's name is stored as text on tokens and admissions. Renaming a doctor,
        # or moving them to another role, is blocked while they have open work.
        if old_role == "doctor" and (new_role != "doctor" or full_name != old_name):
            if await _doctor_has_open_work(db, old_name):
                raise HTTPException(
                    status_code=409,
                    detail=f"{old_name} has an open token or an admitted patient. Finish those first. Nothing was changed.",
                )





        # Email
        raw_email = user.email if body.email is None else body.email
        cleaned_email = (raw_email or "").strip().lower()
        if is_patient and not cleaned_email:
            # Blank patient email: keep the internal placeholder, otherwise clear the email.
            new_email = user.email if old_email.endswith(INTERNAL_EMAIL_SUFFIX) else None
        else:
            if not cleaned_email:
                raise HTTPException(
                    status_code=422,
                    detail="Enter the email. Nothing was changed.",
                )
            if len(cleaned_email) > 150 or not _valid_email(cleaned_email):
                raise HTTPException(
                    status_code=422,
                    detail="Enter a valid email address. Nothing was changed.",
                )
            new_email = cleaned_email





        # Username. Staff usernames were made from the email. If the username still matches
        # the old email, it follows the new email so login by username keeps working.
        requested_username = None if body.username is None else body.username.strip().lower()
        if requested_username is None or requested_username == old_username:
            if not is_patient and old_username and old_username == old_email:
                new_username = new_email
            else:
                new_username = user.username
        else:
            if not USERNAME_PATTERN.match(requested_username):
                raise HTTPException(
                    status_code=422,
                    detail="The username must be 3 to 100 characters: lowercase letters, numbers, dot, underscore or hyphen. Nothing was changed.",
                )
            new_username = requested_username





        # Email and username must not belong to another account
        if new_email != user.email and await _login_name_taken(db, user.id, new_email):
            raise HTTPException(
                status_code=409,
                detail="This email is already in use. Nothing was changed.",
            )
        if new_username != user.username and await _login_name_taken(db, user.id, new_username):
            raise HTTPException(
                status_code=409,
                detail="This username is already in use. Nothing was changed.",
            )





        # Phone. Patients need one, and it must be unique across patients.
        current_phone = (profile.phone if profile is not None else user.phone) or None
        new_phone = _keep_or_set(body.phone, current_phone)
        if is_patient and not new_phone:
            raise HTTPException(
                status_code=422,
                detail="Enter the phone number. Nothing was changed.",
            )
        _check_length(new_phone, 50, "phone number")
        if is_patient and new_phone != current_phone:
            own_mrn = profile.mrn if profile is not None else user.staff_or_mrn_id
            clash = await db.execute(
                select(PatientProfile.mrn).where(
                    PatientProfile.phone == new_phone,
                    PatientProfile.mrn != own_mrn,
                ).limit(1)
            )
            if clash.first() is not None:
                raise HTTPException(
                    status_code=409,
                    detail="Another patient already uses this phone number. Nothing was changed.",
                )





        # Doctor fields. Other roles have no specialty or chamber, and no OPD fee.
        if new_role == "doctor":
            raw_specialty = user.department if body.specialty is None else body.specialty
            new_specialty = (raw_specialty or "").strip() or None
            if not new_specialty:
                raise HTTPException(
                    status_code=422,
                    detail="Enter the specialty for a doctor. Nothing was changed.",
                )
            _check_length(new_specialty, 100, "specialty")
            new_chamber = _keep_or_set(body.chamber, user.chamber)
            _check_length(new_chamber, 50, "chamber")
        else:
            new_specialty = None
            new_chamber = None
        # The fee stays with the doctor. It is cleared when the doctor leaves the role.
        new_fee = user.opd_fee if new_role == "doctor" else None





        # Patient profile fields. Allergies and blood group are not editable here.
        new_gender = new_dob = new_emergency = new_address = None
        new_att_name = new_att_relation = new_att_phone = None
        if is_patient and profile is not None:
            if body.gender is None:
                new_gender = profile.gender
            else:
                new_gender = GENDER_OPTIONS.get(body.gender.strip().lower())
                if new_gender is None:
                    raise HTTPException(
                        status_code=422,
                        detail="Choose Male, Female or Other. Nothing was changed.",
                    )
            new_dob = profile.dob if body.dob is None else _parse_dob(body.dob)
            new_emergency = _keep_or_set(body.emergency_contact, profile.emergency_contact)
            new_address = _keep_or_set(body.address, profile.address)
            new_att_name = _keep_or_set(body.attendant_name, profile.attendant_name)
            new_att_relation = _keep_or_set(body.attendant_relation, profile.attendant_relation)
            new_att_phone = _keep_or_set(body.attendant_phone, profile.attendant_phone)
            _check_length(new_emergency, 150, "emergency contact")
            _check_length(new_address, 255, "address")
            _check_length(new_att_name, 150, "attendant name")
            _check_length(new_att_relation, 50, "attendant relation")
            _check_length(new_att_phone, 50, "attendant phone")





        # Every check has passed. Now write.
        user.full_name = full_name
        user.email = new_email
        user.username = new_username
        user.phone = new_phone
        user.role = new_role
        user.department = new_specialty
        user.chamber = new_chamber
        user.opd_fee = new_fee
        if is_patient and profile is not None:
            profile.full_name = full_name
            profile.phone = new_phone
            profile.gender = new_gender
            profile.dob = new_dob
            profile.emergency_contact = new_emergency
            profile.address = new_address
            profile.attendant_name = new_att_name
            profile.attendant_relation = new_att_relation
            profile.attendant_phone = new_att_phone





        if _state(user, profile) == before:
            return {
                "success": True,
                "message": f"{full_name} has no changes. Nothing was changed.",
                "user": _row(user, current_user, profile),
            }





        audit_text = f"Account details changed: {user.staff_or_mrn_id}"
        if new_role != old_role:
            audit_text += f" (role {old_role} to {new_role})"
        _audit(db, current_user, audit_text)
        await db.commit()
        await db.refresh(user)
        if profile is not None:
            await db.refresh(profile)





        return {
            "success": True,
            "message": f"{full_name}'s details are saved.",
            "user": _row(user, current_user, profile),
        }





    except HTTPException:
        await db.rollback()
        raise
    except IntegrityError:
        await db.rollback()
        raise HTTPException(
            status_code=409,
            detail="Another change was saved at the same time. Nothing was changed. Please refresh and try again.",
        )
    except Exception:
        await db.rollback()
        logger.exception("Account details change failed")
        raise HTTPException(
            status_code=500,
            detail="The details could not be saved. Nothing was changed. Please try again.",
        )






@router.patch("/{user_id}/temporary-password")
async def set_temporary_password(
    user_id: int,
    body: TemporaryPasswordSet,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(ADMIN_ROLES)),
):
    try:
        user = await db.get(User, user_id)
        if user is None or user.role not in LISTED_ROLES:
            raise HTTPException(
                status_code=404,
                detail="This account was not found. Nothing was changed.",
            )





        password = body.temporary_password or ""
        if len(password) < TEMP_PASSWORD_MIN:
            raise HTTPException(
                status_code=422,
                detail=f"The temporary password must be at least {TEMP_PASSWORD_MIN} characters. Nothing was changed.",
            )
        if len(password.encode("utf-8")) > TEMP_PASSWORD_MAX_BYTES:
            raise HTTPException(
                status_code=422,
                detail="The temporary password is too long. Nothing was changed.",
            )





        # Only the hash is saved. The password cannot be read back, not even by admin.
        user.password_hash = get_password_hash(password)
        user.must_change_password = True
        _audit(db, current_user, f"Temporary password set: {user.staff_or_mrn_id}")
        await db.commit()
        await db.refresh(user)





        profile = await _load_profile(db, user)
        return {
            "success": True,
            "message": f"Temporary password saved for {user.full_name}.",
            "user": _row(user, current_user, profile),
        }





    except HTTPException:
        await db.rollback()
        raise
    except IntegrityError:
        await db.rollback()
        raise HTTPException(
            status_code=409,
            detail="Another change was saved at the same time. Nothing was changed. Please refresh and try again.",
        )
    except Exception:
        await db.rollback()
        logger.exception("Temporary password change failed")
        raise HTTPException(
            status_code=500,
            detail="The temporary password could not be saved. Nothing was changed. Please try again.",
        )