"""
Clinical routes: consultations (encounters), vitals and prescriptions.


Behaviour:
- Only doctors write consultations, vitals and prescriptions.
- Doctors can read any patient's records. A patient can read, and mark taken,
  only their own records. Admin, super admin and receptionist get no clinical records.
- Diagnoses are pick-only. The primary diagnosis is required and must match an active
  disease in the disease master that has a verified ICD-10 code. The secondary diagnosis
  is optional and follows the same rule. Diseases without a code cannot be picked.
  Saved as "Display name (CODE)".
- Symptoms are optional and pick-only. Each must match an active symptom master
  entry by original name. Saved as a list of original names.
- HOSPITAL visits need an exact token match (token number first). The token must be
  WAITING, IN_CONSULTATION or DISPATCHED TO ER (emergency), and it can have only one
  consultation. The token row is locked for the save. If no token matches, nothing is saved.
- HOSPITAL visits: every medicine and injection must be an active price list row of the
  same type. Unknown or inactive names are refused, so every saved item can be billed.
- EXTERNAL visits (another hospital) save the encounter only. Their medicines stay in
  the encounter record and never enter the active Prescription list. No token is touched,
  and no lab orders are created, so recommended tests are rejected.
- Recommended tests must be active TEST rows in the price list. They are saved as
  LabReport rows with status ORDERED and no file.
- Medicines and injections are saved as Prescription rows with item_type and route.
- IV fluids are ordered on admission only. They are refused at consultation.
- All validation runs before any write. Unknown diagnoses, symptoms, tests or items return 422
  and nothing is saved.
- The token closes only after the whole save commits. Any failure rolls back and
  returns a 500 that the frontend shows on the form.
- Vitals: doctor only. The recording doctor is taken from the login, never from the request.
  Systolic and diastolic are required. Other readings are optional and stay empty when not measured.
  Blood sugar must be marked FASTING or RANDOM. Temperature is in Fahrenheit (86 to 113).
  A note of up to 255 characters can be added to a reading.
  An admission id must belong to the same patient and be active.
"""



import logging
import re
import uuid
from datetime import date
from typing import Any, Dict, List, Optional, Tuple, Union



from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession



from app.core.database import get_db
from app.core.security import get_current_user
from app.core.websocket import ws_manager
from app.models.domain import (
    ClinicalEncounter,
    DiseaseMaster,
    InpatientAdmission,
    LabReport,
    OpdQueue,
    PatientProfile,
    PatientVital,
    PriceItem,
    Prescription,
    SymptomMaster,
    User,
    utc_now_naive,
)



logger = logging.getLogger(__name__)



router = APIRouter(prefix="/api/clinical", tags=["Clinical"])



VALID_VISIT_SOURCES = {"HOSPITAL", "EXTERNAL"}
VALID_ITEM_TYPES = {"MEDICINE", "INJECTION"}
VALID_ROUTES = {"IV", "IM", "SC"}
# Emergency tokens (DISPATCHED TO ER) can receive a consultation directly.
OPEN_TOKEN_STATUSES = {"WAITING", "IN_CONSULTATION", "DISPATCHED TO ER"}
STAFF_ROLES = {"doctor", "admin", "super_admin", "receptionist"}
DEFAULT_FACILITY = "Nobi Care Pro Main Campus"
DEFAULT_SPECIALTY = "Internal Medicine & Cardiology"
BLOOD_SUGAR_TYPES = {"FASTING", "RANDOM"}



# Accepts "Name (CODE)" and "Name (ICD-10 CODE)". The name part may contain brackets.
DIAGNOSIS_PATTERN = re.compile(
    r"^(?P<name>.+?)\s*\(\s*(?:ICD-10\s+)?(?P<code>[A-Za-z][0-9][0-9A-Za-z]*(?:\.[0-9A-Za-z]+)?)\s*\)\s*$",
    re.IGNORECASE,
)



