import logging
import re
import secrets
import string
from datetime import date, datetime
from typing import Dict, Any, Optional, List
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func, or_


from app.core.database import get_db
from app.core.security import (
    verify_password,
    get_password_hash,
    create_access_token,
    get_current_user,
    require_roles,
)
from app.core.websocket import ws_manager
from app.models.domain import (
    User,
    PatientProfile,
    OpdQueue,
    InpatientAdmission,
    AuditLog,
    utc_now_naive,
)
from app.schemas.api_schemas import (
    LoginRequest,
    TokenResponse,
    PatientIntakeCreate,
    ProfileUpdateRequest,
    PasswordChangeRequest,
)
from app.utils.helpers import (
    generate_mrn,
    generate_token_number,
    generate_queue_id,
    get_current_time_str,
)


logger = logging.getLogger("nobi_care.auth")
router = APIRouter(prefix="/api/auth", tags=["Authentication & Front-Desk Intake"])


# A token in one of these statuses is finished. Any other status counts as open.
CLOSED_TOKEN_STATUSES = ["COMPLETED", "CANCELLED"]


# Doctor name used when the intake form does not send one (unchanged; cleaned up in the fallback round).
FALLBACK_DOCTOR_NAME = "Dr. Sarah Jenkins"


# Username tries for a new patient: the base name first, then base name + 2, + 3, ... up to this many tries in total.
MAX_USERNAME_TRIES = 50


# New patient temporary password: random letters and digits, generated with the secrets module.
TEMP_PASSWORD_LENGTH = 10
TEMP_PASSWORD_CHARS = string.ascii_letters + string.digits


# Self-service profile and password rules
GENDER_OPTIONS = ("Male", "Female", "Other")
EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
PLACEHOLDER_EMAIL_SUFFIX = "@patient.nobipro.internal"
PASSWORD_MIN_LENGTH = 8
PASSWORD_MAX_BYTES = 72


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def compute_age(dob_value: Optional[str]) -> Optional[int]:
    """Calculate age in whole years from a YYYY-MM-DD string. patients.dob is stored as text."""
    if not dob_value:
        return None
    try:
        dob = datetime.strptime(str(dob_value)[:10], "%Y-%m-%d").date()
    except ValueError:
        return None
    today = date.today()
    return today.year - dob.year - ((today.month, today.day) < (dob.month, dob.day))


def allergies_to_text(allergies: Optional[List[str]]) -> str:
    """patients.allergies is a text column. Store the list as 'A, B' or 'None', matching the seed."""
    cleaned = [a.strip() for a in (allergies or []) if a and a.strip()]
    return ", ".join(cleaned) if cleaned else "None"


def normalise_email(value: Optional[str]) -> Optional[str]:
    """Trim and lowercase an optional email. Empty input becomes None."""
    cleaned = (value or "").strip().lower()
    return cleaned or None


def generate_temporary_password() -> str:
    """Random 10-character password (letters and digits) from the secrets module. Shown once at the desk, stored hashed."""
    return "".join(secrets.choice(TEMP_PASSWORD_CHARS) for _ in range(TEMP_PASSWORD_LENGTH))


async def find_free_username(db: AsyncSession, base_username: str) -> Optional[str]:
    """
    Return the first free username: base, then base2, base3, ... Each try is checked in the database.
    Returns None if all MAX_USERNAME_TRIES are taken.
    """
    for attempt in range(1, MAX_USERNAME_TRIES + 1):
        candidate = base_username if attempt == 1 else f"{base_username}{attempt}"
        result = await db.execute(select(User.id).where(User.username == candidate))
        if result.scalars().first() is None:
            return candidate
    return None


async def find_open_token(db: AsyncSession, mrn: str) -> Optional[OpdQueue]:
    """Return the patient's newest token that is still open (not COMPLETED or CANCELLED)."""
    result = await db.execute(
        select(OpdQueue)
        .where(
            OpdQueue.mrn == mrn,
            ~OpdQueue.status.in_(CLOSED_TOKEN_STATUSES),
        )
        .order_by(OpdQueue.created_at.desc())
    )
    return result.scalars().first()


