"""
Nobi Care Pro - Hospital Operations Router
Handles doctors on duty, bed management, inpatient admissions, OPD tokens, and financial ledger KPIs.
"""

import uuid
import logging
from datetime import datetime, timezone
from typing import List, Optional, Dict, Any

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select, update, func, or_
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.security import get_current_user
from app.models.domain import User, HospitalBed, FinancialLedger, InpatientAdmission, OpdQueue, PatientProfile

logger = logging.getLogger("nobicare.ops")
router = APIRouter(prefix="/api/ops", tags=["Hospital Operations"])


# ---------------------------------------------------------
# Pydantic Schemas
# ---------------------------------------------------------
class BedAssignInput(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    bed_id: Optional[str] = None
    bedId: Optional[str] = None
    patient_mrn: Optional[str] = None
    patientMrn: Optional[str] = None
    patient_name: Optional[str] = None
    patientName: Optional[str] = None
    ward: Optional[str] = None
    diagnosis: Optional[str] = "Clinical Inpatient Observation"
    doctor: Optional[str] = "Dr. Sarah Jenkins, MD"


class AdmissionCreateInput(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    mrn: Optional[str] = None
    patient_mrn: Optional[str] = None
    ward: str
    bed_number: Optional[str] = None
    bedNumber: Optional[str] = None
    attending_physician: Optional[str] = None
    attendingPhysician: Optional[str] = None
    diagnosis: Optional[str] = "Inpatient Observation"


# ---------------------------------------------------------
# 1. Hospital Operations Statistics & Live KPIs
# ---------------------------------------------------------
@router.get("/stats")
@router.get("/kpis")
async def get_hospital_kpi_stats(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Returns aggregated hospital operations metrics for the Reception & Admin Dashboards.
    Calculates total patient intake, active doctors on duty, consult fees, and bed occupancy.
    """
    try:
        # 1. Total OPD Tokens issued today / all-time
        token_count_query = select(func.count(OpdQueue.id))
        token_count_res = await db.execute(token_count_query)
        total_intake = token_count_res.scalar() or 0

        # 2. Total Consult Fees Collected (Paid in FinancialLedger)
        fees_query = select(func.coalesce(func.sum(FinancialLedger.amount), 0.0)).where(
            func.upper(FinancialLedger.status) == "PAID"
        )
        fees_res = await db.execute(fees_query)
        collected_fees = float(fees_res.scalar() or 0.0)

        # 3. Active Doctors on Duty
        doc_count_query = select(func.count(User.id)).where(
            func.lower(User.role) == "doctor",
            or_(User.is_on_duty == True, User.is_on_duty == None)
        )
        doc_count_res = await db.execute(doc_count_query)
        active_doctors = doc_count_res.scalar() or 0

        # 4. Total and Occupied Beds
        beds_query = select(HospitalBed)
        beds_res = await db.execute(beds_query)
        all_beds = beds_res.scalars().all()
        total_beds = len(all_beds)
        occupied_beds = sum(1 for b in all_beds if (b.status or "").upper() == "OCCUPIED")
        vacant_beds = total_beds - occupied_beds

        # 5. Waiting Queue count
        waiting_query = select(func.count(OpdQueue.id)).where(
            func.upper(OpdQueue.status).in_(["WAITING", "IN_CONSULTATION"])
        )
        waiting_res = await db.execute(waiting_query)
        waiting_count = waiting_res.scalar() or 0

        return {
            "totalIntakeToday": total_intake,
            "totalPatients": total_intake,
            "activeDoctorsOnDuty": active_doctors,
            "avgWaitingWindow": "10-15 Mins" if waiting_count > 0 else "5 Mins",
            "collectedConsultFees": collected_fees,
            "totalRevenue": collected_fees,
            "totalBeds": total_beds,
            "occupiedBeds": occupied_beds,
            "vacantBeds": vacant_beds,
            "waitingInQueue": waiting_count,
            "status": "Operational"
        }
    except Exception as exc:
        logger.error(f"Error computing operations KPIs: {exc}")
        return {
            "totalIntakeToday": 0,
            "totalPatients": 0,
            "activeDoctorsOnDuty": 1,
            "avgWaitingWindow": "10 Mins",
            "collectedConsultFees": 0.0,
            "totalRevenue": 0.0,
            "totalBeds": 12,
            "occupiedBeds": 0,
            "vacantBeds": 12,
            "waitingInQueue": 0,
            "status": "Degraded"
        }


# ---------------------------------------------------------
# 2. Doctors On Duty Endpoints
# ---------------------------------------------------------
@router.get("/doctors-on-duty")
@router.get("/doctors")
async def get_doctors_on_duty(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Returns list of verified medical doctors available for outpatient consultations.
    """
    query = select(User).where(
        func.lower(User.role) == "doctor",
        or_(User.is_on_duty == True, User.is_on_duty == None)
    ).order_by(User.id.asc())
    result = await db.execute(query)
    doctors = result.scalars().all()

    # Fallback to any doctor if none marked strictly is_on_duty
    if not doctors:
        fallback_query = select(User).where(func.lower(User.role) == "doctor")
        res = await db.execute(fallback_query)
        doctors = res.scalars().all()

    return [
        {
            "id": doc.staff_or_mrn_id or f"DOC-{doc.id}",
            "name": doc.full_name or doc.username.capitalize(),
            "department": doc.department or "Internal Medicine & Cardiology",
            "chamber": getattr(doc, "chamber", "Room 302") or "Room 302",
            "room": getattr(doc, "chamber", "Room 302") or "Room 302",
            "fee": float(getattr(doc, "opd_fee", 50.0) or 50.0),
            "consultationFee": float(getattr(doc, "opd_fee", 50.0) or 50.0),
            "status": "Available" if getattr(doc, "is_on_duty", True) else "Off Duty"
        }
        for doc in doctors
    ]


# ---------------------------------------------------------
# 3. Bed Management & Hospital Beds
# ---------------------------------------------------------
@router.get("/beds")
@router.get("/hospital-beds")
async def get_hospital_beds(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Returns all hospital inpatient telemetry and ICU beds.
    """
    query = select(HospitalBed).order_by(HospitalBed.bed_number.asc())
    result = await db.execute(query)
    beds = result.scalars().all()

    return [
        {
            "id": bed.id,
            "ward": bed.ward_name,
            "wardName": bed.ward_name,
            "bedNumber": bed.bed_number,
            "bedType": bed.bed_type,
            "status": bed.status,
            "assignedPatientMrn": bed.current_patient_mrn,
            "assignedPatientName": bed.current_patient_name,
            "dailyRate": float(bed.daily_rate or 120.0)
        }
        for bed in beds
    ]


@router.post("/beds/assign")
async def assign_bed(
    assign_in: BedAssignInput,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Assigns an inpatient bed to a patient and creates an active InpatientAdmission.
    """
    target_bed_id = assign_in.bed_id or assign_in.bedId
    target_mrn = assign_in.patient_mrn or assign_in.patientMrn
    target_name = assign_in.patient_name or assign_in.patientName

    query = select(HospitalBed).where(HospitalBed.id == target_bed_id)
    result = await db.execute(query)
    bed = result.scalar_one_or_none()

    if not bed:
        raise HTTPException(status_code=404, detail="Bed not found")

    bed.status = "OCCUPIED"
    bed.current_patient_mrn = target_mrn
    bed.current_patient_name = target_name

    # Create matching active admission record
    new_admission = InpatientAdmission(
        id=f"ADM-{uuid.uuid4().hex[:6].upper()}",
        mrn=target_mrn,
        ward=bed.ward_name,
        bed_number=bed.bed_number,
        attending_physician=assign_in.doctor or "Dr. Sarah Jenkins, MD",
        admitted_at=datetime.now(timezone.utc),
        recovery_status="Active Inpatient Telemetry",
        diagnosis=assign_in.diagnosis or "Inpatient Care",
        is_active=True
    )
    db.add(new_admission)

    await db.commit()
    await db.refresh(bed)

    return {
        "success": True,
        "message": f"Bed {bed.bed_number} assigned to {target_name}",
        "bed": {
            "id": bed.id,
            "ward": bed.ward_name,
            "bedNumber": bed.bed_number,
            "status": bed.status,
            "assignedPatientMrn": bed.current_patient_mrn,
            "assignedPatientName": bed.current_patient_name
        }
    }


@router.post("/beds/release/{bed_id}")
async def release_bed(
    bed_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Releases an occupied bed, sets status to VACANT, and archives active admissions.
    """
    query = select(HospitalBed).where(HospitalBed.id == bed_id)
    result = await db.execute(query)
    bed = result.scalar_one_or_none()

    if not bed:
        raise HTTPException(status_code=404, detail="Bed not found")

    prior_mrn = bed.current_patient_mrn

    # Free the bed
    bed.status = "VACANT"
    bed.current_patient_mrn = None
    bed.current_patient_name = None

    # Discharge active admission record if any
    if prior_mrn:
        adm_query = (
            select(InpatientAdmission)
            .where(InpatientAdmission.mrn == prior_mrn, InpatientAdmission.is_active == True)
        )
        adm_res = await db.execute(adm_query)
        admissions = adm_res.scalars().all()
        for adm in admissions:
            adm.is_active = False
            adm.discharged_at = datetime.now(timezone.utc)
            adm.recovery_status = "Discharged & Recovered"

    await db.commit()
    await db.refresh(bed)

    return {
        "success": True,
        "message": f"Bed {bed.bed_number} released and marked VACANT"
    }


# ---------------------------------------------------------
# 4. Patient Admissions
# ---------------------------------------------------------
@router.get("/admissions/patient/{mrn}")
async def get_patient_admission(
    mrn: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Returns active admission details or outpatient discharge status for a patient MRN.
    """
    query = (
        select(InpatientAdmission)
        .where(InpatientAdmission.mrn == mrn)
        .order_by(InpatientAdmission.admitted_at.desc())
    )
    result = await db.execute(query)
    admission = result.scalars().first()

    if admission and admission.is_active:
        return {
            "isAdmitted": True,
            "careType": "Inpatient Hospitalization",
            "ward": admission.ward,
            "bed": admission.bed_number,
            "status": "Active Admission",
            "admittedAt": admission.admitted_at.strftime("%b %d, %Y - %I:%M %p") if admission.admitted_at else None,
            "attendingPhysician": admission.attending_physician,
            "diagnosis": admission.diagnosis,
            "recoveryStatus": admission.recovery_status
        }

    return {
        "isAdmitted": False,
        "careType": "Outpatient",
        "ward": "Ambulatory Care",
        "bed": "None (Bed Released)",
        "status": "Discharged & Recovered",
        "admittedAt": None,
        "attendingPhysician": "Dr. Sarah Jenkins, MD",
        "diagnosis": "Routine Clinical Follow-Up",
        "recoveryStatus": "All Master Beds Released"
    }


# ---------------------------------------------------------
# 5. OPD Tokens List
# ---------------------------------------------------------
@router.get("/opd-tokens")
async def get_opd_tokens(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Returns all OPD queue tokens ordered chronologically.
    """
    query = select(OpdQueue).order_by(OpdQueue.created_at.desc())
    result = await db.execute(query)
    tokens = result.scalars().all()

    return [
        {
            "id": t.id,
            "token": t.token_number,
            "tokenNumber": t.token_number,
            "patientName": t.patient_name,
            "mrn": t.mrn,
            "doctor": t.doctor_name,
            "doctorName": t.doctor_name,
            "department": t.department,
            "room": t.chamber,
            "chamber": t.chamber,
            "fee": float(t.fee or 50.0),
            "consultationFee": float(t.fee or 50.0),
            "status": t.status,
            "priority": t.priority,
            "time": t.token_issued_at,
            "tokenIssuedAt": t.token_issued_at,
            "estimatedTime": t.estimated_time
        }
        for t in tokens
    ]


# ---------------------------------------------------------
# 6. Financial Ledger Endpoints
# ---------------------------------------------------------
@router.get("/financial-ledger")
async def get_financial_ledger(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Returns hospital income transactions, consultation fees, and pharmacy receipts.
    """
    query = select(FinancialLedger).order_by(FinancialLedger.created_at.desc())
    result = await db.execute(query)
    entries = result.scalars().all()

    return [
        {
            "id": entry.id,
            "mrn": entry.mrn,
            "patientName": entry.patient_name,
            "transactionType": entry.transaction_type,
            "amount": float(entry.amount or 0.0),
            "paymentMethod": entry.payment_method,
            "status": entry.status,
            "createdAt": entry.created_at.isoformat() if entry.created_at else None
        }
        for entry in entries
    ]