# ---------------------------------------------------------------------------
# Request models
# ---------------------------------------------------------------------------



class PrescriptionItemInput(BaseModel):
    model_config = ConfigDict(populate_by_name=True)


    name: Optional[str] = Field(
        default="",
        validation_alias=AliasChoices("name", "medication_name", "medicationName"),
    )
    dosage: Optional[Union[str, int, float]] = "1 Tablet"
    frequency: Optional[str] = "Daily"
    meal: Optional[str] = "After Food"
    instructions: Optional[str] = "As prescribed"
    duration_days: Optional[int] = Field(
        default=7,
        validation_alias=AliasChoices("duration_days", "durationDays"),
    )
    item_type: Optional[str] = Field(
        default="MEDICINE",
        validation_alias=AliasChoices("item_type", "itemType"),
    )
    route: Optional[str] = None



class PrescriptionAdd(PrescriptionItemInput):
    model_config = ConfigDict(populate_by_name=True)


    encounter_id: int = Field(validation_alias=AliasChoices("encounter_id", "encounterId"))



class EncounterCreate(BaseModel):
    model_config = ConfigDict(populate_by_name=True)


    patient_mrn: str = Field(
        validation_alias=AliasChoices("patient_mrn", "patientMrn", "mrn"),
    )
    # Accepted for compatibility. For doctors, the saved name is always the logged-in doctor.
    doctor_name: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("doctor_name", "doctorName"),
    )
    specialty: Optional[str] = DEFAULT_SPECIALTY
    token_id: Optional[str] = Field(default=None, validation_alias=AliasChoices("token_id", "tokenId"))
    token_number: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("token_number", "tokenNumber"),
    )
    visit_source: Optional[str] = Field(
        default="HOSPITAL",
        validation_alias=AliasChoices("visit_source", "visitSource"),
    )
    facility: Optional[str] = None
    visit_date: Optional[str] = Field(default=None, validation_alias=AliasChoices("visit_date", "visitDate"))
    first_visit: bool = Field(default=False, validation_alias=AliasChoices("first_visit", "firstVisit"))
    vitals: Optional[Dict[str, Any]] = None
    subjective: Optional[str] = ""
    objective: Optional[str] = ""
    assessment: Optional[str] = ""
    plan: Optional[str] = ""
    # Required. Must be picked from the disease master (checked on the server).
    primary_diagnosis: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("primary_diagnosis", "primaryDiagnosis"),
    )
    # Optional. If given, must be picked from the disease master.
    secondary_diagnosis: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("secondary_diagnosis", "secondaryDiagnosis"),
    )
    # Optional. Each must be an active symptom master original name.
    symptoms: List[str] = Field(default_factory=list)
    clinical_remarks: Optional[str] = Field(
        default="",
        validation_alias=AliasChoices("clinical_remarks", "clinicalRemarks"),
    )
    prescriptions: List[PrescriptionItemInput] = Field(default_factory=list)
    recommended_tests: List[str] = Field(
        default_factory=list,
        validation_alias=AliasChoices("recommended_tests", "recommendedTests"),
    )