async def find_active_admission(db: AsyncSession, mrn: str) -> Optional[InpatientAdmission]:
    """Return the patient's current inpatient admission, if they are admitted now."""
    result = await db.execute(
        select(InpatientAdmission).where(
            InpatientAdmission.mrn == mrn,
            InpatientAdmission.is_active.is_(True),
        )
    )
    return result.scalars().first()


async def find_user_by_email(db: AsyncSession, email: str) -> Optional[User]:
    """Return any account (patient or staff) already using this email, compared case-insensitively."""
    result = await db.execute(
        select(User).where(func.lower(User.email) == email.lower())
    )
    return result.scalars().first()


async def find_other_user_by_email(db: AsyncSession, email: str, user_id: int) -> bool:
    """True if a different account already uses this email (case-insensitive)."""
    result = await db.execute(
        select(User.id).where(
            func.lower(User.email) == email.lower(),
            User.id != user_id,
        )
    )
    return result.scalars().first() is not None


async def find_other_username(db: AsyncSession, username: str, user_id: int) -> bool:
    """True if a different account already uses this username."""
    result = await db.execute(
        select(User.id).where(User.username == username, User.id != user_id)
    )
    return result.scalars().first() is not None


async def find_other_patient_by_phone(db: AsyncSession, phone: str, user_id: int) -> bool:
    """True if a different patient already uses this phone number."""
    result = await db.execute(
        select(PatientProfile.mrn).where(
            PatientProfile.phone == phone,
            PatientProfile.user_id != user_id,
        )
    )
    return result.scalars().first() is not None


async def doctor_has_open_token(db: AsyncSession, doctor_name: str) -> bool:
    """True if any open OPD token is assigned to this doctor name."""
    result = await db.execute(
        select(OpdQueue.id).where(
            OpdQueue.doctor_name == doctor_name,
            ~OpdQueue.status.in_(CLOSED_TOKEN_STATUSES),
        )
    )
    return result.scalars().first() is not None


async def doctor_has_admitted_patient(db: AsyncSession, doctor_name: str) -> bool:
    """True if an admitted patient (active admission) is under this doctor name."""
    result = await db.execute(
        select(InpatientAdmission.id).where(
            func.lower(InpatientAdmission.attending_physician) == doctor_name.strip().lower(),
            InpatientAdmission.is_active.is_(True),
        )
    )
    return result.scalars().first() is not None


async def find_active_doctor(db: AsyncSession, doctor_name: str) -> Optional[User]:
    """Return the active doctor with this full name (case-insensitive). The doctor's OPD fee is read from here."""
    result = await db.execute(
        select(User).where(
            User.role == "doctor",
            User.is_active.is_(True),
            func.lower(User.full_name) == doctor_name.strip().lower(),
        )
    )
    return result.scalars().first()


async def build_me_payload(db: AsyncSession, user: User) -> Dict[str, Any]:
    """The session details for one user, in camelCase. Used by /me and by the profile save response."""
    mrn_val: Optional[str] = None
    age_val: Optional[int] = None
    gender_val: Optional[str] = None
    blood_val: Optional[str] = None
    allergies_val: Optional[Any] = None
    dob_val: Optional[str] = None
    address_val: Optional[str] = None
    emergency_val: Optional[str] = None
    attendant_name_val: Optional[str] = None
    attendant_relation_val: Optional[str] = None
    attendant_phone_val: Optional[str] = None

    if user.role == "patient":
        pat_res = await db.execute(select(PatientProfile).where(PatientProfile.user_id == user.id))
        patient_profile = pat_res.scalars().first()
        if patient_profile:
            mrn_val = patient_profile.mrn
            age_val = compute_age(patient_profile.dob)
            gender_val = patient_profile.gender
            blood_val = patient_profile.blood_group
            allergies_val = patient_profile.allergies
            dob_val = patient_profile.dob
            address_val = patient_profile.address
            emergency_val = patient_profile.emergency_contact
            attendant_name_val = patient_profile.attendant_name
            attendant_relation_val = patient_profile.attendant_relation
            attendant_phone_val = patient_profile.attendant_phone

    staff_or_mrn = user.staff_or_mrn_id or mrn_val or f"ID-{user.id}"

    return {
        "id": user.id,
        "username": user.username,
        "fullName": user.full_name,
        "email": user.email,
        "role": user.role,
        "staffId": user.staff_or_mrn_id,
        "staffOrMrnId": staff_or_mrn,
        "department": user.department,
        "chamber": user.chamber,
        "phone": user.phone,
        "mrn": mrn_val,
        "age": age_val,
        "gender": gender_val,
        "bloodGroup": blood_val,
        "allergies": allergies_val,
        "dob": dob_val,
        "address": address_val,
        "emergencyContact": emergency_val,
        "attendantName": attendant_name_val,
        "attendantRelation": attendant_relation_val,
        "attendantPhone": attendant_phone_val,
    }


