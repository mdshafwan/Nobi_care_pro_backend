import logging
from datetime import date, datetime
from typing import Dict, Any, Optional, List
from fastapi import APIRouter, Depends, HTTPException, status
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
from app.models.domain import User, PatientProfile, OpdQueue, InpatientAdmission
from app.schemas.api_schemas import (
    LoginRequest,
    TokenResponse,
    PatientIntakeCreate,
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



# Default consultation fee when the intake form does not send one.
# The fee is owed after the consultation and collected at billing.
DEFAULT_CONSULTATION_FEE = 500.0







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
    mrn_val: Optional[str] = None
    age_val: Optional[int] = None
    gender_val: Optional[str] = None
    blood_val: Optional[str] = None
    allergies_val: Optional[Any] = None








    if current_user.role == "patient":
        pat_res = await db.execute(select(PatientProfile).where(PatientProfile.user_id == current_user.id))
        patient_profile = pat_res.scalars().first()
        if patient_profile:
            mrn_val = patient_profile.mrn
            age_val = compute_age(patient_profile.dob)
            gender_val = patient_profile.gender
            blood_val = patient_profile.blood_group
            allergies_val = patient_profile.allergies








    staff_or_mrn = current_user.staff_or_mrn_id or mrn_val or f"ID-{current_user.id}"








    return {
        "id": current_user.id,
        "username": current_user.username,
        "fullName": current_user.full_name,
        "email": current_user.email,
        "role": current_user.role,
        "staffId": current_user.staff_or_mrn_id,
        "staffOrMrnId": staff_or_mrn,
        "department": current_user.department,
        "phone": current_user.phone,
        "mrn": mrn_val,
        "age": age_val,
        "gender": gender_val,
        "bloodGroup": blood_val,
        "allergies": allergies_val,
    }









@router.post("/intake", status_code=status.HTTP_201_CREATED)
async def register_patient_intake(
    intake_data: PatientIntakeCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(["receptionist", "admin", "super_admin"])),
):
    """
    Institutional Walk-in Intake:
    1. Creates User account for a NEW patient with deterministic credentials:
       username = {first_name}{phone_last4}
       password = {first_name}@123 (lowercase)
       An optional email must be unique across all accounts (409 if already used).
       A returning patient's email is ignored; their existing account is not changed.
    2. Provisions unique MRN & PatientProfile (new patients only).
       Attendant name, relation and phone are saved for new patients.
       For returning patients, an attendant field is updated only when it is filled in.
    3. Issues live OPD Queue token (new patients and returning patients)
       - Returning patients who are currently admitted are blocked (409). They get a new token after discharge.
       - Returning patients with an open token are blocked (409) until that token is completed or cancelled.
    4. Sets the consultation fee on the new token. The fee is owed after the consultation
       and is collected at billing, not at the counter.
    5. Broadcasts real-time WebSocket event
    """
    full_name = intake_data.full_name.strip()
    phone = intake_data.phone.strip()







    # 1. Compute deterministic credentials (all lowercase for consistent login)
    name_parts = full_name.split()
    first_name = name_parts[0].lower() if name_parts else "patient"
    clean_phone = "".join(ch for ch in phone if ch.isdigit())
    phone_last4 = clean_phone[-4:] if len(clean_phone) >= 4 else "0000"







    base_username = f"{first_name}{phone_last4}"
    raw_password = f"{first_name}@123"








    # 2. Check if a patient with this phone already has an MRN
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






        # Returning patient: reuse MRN and account, do not create new credentials or change the email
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






        # New patient: generate a unique username if the base one is taken
        username = base_username
        user_check = await db.execute(select(User).where(User.username == base_username))
        if user_check.scalars().first():
            suffix_count = await db.execute(
                select(func.count(User.id)).where(User.username.like(f"{base_username}%"))
            )
            username = f"{base_username}{(suffix_count.scalar() or 0) + 1}"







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








    # 3. Determine OPD token number sequence
    today_tokens_count = await db.execute(select(func.count(OpdQueue.id)))
    seq = (today_tokens_count.scalar() or 0) + 1
    token_str = generate_token_number(seq)
    queue_id = generate_queue_id()








    # Determine status based on emergency flag
    initial_status = "DISPATCHED TO ER" if intake_data.is_emergency else "WAITING"
    priority = "CRITICAL / EMERGENCY" if intake_data.is_emergency else intake_data.priority
    fee_amount = (
        intake_data.consultation_fee
        if intake_data.consultation_fee is not None
        else DEFAULT_CONSULTATION_FEE
    )








    # 4. Insert into OpdQueue. The fee is stored on the token and billed after the consultation.
    queue_entry = OpdQueue(
        id=queue_id,
        token_number=token_str,
        patient_name=full_name,
        mrn=mrn,
        doctor_name=intake_data.assigned_doctor or "Dr. Sarah Jenkins",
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








    # 5. Broadcast Real-time WebSocket Event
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