class VitalsCreate(BaseModel):
    # extra="forbid": an unknown field returns 422 with its name, never silently dropped.
    # recorded_by is not accepted here. It always comes from the logged-in doctor.
    model_config = ConfigDict(populate_by_name=True, extra="forbid")


    patient_mrn: str = Field(
        validation_alias=AliasChoices("patient_mrn", "patientMrn", "mrn"),
    )
    admission_id: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("admission_id", "admissionId"),
    )
    # Blood pressure is required. Units: mmHg.
    systolic: int = Field(ge=50, le=300)
    diastolic: int = Field(ge=30, le=200)
    # Pulse, in beats per minute. Optional.
    heart_rate: Optional[int] = Field(
        default=None,
        ge=20,
        le=250,
        validation_alias=AliasChoices("heart_rate", "heartRate", "pulse"),
    )
    # Oxygen saturation, in percent. Optional.
    spo2: Optional[int] = Field(
        default=None,
        ge=50,
        le=100,
        validation_alias=AliasChoices("spo2", "SpO2"),
    )
    # Blood sugar, in mg/dL. Optional. Needs blood_sugar_type when given.
    blood_sugar: Optional[float] = Field(
        default=None,
        ge=20,
        le=600,
        validation_alias=AliasChoices("blood_sugar", "bloodSugar"),
    )
    blood_sugar_type: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("blood_sugar_type", "bloodSugarType"),
    )
    # Temperature, in degrees Fahrenheit (86 to 113). Optional. Stored as entered, never converted.
    temperature: Optional[float] = Field(default=None, ge=86, le=113)
    # Optional note about this reading. Up to 255 characters. Blank is saved as empty.
    notes: Optional[str] = Field(default=None, max_length=255)


    @model_validator(mode="after")
    def check_blood_sugar_type(self) -> "VitalsCreate":
        kind = _text(self.blood_sugar_type).upper()
        if self.blood_sugar is None:
            if kind:
                raise ValueError("Blood sugar type needs a blood sugar value.")
            self.blood_sugar_type = None
            return self
        if kind not in BLOOD_SUGAR_TYPES:
            raise ValueError("Blood sugar must be marked FASTING or RANDOM.")
        self.blood_sugar_type = kind
        return self



# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------



def _text(value: Any, default: str = "") -> str:
    if value is None:
        return default
    text = str(value).strip()
    return text or default



def _role(user: User) -> str:
    return _text(user.role).lower()



def _require_doctor(user: User) -> None:
    if _role(user) != "doctor":
        raise HTTPException(status_code=403, detail="Only doctors can do this.")



def _is_own_record(user: User, mrn: str) -> bool:
    own_mrn = _text(user.staff_or_mrn_id)
    return bool(own_mrn) and own_mrn == mrn and _role(user) not in STAFF_ROLES



def _require_doctor_or_own(user: User, mrn: str) -> None:
    if _role(user) == "doctor" or _is_own_record(user, mrn):
        return
    raise HTTPException(status_code=403, detail="You can only view your own records.")



def _today() -> str:
    return date.today().isoformat()



def _unique_tests(tests: List[str]) -> List[str]:
    seen: set = set()
    result: List[str] = []
    for test in tests:
        name = _text(test)
        if name and name.lower() not in seen:
            seen.add(name.lower())
            result.append(name)
    return result



def _validate_items(items: List[PrescriptionItemInput]) -> None:
    for item in items:
        name = _text(item.name)
        if not name:
            raise HTTPException(status_code=422, detail="Every medicine or injection row needs a name.")
        item_type = _text(item.item_type, "MEDICINE").upper()
        if item_type == "IV_FLUID":
            raise HTTPException(
                status_code=422,
                detail=f"'{name}' is an IV fluid. IV fluids are ordered on admission only. Remove it and try again. Nothing was saved.",
            )
        if item_type not in VALID_ITEM_TYPES:
            raise HTTPException(status_code=422, detail=f"Unknown item type for '{name}'.")
        if item_type == "INJECTION" and _text(item.route).upper() not in VALID_ROUTES:
            raise HTTPException(
                status_code=422,
                detail=f"Injection '{name}' needs a route: IV, IM or SC.",
            )



def _item_type(item: PrescriptionItemInput) -> str:
    return _text(item.item_type, "MEDICINE").upper()



def _route_for(item: PrescriptionItemInput) -> Optional[str]:
    if _item_type(item) != "INJECTION":
        return None
    return _text(item.route).upper() or None