@router.post("/login", response_model=TokenResponse)
async def login(
    credentials: LoginRequest,
    db: AsyncSession = Depends(get_db),
):
    """
    Unified Authentication endpoint for all RBAC personas:
    Patients, Doctors, Receptionists, Admins, and Super Admins.
    Supports login via Username, Email, Staff ID, or Patient MRN.
    """
    raw_ident = (
        getattr(credentials, "identifier", None)
        or getattr(credentials, "username", None)
        or ""
    )
    clean_identifier = str(raw_ident).strip()

    if not clean_identifier:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Username or identifier is required.",
        )

    # Match against username, email, staff_or_mrn_id, or patient MRN
    stmt = (
        select(User)
        .outerjoin(PatientProfile, User.id == PatientProfile.user_id)
        .where(
            or_(
                func.lower(User.username) == clean_identifier.lower(),
                func.lower(User.email) == clean_identifier.lower(),
                func.upper(User.staff_or_mrn_id) == clean_identifier.upper(),
                func.upper(PatientProfile.mrn) == clean_identifier.upper(),
            )
        )
    )
    result = await db.execute(stmt)
    user = result.scalars().first()

    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid credentials. Please verify your identifier and password.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # Robust password verification with case-forgiving fallback for patients
    is_valid = verify_password(credentials.password, user.password_hash)
    if not is_valid and user.role == "patient":
        is_valid = (
            verify_password(credentials.password.lower(), user.password_hash)
            or verify_password(credentials.password.capitalize(), user.password_hash)
        )

    if not is_valid:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid credentials. Please verify your identifier and password.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Your account has been deactivated. Please contact administration.",
        )

    # Fetch associated Patient Profile if role is patient
    mrn_val: Optional[str] = None
    age_val: Optional[int] = None
    gender_val: Optional[str] = None
    blood_val: Optional[str] = None

    if user.role == "patient":
        pat_res = await db.execute(select(PatientProfile).where(PatientProfile.user_id == user.id))
        patient_profile = pat_res.scalars().first()
        if patient_profile:
            mrn_val = patient_profile.mrn
            age_val = compute_age(patient_profile.dob)
            gender_val = patient_profile.gender
            blood_val = patient_profile.blood_group

    token_data = {
        "sub": str(user.id),
        "username": user.username,
        "role": user.role,
        "fullName": user.full_name,
        "mrn": mrn_val or user.staff_or_mrn_id,
    }
    access_token = create_access_token(token_data)

    staff_or_mrn = user.staff_or_mrn_id or mrn_val or f"ID-{user.id}"

    return {
        "accessToken": access_token,
        "tokenType": "bearer",
        "role": user.role,
        "user": {
            "id": user.id,
            "username": user.username,
            "fullName": user.full_name,
            "email": user.email,
            "role": user.role,
            "staffId": user.staff_or_mrn_id,
            "staffOrMrnId": staff_or_mrn,
            "department": user.department,
            "phone": user.phone,
            "mrn": mrn_val,
            "age": age_val,
            "gender": gender_val,
            "bloodGroup": blood_val,
        },
    }


