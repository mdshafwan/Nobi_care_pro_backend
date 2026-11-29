"""
Nobi Care Pro - Clinical Operations Router
Handles doctor encounters, SOAP notes, vital signs telemetry, prescriptions, and adherence tracking.
"""

import uuid
import logging
from datetime import datetime, timezone
from typing import List, Optional, Dict, Any

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, update, func, or_
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.security import get_current_user
from app.core.websocket import ws_manager
from app.models.domain import User, ClinicalEncounter, PatientVital, Prescription, OpdQueue, PatientProfile

logger = logging.getLogger("nobicare.clinical")
router = APIRouter(prefix="/api/clinical", tags=["Clinical Operations"])


# ---------------------------------------------------------
# Pydantic Schemas
# ---------------------------------------------------------
class PrescriptionItemInput(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    name: Optional[str] = None
    medication_name: Optional[str] = Field(None, alias="medicationName")
    dosage: Optional[str] = "1 Tablet"
    frequency: Optional[str] = "Daily"
    meal: Optional[str] = "After Food"
    instructions: Optional[str] = "As prescribed"
    duration_days: Optional[int] = Field(7, alias="durationDays")


class EncounterCreate(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    patient_mrn: Optional[str] = Field(None, alias="patientMrn")
    mrn: Optional[str] = None
    doctor_id: Optional[str] = Field(None, alias="doctorId")
    doctor_name: Optional[str] = Field(None, alias="doctorName")
    specialty: Optional[str] = "Internal Medicine & Cardiology"
    token_id: Optional[str] = Field(None, alias="tokenId")
    token_number: Optional[str] = Field(None, alias="tokenNumber")
    subjective: Optional[str] = ""
    objective: Optional[str] = ""
    assessment: Optional[str] = ""
    plan: Optional[str] = ""
    primary_diagnosis: Optional[str] = Field("Routine Consultation", alias="primaryDiagnosis")
    secondary_diagnosis: Optional[str] = Field(None, alias="secondaryDiagnosis")
    clinical_remarks: Optional[str] = Field("", alias="clinicalRemarks")
    vitals: Optional[Dict[str, Any]] = None
    prescriptions: Optional[List[Dict[str, Any]]] = None
    recommended_tests: Optional[List[str]] = Field(None, alias="recommendedTests")
    status: Optional[str] = "completed"


class VitalsCreate(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    patient_mrn: Optional[str] = Field(None, alias="patientMrn")
    mrn: Optional[str] = None
    systolic: int = 120
    diastolic: int = 80
    heart_rate: Optional[int] = Field(72, alias="heartRate")
    spo2: Optional[int] = 98
    blood_sugar: Optional[float] = Field(98.0, alias="bloodSugar")
    temperature: Optional[float] = 98.6
    notes: Optional[str] = None


class PrescriptionCreate(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    mrn: Optional[str] = None
    patient_mrn: Optional[str] = Field(None, alias="patientMrn")
    name: Optional[str] = None
    medication_name: Optional[str] = Field(None, alias="medicationName")
    dosage: Optional[str] = "1 Tablet"
    frequency: Optional[str] = "Daily"
    meal: Optional[str] = "After Food"
    instructions: Optional[str] = "As prescribed"
    prescribed_by: Optional[str] = Field(None, alias="prescribedBy")


# ---------------------------------------------------------
# 1. Clinical Encounters Endpoints
# ---------------------------------------------------------
@router.get("/encounters/patient/{mrn}")
async def get_patient_encounters(
    mrn: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Returns all longitudinal clinical encounters, SOAP notes, and diagnoses for a patient MRN.
    """
    query = (
        select(ClinicalEncounter)
        .where(ClinicalEncounter.mrn == mrn)
        .order_by(ClinicalEncounter.created_at.desc())
    )
    result = await db.execute(query)
    encounters = result.scalars().all()

    return [
        {
            "id": enc.id,
            "mrn": enc.mrn,
            "lastDoctorName": enc.last_doctor_name,
            "specialty": enc.specialty,
            "visitDate": enc.visit_date,
            "facility": enc.facility,
            "vitals": enc.vitals or {},
            "primaryDiagnosis": enc.primary_diagnosis,
            "secondaryDiagnosis": enc.secondary_diagnosis,
            "clinicalRemarks": enc.clinical_remarks,
            "prescriptions": enc.prescriptions or [],
            "createdAt": enc.created_at.isoformat() if enc.created_at else None
        }
        for enc in encounters
    ]


@router.post("/encounters", status_code=status.HTTP_201_CREATED)
async def create_encounter(
    encounter_in: EncounterCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Finalizes a Doctor Consultation encounter, records diagnosis & SOAP notes,
    spawns prescription rows, and marks the OPD queue token as COMPLETED.
    """
    try:
        target_mrn = encounter_in.mrn or encounter_in.patient_mrn or current_user.staff_or_mrn_id
        doctor_name = encounter_in.doctor_name or current_user.full_name or "Dr. Sarah Jenkins, MD"
        diagnosis = encounter_in.primary_diagnosis or encounter_in.assessment or "Clinical Consultation"
        
        remarks = encounter_in.clinical_remarks
        if not remarks:
            parts = []
            if encounter_in.subjective:
                parts.append(f"Subjective: {encounter_in.subjective}")
            if encounter_in.objective:
                parts.append(f"Objective: {encounter_in.objective}")
            if encounter_in.plan:
                parts.append(f"Plan: {encounter_in.plan}")
            remarks = "\n".join(parts) or "Routine outpatient follow-up consultation."

        rx_payload = encounter_in.prescriptions or []

        # 1. Create Encounter Record
        new_encounter = ClinicalEncounter(
            mrn=target_mrn,
            last_doctor_name=doctor_name,
            specialty=encounter_in.specialty or "Internal Medicine & Cardiology",
            visit_date=datetime.now(timezone.utc).strftime("%Y-%m-%d"),
            facility="Nobi Care Metro Hospital",
            vitals=encounter_in.vitals or {},
            primary_diagnosis=diagnosis,
            secondary_diagnosis=encounter_in.secondary_diagnosis,
            clinical_remarks=remarks,
            prescriptions=rx_payload
        )
        db.add(new_encounter)
        await db.flush()

        # 2. Automatically spawn database rows in prescriptions table
        for rx in rx_payload:
            med_name = rx.get("name") or rx.get("medication_name") or rx.get("medicationName") or rx.get("medication") or "Prescribed Drug"
            db_rx = Prescription(
                id=f"rx-{uuid.uuid4().hex[:8]}",
                mrn=target_mrn,
                encounter_id=new_encounter.id,
                medication_name=med_name,
                dosage=rx.get("dosage", "1 Tablet"),
                frequency=rx.get("frequency", "Daily"),
                meal=rx.get("meal", "After Food"),
                instructions=rx.get("instructions", "As prescribed"),
                prescribed_by=doctor_name,
                status="active",
                taken_today=False,
                adherence_score=100
            )
            db.add(db_rx)

        # 3. Advance / Complete matching OPD Queue Token
        token_identifier = encounter_in.token_number or encounter_in.token_id
        queue_query = select(OpdQueue).where(
            or_(
                OpdQueue.token_number == token_identifier,
                OpdQueue.id == token_identifier,
                OpdQueue.mrn == target_mrn
            )
        ).order_by(OpdQueue.created_at.desc())
        queue_res = await db.execute(queue_query)
        active_token = queue_res.scalars().first()

        if active_token and active_token.status.upper() in ["WAITING", "IN_CONSULTATION"]:
            active_token.status = "COMPLETED"

        await db.commit()
        await db.refresh(new_encounter)

        # 4. Broadcast Real-Time WebSocket Event
        try:
            await ws_manager.broadcast("queue", {
                "event": "ENCOUNTER_COMPLETED",
                "data": {
                    "mrn": target_mrn,
                    "doctorName": doctor_name,
                    "diagnosis": diagnosis,
                    "tokenNumber": active_token.token_number if active_token else None
                }
            })
        except Exception as ws_err:
            logger.warning(f"WebSocket broadcast skipped: {ws_err}")

        return {
            "id": new_encounter.id,
            "mrn": new_encounter.mrn,
            "lastDoctorName": new_encounter.last_doctor_name,
            "specialty": new_encounter.specialty,
            "visitDate": new_encounter.visit_date,
            "primaryDiagnosis": new_encounter.primary_diagnosis,
            "prescriptions": new_encounter.prescriptions,
            "message": "Encounter finalized, prescriptions recorded, and OPD token completed."
        }

    except Exception as exc:
        logger.error(f"Error finalizing clinical encounter: {exc}")
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Clinical encounter creation failed: {str(exc)}"
        )


# ---------------------------------------------------------
# 2. Vitals Telemetry Endpoints
# ---------------------------------------------------------
@router.get("/vitals/patient/{mrn}")
async def get_patient_vitals(
    mrn: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Returns the last 14 telemetry vitals records for a patient ordered chronologically for charts.
    """
    query = (
        select(PatientVital)
        .where(PatientVital.mrn == mrn)
        .order_by(PatientVital.recorded_at.desc())
        .limit(14)
    )
    result = await db.execute(query)
    vitals = result.scalars().all()

    return [
        {
            "id": v.id,
            "patientMrn": v.mrn,
            "systolic": v.systolic,
            "diastolic": v.diastolic,
            "heartRate": v.heart_rate,
            "spo2": v.spo2,
            "bloodSugar": float(v.blood_sugar or 98.0),
            "temperature": float(v.temperature or 98.6),
            "recordedAt": v.recorded_at.isoformat() if v.recorded_at else None,
            "day": v.recorded_at.strftime("%a") if v.recorded_at else "Today",
            "lastUpdated": v.recorded_at.strftime("%I:%M %p") if v.recorded_at else "Live Monitor"
        }
        for v in reversed(vitals)
    ]


@router.post("/vitals", status_code=status.HTTP_201_CREATED)
async def log_patient_vitals(
    vital_in: VitalsCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Logs vital sign telemetry parameters for a patient.
    """
    target_mrn = vital_in.mrn or vital_in.patient_mrn or current_user.staff_or_mrn_id
    hr = vital_in.heart_rate or 72
    sugar = vital_in.blood_sugar or 98.0

    new_vital = PatientVital(
        mrn=target_mrn,
        systolic=vital_in.systolic,
        diastolic=vital_in.diastolic,
        heart_rate=hr,
        spo2=vital_in.spo2 or 98,
        blood_sugar=sugar,
        temperature=vital_in.temperature or 98.6,
        notes=vital_in.notes
    )
    db.add(new_vital)
    await db.commit()
    await db.refresh(new_vital)

    return {
        "id": new_vital.id,
        "patientMrn": new_vital.mrn,
        "systolic": new_vital.systolic,
        "diastolic": new_vital.diastolic,
        "heartRate": new_vital.heart_rate,
        "spo2": new_vital.spo2,
        "bloodSugar": new_vital.blood_sugar,
        "temperature": new_vital.temperature,
        "recordedAt": new_vital.recorded_at.isoformat(),
        "day": new_vital.recorded_at.strftime("%a"),
        "lastUpdated": new_vital.recorded_at.strftime("%I:%M %p")
    }


# ---------------------------------------------------------
# 3. Prescriptions & Adherence Endpoints
# ---------------------------------------------------------
@router.get("/prescriptions/patient/{mrn}")
async def get_patient_prescriptions(
    mrn: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Returns active and historical medications for a patient with adherence metrics.
    """
    query = (
        select(Prescription)
        .where(Prescription.mrn == mrn)
        .order_by(Prescription.created_at.desc())
    )
    result = await db.execute(query)
    prescriptions = result.scalars().all()

    return [
        {
            "id": p.id,
            "name": p.medication_name,
            "medicationName": p.medication_name,
            "dosage": p.dosage,
            "frequency": p.frequency,
            "meal": p.meal,
            "schedule": f"{p.dosage} ({p.frequency})",
            "instructions": p.instructions,
            "prescribedBy": p.prescribed_by,
            "status": p.status,
            "taken": p.taken_today,
            "adherenceScore": p.adherence_score
        }
        for p in prescriptions
    ]


@router.post("/prescriptions", status_code=status.HTTP_201_CREATED)
async def add_prescription(
    p_in: PrescriptionCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Adds a single prescription or patient self-reminder to the medical record.
    """
    target_mrn = p_in.mrn or p_in.patient_mrn or current_user.staff_or_mrn_id
    med_name = p_in.name or p_in.medication_name or "Custom Supplement"
    doctor_str = p_in.prescribed_by or ("Self-Added Reminder" if current_user.role == "patient" else current_user.full_name or "Attending Clinician")

    new_p = Prescription(
        id=f"rx-{uuid.uuid4().hex[:8]}",
        mrn=target_mrn,
        medication_name=med_name,
        dosage=p_in.dosage or "1 Tablet",
        frequency=p_in.frequency or "Daily",
        meal=p_in.meal or "After Food",
        instructions=p_in.instructions or "As directed",
        prescribed_by=doctor_str,
        status="active",
        taken_today=False,
        adherence_score=100
    )
    db.add(new_p)
    await db.commit()
    await db.refresh(new_p)

    return {
        "id": new_p.id,
        "name": new_p.medication_name,
        "medicationName": new_p.medication_name,
        "dosage": new_p.dosage,
        "frequency": new_p.frequency,
        "meal": new_p.meal,
        "schedule": f"{new_p.dosage} ({new_p.frequency})",
        "instructions": new_p.instructions,
        "prescribedBy": new_p.prescribed_by,
        "taken": new_p.taken_today,
        "adherenceScore": new_p.adherence_score
    }


@router.patch("/prescriptions/{rx_id}/taken")
async def toggle_prescription_taken(
    rx_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Toggles the daily taken adherence status for a prescription pill tracker.
    """
    query = select(Prescription).where(Prescription.id == rx_id)
    result = await db.execute(query)
    p = result.scalar_one_or_none()
    if not p:
        raise HTTPException(status_code=404, detail="Prescription record not found")

    p.taken_today = not p.taken_today
    p.status = "taken" if p.taken_today else "active"
    await db.commit()
    await db.refresh(p)

    return {
        "id": p.id,
        "taken": p.taken_today,
        "status": p.status,
        "adherenceScore": p.adherence_score
    }