def _encounter_json(item: PrescriptionItemInput, doctor_name: str) -> Dict[str, Any]:
    """One row of ClinicalEncounter.prescriptions (kept as the visit record)."""
    return {
        "name": _text(item.name),
        "medication_name": _text(item.name),
        "dosage": _text(item.dosage, "1 Tablet"),
        "frequency": _text(item.frequency, "Daily"),
        "meal": _text(item.meal, "After Food"),
        "instructions": _text(item.instructions, "As prescribed"),
        "duration_days": item.duration_days if item.duration_days is not None else 7,
        "item_type": _item_type(item),
        "route": _route_for(item),
        "prescribed_by": doctor_name,
    }



def _encounter_out(e: ClinicalEncounter) -> Dict[str, Any]:
    return {
        "id": e.id,
        "patientMrn": e.mrn,
        "opdTokenId": e.opd_token_id,
        "doctorName": e.last_doctor_name,
        "specialty": e.specialty,
        "facility": e.facility,
        "visitDate": e.visit_date,
        "visitSource": e.visit_source,
        "vitals": e.vitals or {},
        "subjective": e.subjective,
        "objective": e.objective,
        "assessment": e.assessment,
        "plan": e.plan,
        "primaryDiagnosis": e.primary_diagnosis,
        "secondaryDiagnosis": e.secondary_diagnosis,
        "symptoms": e.symptoms or [],
        "clinicalRemarks": e.clinical_remarks,
        "prescriptions": e.prescriptions or [],
        "createdAt": e.created_at.isoformat() if e.created_at else None,
    }



def _row_out(row: Any) -> Dict[str, Any]:
    return {c.name: getattr(row, c.name) for c in row.__table__.columns}



async def _find_token_for_update(db: AsyncSession, payload: EncounterCreate) -> Optional[OpdQueue]:
    """
    Exact lookup only: token number first, then token id. Never a fuzzy match.
    The row is locked until the save commits or rolls back, so two saves cannot
    both pass the one-consultation check.
    """
    token_number = _text(payload.token_number)
    token_id = _text(payload.token_id)
    if token_number:
        query = select(OpdQueue).where(OpdQueue.token_number == token_number)
    elif token_id:
        query = select(OpdQueue).where(OpdQueue.id == token_id)
    else:
        return None
    result = await db.execute(query.with_for_update())
    return result.scalars().first()



def _split_diagnosis(raw: str) -> Tuple[str, Optional[str]]:
    """Returns (name, code). Code is None when the text has no "(CODE)" part."""
    match = DIAGNOSIS_PATTERN.match(raw)
    if match:
        return _text(match.group("name")), match.group("code").upper()
    return raw, None



async def resolve_diagnosis(db: AsyncSession, raw_value: Any, label: str) -> str:
    """
    Pick-only check for a diagnosis. Returns the canonical stored form "Display name (CODE)".
    Raises 422 when the text is not an active disease with a verified ICD-10 code.
    Also used by the admission endpoint.
    """
    raw = _text(raw_value)
    if not raw:
        raise HTTPException(
            status_code=422,
            detail=f"Pick the {label} from the disease list. Nothing was saved.",
        )


    name, code = _split_diagnosis(raw)
    result = await db.execute(
        select(DiseaseMaster).where(
            DiseaseMaster.is_active.is_(True),
            func.lower(DiseaseMaster.display_name) == name.lower(),
        )
    )
    disease = result.scalars().first()
    if disease is None:
        raise HTTPException(
            status_code=422,
            detail=f"'{raw}' is not in the disease list. Pick the {label} from the list. Nothing was saved.",
        )
    if not disease.icd10_code:
        raise HTTPException(
            status_code=422,
            detail=f"'{disease.display_name}' has no verified ICD-10 code, so it cannot be used as a diagnosis. Nothing was saved.",
        )
    if code is not None and code != disease.icd10_code.upper():
        raise HTTPException(
            status_code=422,
            detail=f"The code does not match '{disease.display_name}'. Pick the {label} again. Nothing was saved.",
        )
    return f"{disease.display_name} ({disease.icd10_code})"