@router.get("/me")
async def get_current_user_profile(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Returns the currently authenticated user session details with camelCase keys.
    """
    return await build_me_payload(db, current_user)


@router.patch("/me/profile")
async def update_my_profile(
    body: ProfileUpdateRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Save your own profile. Any logged-in role, own account only.
    - A field that is not sent keeps its current value.
    - A required field sent blank is refused (422) and nothing is saved.
    - Patients: a blank date of birth, gender, address or attendant field saves as blank.
    - Fields your role cannot edit are ignored.
    - Staff: email is required. Changing it also changes the login email,
      and the username too when the username was the old email.
    - Patients: email is optional (blank uses the internal placeholder). Phone must stay unique across patients.
    - Doctors: specialty is required. Name cannot change while the doctor has an open token or an admitted patient.
    - A save that changes something writes one audit row in the same transaction.
    """
    sent = body.model_fields_set
    is_patient = current_user.role == "patient"
    is_doctor = current_user.role == "doctor"
    is_staff = not is_patient
    user_id = current_user.id

    patient_profile: Optional[PatientProfile] = None
    if is_patient:
        pat_res = await db.execute(select(PatientProfile).where(PatientProfile.user_id == user_id))
        patient_profile = pat_res.scalars().first()
        if patient_profile is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Patient record not found. Nothing was changed.",
            )

    # Full name (everyone)
    old_name = current_user.full_name or ""
    new_name = old_name
    if "full_name" in sent:
        if not body.full_name:
            raise HTTPException(status_code=422, detail="Enter the full name. Nothing was changed.")
        new_name = body.full_name

    # Email
    old_email = current_user.email or ""
    new_email = old_email
    if "email" in sent:
        if body.email:
            if not EMAIL_PATTERN.match(body.email):
                raise HTTPException(status_code=422, detail="Enter a valid email address. Nothing was changed.")
            new_email = body.email.lower()
        elif is_staff:
            raise HTTPException(status_code=422, detail="Enter the email. Nothing was changed.")
        else:
            new_email = f"{current_user.username}{PLACEHOLDER_EMAIL_SUFFIX}"

    if new_email.lower() != old_email.lower():
        if await find_other_user_by_email(db, new_email, user_id):
            raise HTTPException(status_code=409, detail="This email is already in use. Nothing was changed.")

    # Staff username follows the email only when it was the old email
    old_username = current_user.username or ""
    new_username = old_username
    if (
        is_staff
        and old_email
        and new_email.lower() != old_email.lower()
        and old_username.lower() == old_email.lower()
    ):
        new_username = new_email
        if await find_other_username(db, new_username, user_id):
            raise HTTPException(status_code=409, detail="This username is already in use. Nothing was changed.")

    # Phone
    old_phone = current_user.phone
    new_phone = old_phone
    if "phone" in sent:
        if is_patient and not body.phone:
            raise HTTPException(status_code=422, detail="Enter the phone number. Nothing was changed.")
        new_phone = body.phone
    if is_patient and new_phone and new_phone != old_phone:
        if await find_other_patient_by_phone(db, new_phone, user_id):
            raise HTTPException(
                status_code=409,
                detail="Another patient already uses this phone number. Nothing was changed.",
            )

    # Specialty for doctors, department for admins (stored in users.department)
    old_department = current_user.department
    new_department = old_department
    if current_user.role in ("admin", "doctor") and "department" in sent:
        if is_doctor and not body.department:
            raise HTTPException(status_code=422, detail="Enter the specialty for a doctor. Nothing was changed.")
        new_department = body.department

    # A doctor cannot be renamed while open tokens or admitted patients still carry the old name
    if is_doctor and new_name != old_name:
        if await doctor_has_open_token(db, old_name):
            raise HTTPException(
                status_code=409,
                detail="You have an open token. Finish it before changing your name. Nothing was changed.",
            )
        if await doctor_has_admitted_patient(db, old_name):
            raise HTTPException(
                status_code=409,
                detail="You have an admitted patient. Finish that before changing your name. Nothing was changed.",
            )

    # Patient-only fields
    # Blank date of birth and gender are saved as an empty string (cleared), not skipped.
    patient_updates: Dict[str, Any] = {}
    if is_patient:
        if "dob" in sent:
            patient_updates["dob"] = body.dob or ""
        if "gender" in sent:
            if body.gender and body.gender not in GENDER_OPTIONS:
                raise HTTPException(status_code=422, detail="Choose Male, Female or Other. Nothing was changed.")
            patient_updates["gender"] = body.gender or ""
        if "address" in sent:
            patient_updates["address"] = body.address
        if "attendant_name" in sent:
            patient_updates["attendant_name"] = body.attendant_name
        if "attendant_relation" in sent:
            patient_updates["attendant_relation"] = body.attendant_relation
        if "attendant_phone" in sent:
            if body.attendant_phone:
                digits = "".join(ch for ch in body.attendant_phone if ch.isdigit())
                if len(digits) < 7:
                    raise HTTPException(
                        status_code=422,
                        detail="Attendant phone must have at least 7 digits. Nothing was changed.",
                    )
            patient_updates["attendant_phone"] = body.attendant_phone

    # Did anything actually change? (Checked before anything is written.)
    profile_changed = (
        new_name != old_name
        or new_email != old_email
        or new_username != old_username
        or new_phone != old_phone
        or new_department != old_department
    )
    if patient_profile is not None:
        for field_name, value in patient_updates.items():
            if getattr(patient_profile, field_name) != value:
                profile_changed = True
                break

    # Apply (all checks have passed)
    current_user.full_name = new_name
    current_user.email = new_email
    current_user.username = new_username
    current_user.phone = new_phone
    current_user.department = new_department

    if patient_profile is not None:
        patient_profile.full_name = new_name
        patient_profile.phone = new_phone
        for field_name, value in patient_updates.items():
            setattr(patient_profile, field_name, value)

    # Audit row, written in the same transaction as the profile save
    if profile_changed:
        db.add(AuditLog(
            actor_id=current_user.staff_or_mrn_id or current_user.username,
            role=current_user.role,
            action=f"Own profile saved: user id {user_id}"[:255],
            timestamp=utc_now_naive(),
        ))

    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(
            status_code=409,
            detail="Another change was saved at the same time. Nothing was changed. Please refresh and try again.",
        )
    except Exception:
        await db.rollback()
        logger.exception("Self profile save failed for user id %s", user_id)
        raise HTTPException(
            status_code=500,
            detail="Your profile could not be saved. Nothing was changed. Please try again.",
        )

    await db.refresh(current_user)
    payload = await build_me_payload(db, current_user)
    return {
        "status": "success",
        "message": "Your profile is saved.",
        "user": payload,
    }