async def resolve_symptoms(db: AsyncSession, names: List[Any]) -> List[str]:
    """
    Pick-only check for symptoms. Returns the cleaned list of original names, order kept.
    Raises 422 when any name is not an active symptom master entry. Also used by the admission endpoint.
    """
    cleaned = list(dict.fromkeys(_text(n) for n in names if _text(n)))
    if not cleaned:
        return []
    result = await db.execute(
        select(SymptomMaster.original_name).where(
            SymptomMaster.is_active.is_(True),
            SymptomMaster.original_name.in_(cleaned),
        )
    )
    found = set(result.scalars().all())
    unknown = [name for name in cleaned if name not in found]
    if unknown:
        raise HTTPException(
            status_code=422,
            detail=f"Unknown symptom(s): {', '.join(unknown)}. Choose symptoms from the list. Nothing was saved.",
        )
    return cleaned



async def resolve_tests(db: AsyncSession, names: List[str]) -> List[str]:
    """
    Pick-only check for recommended tests. Each name must be an active TEST row in the price list.
    Returns the names unchanged. Raises 422 with the names that are missing or inactive.
    """
    if not names:
        return []
    result = await db.execute(
        select(PriceItem.item_name).where(
            PriceItem.item_type == "TEST",
            PriceItem.is_active.is_(True),
            PriceItem.item_name.in_(names),
        )
    )
    found = set(result.scalars().all())
    unknown = [name for name in names if name not in found]
    if unknown:
        raise HTTPException(
            status_code=422,
            detail=f"Not an active test in the price list: {', '.join(unknown)}. Remove them and try again. Nothing was saved.",
        )
    return names



async def resolve_price_items(
    db: AsyncSession,
    items: List[PrescriptionItemInput],
    visit_source: str,
) -> None:
    """
    HOSPITAL visits only: each medicine and injection must be an active price list row of the same type,
    so every saved item can be billed. EXTERNAL visits are skipped, because their medicines are never billed.
    Nothing is written here. Raises 422 with the names that are missing or inactive.
    """
    if visit_source != "HOSPITAL" or not items:
        return
    wanted: Dict[str, List[str]] = {}
    for item in items:
        item_type = _item_type(item)
        name = _text(item.name)
        names = wanted.setdefault(item_type, [])
        if name not in names:
            names.append(name)
    missing: List[str] = []
    for item_type, names in wanted.items():
        result = await db.execute(
            select(PriceItem.item_name).where(
                PriceItem.item_type == item_type,
                PriceItem.is_active.is_(True),
                PriceItem.item_name.in_(names),
            )
        )
        found = set(result.scalars().all())
        missing.extend(f"{name} ({item_type.title()})" for name in names if name not in found)
    if missing:
        raise HTTPException(
            status_code=422,
            detail=f"Not an active item in the price list: {', '.join(missing)}. Remove them and try again. Nothing was saved.",
        )



async def _build_vital_row(db: AsyncSession, payload: VitalsCreate, doctor_name: str) -> PatientVital:
    """
    Checks the patient and the optional admission, then builds the vitals row.
    Nothing is written here. The caller adds the row and commits.
    """
    mrn = _text(payload.patient_mrn)
    if not mrn:
        raise HTTPException(status_code=422, detail="Patient MRN is required.")


    profile = (
        await db.execute(select(PatientProfile.mrn).where(PatientProfile.mrn == mrn))
    ).first()
    if profile is None:
        raise HTTPException(status_code=404, detail=f"No patient found for MRN {mrn}. Nothing was saved.")


    admission_id = _text(payload.admission_id) or None
    if admission_id is not None:
        admission = (
            await db.execute(select(InpatientAdmission).where(InpatientAdmission.id == admission_id))
        ).scalars().first()
        if admission is None:
            raise HTTPException(status_code=404, detail="Admission not found. Nothing was saved.")
        if _text(admission.mrn) != mrn:
            raise HTTPException(
                status_code=409,
                detail="This admission belongs to a different patient. Nothing was saved.",
            )
        if not admission.is_active:
            raise HTTPException(
                status_code=409,
                detail="This admission is closed. Vitals cannot be added. Nothing was saved.",
            )


    return PatientVital(
        mrn=mrn,
        admission_id=admission_id,
        systolic=payload.systolic,
        diastolic=payload.diastolic,
        heart_rate=payload.heart_rate,
        spo2=payload.spo2,
        blood_sugar=payload.blood_sugar,
        blood_sugar_type=payload.blood_sugar_type,
        temperature=payload.temperature,
        notes=_text(payload.notes) or None,
        recorded_by=doctor_name,
        recorded_at=utc_now_naive(),
    )