@router.patch("/me/password")
async def change_my_password(
    body: PasswordChangeRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Change your own password. Needs the current password.
    Saves only the new hash and clears must_change_password.
    """
    if not body.current_password:
        raise HTTPException(status_code=422, detail="Enter your current password. Nothing was changed.")

    if not verify_password(body.current_password, current_user.password_hash):
        raise HTTPException(status_code=400, detail="Current password is not correct. Nothing was changed.")

    new_password = body.new_password
    if len(new_password) < PASSWORD_MIN_LENGTH:
        raise HTTPException(
            status_code=422,
            detail="The new password must be at least 8 characters. Nothing was changed.",
        )
    if new_password != new_password.strip():
        raise HTTPException(
            status_code=422,
            detail="The new password cannot start or end with a space. Nothing was changed.",
        )
    if len(new_password.encode("utf-8")) > PASSWORD_MAX_BYTES:
        raise HTTPException(status_code=422, detail="The new password is too long. Nothing was changed.")
    if new_password == body.current_password:
        raise HTTPException(
            status_code=422,
            detail="The new password must be different from the current password. Nothing was changed.",
        )

    user_id = current_user.id
    current_user.password_hash = get_password_hash(new_password)
    current_user.must_change_password = False

    try:
        await db.commit()
    except Exception:
        await db.rollback()
        logger.exception("Self password change failed for user id %s", user_id)
        raise HTTPException(
            status_code=500,
            detail="Your password could not be changed. Nothing was changed. Please try again.",
        )

    return {
        "status": "success",
        "message": "Your password is changed. Use the new password at next login.",
    }


@router.post("/intake", status_code=status.HTTP_201_CREATED)
async def register_patient_intake(
    intake_data: PatientIntakeCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(["receptionist"])),
):
    """
    Institutional Walk-in Intake (receptionist only):
    1. Creates User account for a NEW patient:
       username = {first_name}{phone_last4}. If taken, {first_name}{phone_last4}2, 3, ... up to 50 tries.
       If no free username is found, the intake is refused (409) and nothing is saved.
       password = random 10 characters (letters and digits). Saved hashed only, returned once as
       temporaryPassword for the desk, and the account is marked must_change_password.
       An optional email must be unique across all accounts (409 if already used).
       A returning patient keeps their existing username, password and email.
    2. Provisions unique MRN & PatientProfile (new patients only).
       Attendant name, relation and phone are saved for new patients.
       For returning patients, an attendant field is updated only when it is filled in.
    3. Issues live OPD Queue token (new patients and returning patients)
       - Returning patients who are currently admitted are blocked (409). They get a new token after discharge.
       - Returning patients with an open token are blocked (409) until that token is completed or cancelled.
    4. Sets the consultation fee on the new token from the chosen doctor's OPD fee on the master.
       The fee is owed after the consultation and is collected at billing, not at the counter.
       The chosen doctor must be an active doctor with a fee (422 if not). Nothing is saved on 422.
    5. Broadcasts real-time WebSocket event
    """
    full_name = intake_data.full_name.strip()
    phone = intake_data.phone.strip()

    # 1. Compute the base username from the name and phone (all lowercase for consistent login)
    name_parts = full_name.split()
    first_name = name_parts[0].lower() if name_parts else "patient"
    clean_phone = "".join(ch for ch in phone if ch.isdigit())
    phone_last4 = clean_phone[-4:] if len(clean_phone) >= 4 else "0000"

    base_username = f"{first_name}{phone_last4}"

    # 2. Find the chosen doctor and read their OPD fee from the master.
    # Checked before any write, so a 422 saves nothing.
    doctor_name = (intake_data.assigned_doctor or "").strip() or FALLBACK_DOCTOR_NAME
    doctor = await find_active_doctor(db, doctor_name)
    if doctor is None or doctor.opd_fee is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=(
                "Choose an active doctor with an OPD fee set in System Masters. "
                "Nothing was saved."
            ),
        )
    fee_amount = float(doctor.opd_fee)

    # 3. Check if a patient with this phone already has an MRN
    profile_check = await db.execute(
        select(PatientProfile).where(PatientProfile.phone == phone)
    )
    existing_profile = profile_check.scalars().first()

    is_new_patient = existing_profile is None

    if existing_profile:
        # Block a patient who is currently admitted. A new token is issued only after discharge.
        # Nothing has been written yet, so nothing is saved on 409.
        active_admission = await find_active_admission(db, existing_profile.mrn)
        if active_admission:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    f"{existing_profile.full_name} is currently admitted as an inpatient. "
                    "A new token can be issued after discharge. Nothing was saved."
                ),
            )

        # Block a second open token. Nothing has been written yet, so nothing is saved on 409.
        open_token = await find_open_token(db, existing_profile.mrn)
        if open_token:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    f"{existing_profile.full_name} already has an active token "
                    f"({open_token.token_number}). Complete that visit before issuing a new token."
                ),
            )

        # Returning patient: reuse MRN and account, keep the existing password, do not change the email
        mrn = existing_profile.mrn
        user_id = existing_profile.user_id
        existing_user = await db.get(User, user_id)
        username = existing_user.username if existing_user else None
        temporary_password = None
        clean_email = None

        # Attendant details: update only the fields the receptionist filled in.
        # Blank fields keep the existing values. Saved with the commit below.
        if intake_data.attendant_name:
            existing_profile.attendant_name = intake_data.attendant_name
        if intake_data.attendant_relation:
            existing_profile.attendant_relation = intake_data.attendant_relation
        if intake_data.attendant_phone:
            existing_profile.attendant_phone = intake_data.attendant_phone
    else:
        # New patient: an email, if given, must not belong to any other account.
        # Checked before any write, so a 409 saves nothing.
        clean_email = normalise_email(intake_data.email)
        if clean_email:
            email_owner = await find_user_by_email(db, clean_email)
            if email_owner:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="This email is already registered to another account. Nothing was saved.",
                )

        # New patient: the username is the base name if free, otherwise base2, base3, ...
        # Checked in the database before any write, so a 409 saves nothing.
        username = await find_free_username(db, base_username)
        if username is None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    f"No free username could be made from '{base_username}' after "
                    f"{MAX_USERNAME_TRIES} tries. Nothing was saved."
                ),
            )

        # New patient: random temporary password. Only the hash is saved; the plain text is returned once.
        raw_password = generate_temporary_password()

        mrn = generate_mrn()
        new_user = User(
            staff_or_mrn_id=mrn,
            username=username,
            password_hash=get_password_hash(raw_password),
            full_name=full_name,
            email=clean_email or f"{username}@patient.nobipro.internal",
            role="patient",
            phone=phone,
            is_active=True,
            must_change_password=True,
        )
        db.add(new_user)
        await db.flush()  # Populates new_user.id
        user_id = new_user.id

        patient_profile = PatientProfile(
            mrn=mrn,
            user_id=user_id,
            full_name=full_name,
            phone=phone,
            dob=intake_data.dob,
            gender=intake_data.gender,
            blood_group=intake_data.blood_group,
            allergies=allergies_to_text(intake_data.allergies),
            emergency_contact=intake_data.emergency_contact,
            attendant_name=intake_data.attendant_name,
            attendant_relation=intake_data.attendant_relation,
            attendant_phone=intake_data.attendant_phone,
        )
        db.add(patient_profile)
        temporary_password = raw_password

    # 4. Determine OPD token number sequence
    today_tokens_count = await db.execute(select(func.count(OpdQueue.id)))
    seq = (today_tokens_count.scalar() or 0) + 1
    token_str = generate_token_number(seq)
    queue_id = generate_queue_id()

    # Determine status based on emergency flag
    initial_status = "DISPATCHED TO ER" if intake_data.is_emergency else "WAITING"
    priority = "CRITICAL / EMERGENCY" if intake_data.is_emergency else intake_data.priority

    # 5. Insert into OpdQueue. The fee is the chosen doctor's master fee, billed after the consultation.
    queue_entry = OpdQueue(
        id=queue_id,
        token_number=token_str,
        patient_name=full_name,
        mrn=mrn,
        doctor_name=doctor.full_name,
        department=intake_data.department or "General Medicine",
        chamber=intake_data.room or "Room 302",
        fee=fee_amount,
        status=initial_status,
        priority=priority,
        token_issued_at=get_current_time_str(),
        estimated_time="10-15 mins" if not intake_data.is_emergency else "IMMEDIATE ATTENTION",
    )
    db.add(queue_entry)

    await db.commit()
    await db.refresh(queue_entry)

    # 6. Broadcast Real-time WebSocket Event
    try:
        await ws_manager.broadcast(
            "queue",
            "TOKEN_ISSUED",
            {
                "id": queue_entry.id,
                "tokenNumber": queue_entry.token_number,
                "patientName": queue_entry.patient_name,
                "mrn": queue_entry.mrn,
                "doctorName": queue_entry.doctor_name,
                "chamber": queue_entry.chamber,
                "status": queue_entry.status,
                "fee": queue_entry.fee,
            },
        )
    except Exception as ws_err:
        logger.warning(f"WebSocket broadcast skipped: {ws_err}")

    return {
        "status": "success",
        "message": (
            "Patient registered and OPD Token issued."
            if is_new_patient
            else "Existing patient recognised. OPD Token issued."
        ),
        "isNewPatient": is_new_patient,
        "mrn": mrn,
        "fullName": full_name,
        "token": token_str,
        "tokenNumber": token_str,
        "username": username,
        "temporaryPassword": temporary_password,
        "queueId": queue_entry.id,
        "doctorName": queue_entry.doctor_name,
        "chamber": queue_entry.chamber,
        "queueStatus": queue_entry.status,
        "fee": fee_amount,
    }