# ---------------------------------------------------------------------------
# Encounters (consultations)
# ---------------------------------------------------------------------------



@router.get("/encounters/patient/{mrn}")
async def get_patient_encounters(
    mrn: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_doctor_or_own(current_user, mrn)
    result = await db.execute(
        select(ClinicalEncounter)
        .where(ClinicalEncounter.mrn == mrn)
        .order_by(ClinicalEncounter.created_at.desc())
    )
    return [_encounter_out(e) for e in result.scalars().all()]



@router.post("/encounters", status_code=status.HTTP_201_CREATED)
async def create_encounter(
    payload: EncounterCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_doctor(current_user)


    mrn = _text(payload.patient_mrn)
    visit_source = _text(payload.visit_source, "HOSPITAL").upper()
    facility = _text(payload.facility)
    visit_date_input = _text(payload.visit_date)


    if not mrn:
        raise HTTPException(status_code=422, detail="Patient MRN is required.")
    if visit_source not in VALID_VISIT_SOURCES:
        raise HTTPException(status_code=422, detail="Visit source must be HOSPITAL or EXTERNAL.")
    if visit_source == "EXTERNAL":
        if not facility:
            raise HTTPException(status_code=422, detail="Enter the name of the other hospital.")
        if not visit_date_input:
            raise HTTPException(status_code=422, detail="Enter the visit date for the other hospital.")


    tests = _unique_tests(payload.recommended_tests)
    if visit_source == "EXTERNAL" and tests:
        raise HTTPException(
            status_code=422,
            detail="Lab orders are not created for another hospital visit. Remove the tests and try again.",
        )
    tests = await resolve_tests(db, tests)


    _validate_items(payload.prescriptions)
    await resolve_price_items(db, payload.prescriptions, visit_source)


    profile_result = await db.execute(select(PatientProfile).where(PatientProfile.mrn == mrn))
    profile = profile_result.scalars().first()
    if profile is None:
        raise HTTPException(status_code=404, detail=f"No patient found for MRN {mrn}.")


    # Diagnoses and symptoms are checked before any write.
    primary_value = await resolve_diagnosis(db, payload.primary_diagnosis, "primary diagnosis")
    secondary_value: Optional[str] = None
    if _text(payload.secondary_diagnosis):
        secondary_value = await resolve_diagnosis(db, payload.secondary_diagnosis, "secondary diagnosis")
        if secondary_value == primary_value:
            raise HTTPException(
                status_code=422,
                detail="The secondary diagnosis must be different from the primary. Nothing was saved.",
            )
    symptom_values = await resolve_symptoms(db, payload.symptoms)


    token: Optional[OpdQueue] = None
    if visit_source == "HOSPITAL":
        token = await _find_token_for_update(db, payload)
        if token is None:
            raise HTTPException(
                status_code=404,
                detail="The token for this consultation was not found. Nothing was saved.",
            )
        if _text(token.mrn) != mrn:
            raise HTTPException(
                status_code=409,
                detail="This token belongs to a different patient. Nothing was saved.",
            )
        token_status = _text(token.status).upper()
        if token_status not in OPEN_TOKEN_STATUSES:
            raise HTTPException(
                status_code=409,
                detail=f"This token is {token_status}. Only waiting, in-consultation or emergency tokens can be consulted. Nothing was saved.",
            )
        existing = await db.execute(
            select(ClinicalEncounter.id).where(ClinicalEncounter.opd_token_id == token.id)
        )
        if existing.first() is not None:
            raise HTTPException(
                status_code=409,
                detail="A consultation is already saved for this token. Nothing was saved.",
            )


    doctor_name = _text(current_user.full_name, "Doctor")
    visit_day = visit_date_input or _today()
    facility_value = facility or DEFAULT_FACILITY
    token_id_value = token.id if token is not None else None
    token_number = token.token_number if token is not None else None
    ordered_tests: List[str] = []


    try:
        encounter = ClinicalEncounter(
            mrn=mrn,
            opd_token_id=token_id_value,
            last_doctor_name=doctor_name,
            specialty=_text(payload.specialty, DEFAULT_SPECIALTY),
            visit_date=visit_day,
            facility=facility_value,
            visit_source=visit_source,
            vitals=payload.vitals or {},
            subjective=_text(payload.subjective),
            objective=_text(payload.objective),
            assessment=_text(payload.assessment),
            plan=_text(payload.plan),
            primary_diagnosis=primary_value,
            secondary_diagnosis=secondary_value,
            symptoms=symptom_values,
            clinical_remarks=_text(payload.clinical_remarks),
            prescriptions=[_encounter_json(item, doctor_name) for item in payload.prescriptions],
        )
        db.add(encounter)
        await db.flush()  # assigns encounter.id


        # Only hospital visits feed the active medicine list and the lab orders.
        if visit_source == "HOSPITAL":
            for item in payload.prescriptions:
                db.add(
                    Prescription(
                        id=f"rx-{uuid.uuid4().hex[:8]}",
                        mrn=mrn,
                        encounter_id=encounter.id,
                        item_type=_item_type(item),
                        medication_name=_text(item.name),
                        dosage=_text(item.dosage, "1 Tablet"),
                        route=_route_for(item),
                        frequency=_text(item.frequency, "Daily"),
                        meal=_text(item.meal, "After Food"),
                        instructions=_text(item.instructions, "As prescribed"),
                        prescribed_by=doctor_name,
                        status="active",
                        taken_today=False,
                        adherence_score=100,
                    )
                )


            for test in tests:
                db.add(
                    LabReport(
                        id=f"lab-{uuid.uuid4().hex[:8]}",
                        mrn=mrn,
                        patient_name=profile.full_name,
                        test_name=test,
                        collection_date=_today(),
                        file_path="",
                        status="ORDERED",
                        biomarkers=[],
                        ai_summary=None,
                        has_critical=False,
                    )
                )
                ordered_tests.append(test)


            if token is not None:
                token.status = "COMPLETED"


        if payload.first_visit:
            profile.no_prior_visits = True


        await db.commit()
        await db.refresh(encounter)
    except IntegrityError:
        await db.rollback()
        logger.exception("Consultation save conflicted for MRN %s", mrn)
        raise HTTPException(
            status_code=409,
            detail="This consultation conflicts with a record that is already saved. Nothing was saved.",
        )
    except Exception:
        await db.rollback()
        logger.exception("Failed to save consultation for MRN %s", mrn)
        raise HTTPException(
            status_code=500,
            detail="Could not save the consultation. The token was not closed. Please try again.",
        )


    if token_number is not None:
        try:
            await ws_manager.broadcast(
                "queue",
                {
                    "event": "ENCOUNTER_COMPLETED",
                    "data": {"tokenNumber": token_number, "mrn": mrn},
                },
            )
        except Exception:
            logger.warning("WebSocket broadcast failed after encounter %s", encounter.id)


    return {**_encounter_out(encounter), "orderedTests": ordered_tests}



# ---------------------------------------------------------------------------
# Vitals
# ---------------------------------------------------------------------------



@router.get("/vitals")
async def list_vitals(
    mrn: str = Query(...),
    admission_id: Optional[str] = Query(default=None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Vitals history for a patient, newest first. Optional admission_id narrows it to one admission.
    Doctors can read any patient. A patient can read only their own.
    """
    _require_doctor_or_own(current_user, mrn)
    query = select(PatientVital).where(PatientVital.mrn == mrn)
    if _text(admission_id):
        query = query.where(PatientVital.admission_id == _text(admission_id))
    query = query.order_by(PatientVital.recorded_at.desc())
    result = await db.execute(query)
    return [_row_out(v) for v in result.scalars().all()]



@router.post("/vitals", status_code=status.HTTP_201_CREATED)
async def log_vitals(
    payload: VitalsCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Records one set of vitals. Doctor only. Unmeasured values stay empty.
    The recording doctor is the logged-in doctor.
    """
    _require_doctor(current_user)
    doctor_name = _text(current_user.full_name, _text(current_user.username, "Doctor"))


    try:
        vital = await _build_vital_row(db, payload, doctor_name)
        db.add(vital)
        await db.commit()
        await db.refresh(vital)
    except HTTPException:
        await db.rollback()
        raise
    except Exception:
        await db.rollback()
        logger.exception("Failed to save vitals for MRN %s", payload.patient_mrn)
        raise HTTPException(status_code=500, detail="Could not save vitals. Nothing was saved. Please try again.")


    return _row_out(vital)



# ---------------------------------------------------------------------------
# Prescriptions (standalone)
# ---------------------------------------------------------------------------



@router.get("/prescriptions")
async def list_prescriptions(
    mrn: str = Query(...),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_doctor_or_own(current_user, mrn)
    result = await db.execute(select(Prescription).where(Prescription.mrn == mrn))
    return [_row_out(rx) for rx in result.scalars().all()]



@router.post("/prescriptions", status_code=status.HTTP_201_CREATED)
async def add_prescription(
    payload: PrescriptionAdd,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_doctor(current_user)


    encounter = await db.get(ClinicalEncounter, payload.encounter_id)
    if encounter is None:
        raise HTTPException(status_code=404, detail="Encounter not found. Nothing was saved.")
    if _text(encounter.visit_source).upper() != "HOSPITAL":
        raise HTTPException(
            status_code=422,
            detail="Medicines from another hospital stay in that visit record. They cannot be added to the active list.",
        )


    _validate_items([payload])
    await resolve_price_items(db, [payload], "HOSPITAL")


    rx = Prescription(
        id=f"rx-{uuid.uuid4().hex[:8]}",
        mrn=encounter.mrn,
        encounter_id=encounter.id,
        item_type=_item_type(payload),
        medication_name=_text(payload.name),
        dosage=_text(payload.dosage, "1 Tablet"),
        route=_route_for(payload),
        frequency=_text(payload.frequency, "Daily"),
        meal=_text(payload.meal, "After Food"),
        instructions=_text(payload.instructions, "As prescribed"),
        prescribed_by=_text(current_user.full_name, "Doctor"),
        status="active",
        taken_today=False,
        adherence_score=100,
    )
    db.add(rx)
    try:
        await db.commit()
        await db.refresh(rx)
    except Exception:
        await db.rollback()
        logger.exception("Failed to save prescription for encounter %s", encounter.id)
        raise HTTPException(status_code=500, detail="Could not save the prescription. Please try again.")
    return _row_out(rx)



@router.patch("/prescriptions/{rx_id}/taken")
async def toggle_prescription_taken(
    rx_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    rx = await db.get(Prescription, rx_id)
    if rx is None:
        raise HTTPException(status_code=404, detail="Prescription not found.")
    _require_doctor_or_own(current_user, rx.mrn)


    rx.taken_today = not bool(rx.taken_today)
    try:
        await db.commit()
        await db.refresh(rx)
    except Exception:
        await db.rollback()
        logger.exception("Failed to update prescription %s", rx_id)
        raise HTTPException(status_code=500, detail="Could not update the prescription. Please try again.")
    return _row_out(rx)