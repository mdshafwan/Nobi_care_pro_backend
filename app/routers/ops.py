import logging
import math
import uuid
from datetime import date, datetime, timezone
from typing import Any, Dict, List, Optional, Tuple



from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession



from app.core.database import get_db
from app.core.security import get_current_user, require_roles
from app.core.websocket import ws_manager
from app.models.domain import (
    AdmissionOrder,
    ClinicalEncounter,
    FinancialLedger,
    HospitalBed,
    InpatientAdmission,
    LabReport,
    OpdQueue,
    PatientProfile,
    PriceItem,
    User,
    utc_now_naive,
)
from app.routers.clinical import resolve_diagnosis, resolve_symptoms




logger = logging.getLogger("nobicare.ops")




router = APIRouter(prefix="/api/ops", tags=["Hospital Operations"])




# Ledger transaction types. The deposit label is kept so that deposits recorded before
# this change still appear on bills. Refund rows are negative amounts.
ADMISSION_DEPOSIT_LABEL = "Admission Deposit"
DEPOSIT_REFUND_LABEL = "Deposit Refund"
BILL_SETTLEMENT_LABEL = "Bill Settlement"
DEFAULT_FACILITY = "Nobi Care Pro Main Campus"
DEFAULT_DEPARTMENT = "Internal Medicine & Cardiology"



ORDER_TYPES = {"MEDICINE", "INJECTION", "IV_FLUID", "TEST"}
INJECTION_ROUTES = {"IV", "IM", "SC"}
PAYMENT_METHODS = {"CASH", "CARD", "UPI"}
REFERENCE_METHODS = {"CARD", "UPI"}
# Emergency tokens (DISPATCHED TO ER) can be admitted directly by the doctor.
OPEN_TOKEN_STATUSES = {"WAITING", "IN_CONSULTATION", "DISPATCHED TO ER"}



DOCTOR_ROLES = ["doctor"]
BILLING_ROLES = ["admin", "super_admin", "receptionist"]
STAFF_ROLES = ["doctor", "admin", "super_admin", "receptionist"]




# ---------------------------------------------------------
# Helpers
# ---------------------------------------------------------
def to_utc_iso(value: datetime) -> str:
    """Serialize a naive UTC datetime with an explicit UTC offset for the frontend."""
    return value.replace(tzinfo=timezone.utc).isoformat()




def _text(value: Any, default: str = "") -> str:
    if value is None:
        return default
    text = str(value).strip()
    return text or default




def _role(user: User) -> str:
    return _text(user.role).lower()




def _new_id(prefix: str, length: int) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:length].upper()}"




def _actor_name(user: User, fallback: str) -> str:
    return _text(user.full_name, _text(user.username, fallback))




def _is_own_record(user: User, mrn: str) -> bool:
    """A patient account reading its own MRN. Staff accounts never count as the patient."""
    own_mrn = _text(user.staff_or_mrn_id)
    return bool(mrn) and own_mrn == mrn and _role(user) not in STAFF_ROLES




def _may_view_admission_status(user: User, mrn: str) -> bool:
    return _role(user) == "doctor" or _is_own_record(user, mrn)




def _money(value: Any) -> float:
    """Rounds to paise. Adding 0.0 turns -0.0 into 0.0."""
    return round(float(value), 2) + 0.0




def _cents(value: Any) -> int:
    """Converts a rupee amount to whole paise, for exact comparisons."""
    return int(round(float(value) * 100))




def _bed_days(admitted_at: Optional[datetime], end_at: datetime) -> int:
    """Each started 24 hours counts as one day. Minimum one day."""
    if admitted_at is None:
        return 1
    seconds = (end_at - admitted_at).total_seconds()
    if seconds <= 0:
        return 1
    return max(1, math.ceil(seconds / 86400))




def _normalise_order(order: "OrderInput") -> Tuple[str, str, Optional[str]]:
    """Returns (order_type, item_name, route). Raises 422 on a bad order."""
    order_type = order.order_type.strip().upper()
    if order_type not in ORDER_TYPES:
        raise HTTPException(status_code=422, detail=f"Unknown order type '{order.order_type}'.")
    item_name = order.item_name.strip()
    route: Optional[str] = None
    if order_type == "INJECTION":
        route = _text(order.route).upper() or None
        if route not in INJECTION_ROUTES:
            raise HTTPException(
                status_code=422,
                detail=f"Injection '{item_name}' needs a route: IV, IM or SC. Nothing was saved.",
            )
    return order_type, item_name, route




async def _find_price(db: AsyncSession, order_type: str, item_name: str) -> PriceItem:
    result = await db.execute(
        select(PriceItem).where(
            PriceItem.item_type == order_type,
            PriceItem.item_name == item_name,
            PriceItem.is_active == True,  # noqa: E712
        )
    )
    price = result.scalars().first()
    if price is None:
        raise HTTPException(
            status_code=422,
            detail=f"'{item_name}' is not in the price list for {order_type}. Nothing was saved.",
        )
    return price




def _build_order_row(
    price: PriceItem,
    order: "OrderInput",
    order_type: str,
    route: Optional[str],
    admission_id: str,
    mrn: str,
    ordered_by: str,
    now: datetime,
) -> AdmissionOrder:
    is_test = order_type == "TEST"
    return AdmissionOrder(
        id=_new_id("ORD", 8),
        admission_id=admission_id,
        mrn=mrn,
        order_type=order_type,
        item_name=price.item_name,
        dose=None if is_test else (_text(order.dose) or None),
        route=route,
        frequency=None if is_test else (_text(order.frequency) or None),
        duration_days=None if is_test else order.duration_days,
        instructions=None if is_test else (_text(order.instructions) or None),
        quantity=order.quantity,
        unit_price=price.unit_price,
        total_amount=round(price.unit_price * order.quantity, 2),
        status="ACTIVE",
        ordered_by=ordered_by,
        ordered_at=now,
        billing_removed=False,
    )




def _pending_lab(admission_id: str, mrn: str, patient_name: str, test_name: str) -> LabReport:
    return LabReport(
        id=f"lab-{uuid.uuid4().hex[:8]}",
        mrn=mrn,
        admission_id=admission_id,
        patient_name=patient_name,
        test_name=test_name,
        collection_date=date.today().isoformat(),
        file_path="",
        status="ORDERED",
        biomarkers=[],
        ai_summary=None,
        has_critical=False,
    )




def _order_out(row: AdmissionOrder) -> Dict[str, Any]:
    """Full order detail. Doctor only."""
    return {
        "id": row.id,
        "admissionId": row.admission_id,
        "mrn": row.mrn,
        "orderType": row.order_type,
        "itemName": row.item_name,
        "dose": row.dose,
        "route": row.route,
        "frequency": row.frequency,
        "durationDays": row.duration_days,
        "quantity": row.quantity,
        "unitPrice": float(row.unit_price or 0.0),
        "totalAmount": float(row.total_amount or 0.0),
        "status": row.status,
        "orderedBy": row.ordered_by,
        "orderedAt": to_utc_iso(row.ordered_at) if row.ordered_at else None,
        "stoppedBy": row.stopped_by,
        "stoppedAt": to_utc_iso(row.stopped_at) if row.stopped_at else None,
        "labReportId": row.lab_report_id,
        "billingRemoved": bool(row.billing_removed),
        "billingRemovedBy": row.billing_removed_by,
        "billingRemovedAt": to_utc_iso(row.billing_removed_at) if row.billing_removed_at else None,
        "billingRemovedReason": row.billing_removed_reason,
    }




def _bill_line_out(row: AdmissionOrder) -> Dict[str, Any]:
    """Billing fields only. Shown to billing roles. No dose, frequency, instructions or orderer."""
    return {
        "id": row.id,
        "orderType": row.order_type,
        "itemName": row.item_name,
        "quantity": row.quantity,
        "unitPrice": float(row.unit_price or 0.0),
        "totalAmount": float(row.total_amount or 0.0),
        "status": row.status,
        "orderedAt": to_utc_iso(row.ordered_at) if row.ordered_at else None,
        "billingRemoved": bool(row.billing_removed),
        "billingRemovedBy": row.billing_removed_by,
        "billingRemovedAt": to_utc_iso(row.billing_removed_at) if row.billing_removed_at else None,
        "billingRemovedReason": row.billing_removed_reason,
    }




def _attendant_out(profile: PatientProfile) -> Dict[str, Any]:
    return {
        "mrn": profile.mrn,
        "attendantName": profile.attendant_name,
        "attendantRelation": profile.attendant_relation,
        "attendantPhone": profile.attendant_phone,
    }




def _admission_out(adm: InpatientAdmission) -> Dict[str, Any]:
    return {
        "id": adm.id,
        "mrn": adm.mrn,
        "bedId": adm.bed_id,
        "bedNumber": adm.bed_number,
        "ward": adm.ward,
        "diagnosis": adm.diagnosis,
        "attendingPhysician": adm.attending_physician,
        "admittedAt": to_utc_iso(adm.admitted_at) if adm.admitted_at else None,
        "dischargedAt": to_utc_iso(adm.discharged_at) if adm.discharged_at else None,
        "recoveryStatus": adm.recovery_status,
        "isActive": bool(adm.is_active),
        "opdTokenId": adm.opd_token_id,
        "bedDailyRate": float(adm.bed_daily_rate or 0.0),
        "billSettledAt": to_utc_iso(adm.bill_settled_at) if adm.bill_settled_at else None,
        "billSettledBy": adm.bill_settled_by,
    }




def _apply_attendant(patient: PatientProfile, payload: "AdmitInput") -> None:
    """A filled attendant value updates the profile. A blank one keeps the existing value."""
    if payload.attendant_name is not None:
        patient.attendant_name = payload.attendant_name
    if payload.attendant_relation is not None:
        patient.attendant_relation = payload.attendant_relation
    if payload.attendant_phone is not None:
        patient.attendant_phone = payload.attendant_phone




async def _build_bill(db: AsyncSession, admission: InpatientAdmission, show_full_detail: bool) -> Dict[str, Any]:
    """
    The bill for one admission. Used by the bill view and by settlement.
    Totals leave out lines removed from the bill. The bed charge is calculated here,
    from the admission's copied bed rate, up to discharge (or up to now while active).
    """
    orders_res = await db.execute(
        select(AdmissionOrder)
        .where(AdmissionOrder.admission_id == admission.id)
        .order_by(AdmissionOrder.ordered_at.asc())
    )
    orders = orders_res.scalars().all()

    ledger_res = await db.execute(
        select(FinancialLedger).where(FinancialLedger.admission_id == admission.id)
    )
    ledger_rows = ledger_res.scalars().all()

    deposit_net = 0.0
    refunds = 0.0
    settlements = 0.0
    for entry in ledger_rows:
        if (entry.status or "").upper() != "PAID":
            continue
        amount = float(entry.amount or 0.0)
        if entry.transaction_type == ADMISSION_DEPOSIT_LABEL:
            deposit_net += amount
        elif entry.transaction_type == DEPOSIT_REFUND_LABEL:
            # Refund rows are negative. They reduce the deposit held.
            deposit_net += amount
            refunds += -amount
        elif entry.transaction_type == BILL_SETTLEMENT_LABEL:
            settlements += amount

    billed = [o for o in orders if not o.billing_removed]
    removed = [o for o in orders if o.billing_removed]

    orders_total = _money(sum(float(o.total_amount or 0.0) for o in billed))
    active_total = _money(
        sum(float(o.total_amount or 0.0) for o in billed if (o.status or "").upper() == "ACTIVE")
    )
    removed_total = _money(sum(float(o.total_amount or 0.0) for o in removed))
    stopped_total = _money(orders_total - active_total)

    end_at = admission.discharged_at or utc_now_naive()
    bed_days = _bed_days(admission.admitted_at, end_at)
    bed_rate = float(admission.bed_daily_rate or 0.0)
    bed_charge = _money(bed_days * bed_rate)

    bill_total = _money(orders_total + bed_charge)
    balance = _money(bill_total - deposit_net - settlements)

    lines = (
        [_order_out(o) for o in orders]
        if show_full_detail
        else [_bill_line_out(o) for o in orders]
    )

    return {
        "admissionId": admission.id,
        "mrn": admission.mrn,
        "bedNumber": admission.bed_number,
        "ward": admission.ward,
        "isActive": bool(admission.is_active),
        "admittedAt": to_utc_iso(admission.admitted_at) if admission.admitted_at else None,
        "dischargedAt": to_utc_iso(admission.discharged_at) if admission.discharged_at else None,
        "bedDescription": f"Bed {admission.bed_number} ({admission.ward})",
        "bedDailyRate": _money(bed_rate),
        "bedDays": bed_days,
        "bedCharge": bed_charge,
        "ordersTotal": orders_total,
        "activeOrdersTotal": active_total,
        "stoppedOrdersTotal": stopped_total,
        "removedTotal": removed_total,
        "billTotal": bill_total,
        "depositPaid": _money(deposit_net),
        "depositRefunded": _money(refunds),
        "settlementPaid": _money(settlements),
        "balanceDue": balance,
        "amountDue": _money(max(0.0, balance)),
        "refundDue": _money(max(0.0, -balance)),
        "isSettled": admission.bill_settled_at is not None,
        "settledAt": to_utc_iso(admission.bill_settled_at) if admission.bill_settled_at else None,
        "settledBy": admission.bill_settled_by,
        "canSettle": (not admission.is_active) and admission.bill_settled_at is None,
        "orders": lines,
    }




# ---------------------------------------------------------
# Pydantic Schemas
# ---------------------------------------------------------
class OrderInput(BaseModel):
    model_config = ConfigDict(extra="forbid")



    order_type: str = Field(..., min_length=1, max_length=20)
    item_name: str = Field(..., min_length=1, max_length=150)
    dose: Optional[str] = Field(default=None, max_length=100)
    route: Optional[str] = Field(default=None, max_length=10)
    frequency: Optional[str] = Field(default=None, max_length=50)
    duration_days: Optional[int] = Field(default=None, ge=1, le=365)
    quantity: int = Field(default=1, ge=1, le=999)
    instructions: Optional[str] = Field(default=None, max_length=255)



    @field_validator("order_type", "item_name")
    @classmethod
    def not_blank(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("must not be blank")
        return value




class AdmitInput(BaseModel):
    # extra="forbid": an unknown field returns 422 with its name, never silently dropped.
    model_config = ConfigDict(extra="forbid")



    bed_id: str = Field(..., min_length=1, max_length=50)
    patient_mrn: str = Field(..., min_length=1, max_length=50)
    token_id: str = Field(..., min_length=1, max_length=50)
    # Accepted for compatibility with the older popup. Not stored. The stored diagnosis
    # always comes from primary_diagnosis after the pick-only check.
    diagnosis: Optional[str] = Field(default=None, max_length=255)
    primary_diagnosis: str = Field(..., min_length=1, max_length=255)
    secondary_diagnosis: Optional[str] = Field(default=None, max_length=255)
    symptoms: List[str] = Field(default_factory=list)
    subjective: str = Field(..., min_length=1)
    objective: str = Field(..., min_length=1)
    assessment: str = Field(..., min_length=1)
    plan: str = Field(..., min_length=1)
    clinical_remarks: Optional[str] = ""
    orders: List[OrderInput] = Field(default_factory=list)
    tests: List[str] = Field(default_factory=list)
    # Optional attendant details. Saved on the patient profile when filled.
    attendant_name: Optional[str] = Field(default=None, max_length=150)
    attendant_relation: Optional[str] = Field(default=None, max_length=50)
    attendant_phone: Optional[str] = Field(default=None, max_length=20)



    @field_validator(
        "bed_id", "patient_mrn", "token_id", "primary_diagnosis",
        "subjective", "objective", "assessment", "plan",
    )
    @classmethod
    def required_text(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("must not be blank")
        return value



    @field_validator("tests")
    @classmethod
    def clean_tests(cls, values: List[str]) -> List[str]:
        seen = set()
        result: List[str] = []
        for raw in values:
            name = raw.strip()
            if name and name.lower() not in seen:
                seen.add(name.lower())
                result.append(name)
        return result



    @field_validator("attendant_name", "attendant_relation", "attendant_phone")
    @classmethod
    def blank_attendant_to_none(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        value = value.strip()
        return value or None



    @field_validator("attendant_phone")
    @classmethod
    def attendant_phone_digits(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        digits = sum(1 for ch in value if ch.isdigit())
        if digits < 7:
            raise ValueError("attendant phone must have at least 7 digits")
        return value




class BillRemovalInput(BaseModel):
    model_config = ConfigDict(extra="forbid")



    reason: str = Field(..., min_length=1, max_length=255)



    @field_validator("reason")
    @classmethod
    def reason_required(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("A reason is required to remove a line from the bill.")
        return value




class PaymentLineInput(BaseModel):
    model_config = ConfigDict(extra="forbid")



    method: str = Field(..., min_length=1, max_length=10)
    amount: float = Field(..., gt=0, le=10000000)
    reference: Optional[str] = Field(default=None, max_length=100)



    @field_validator("method")
    @classmethod
    def method_known(cls, value: str) -> str:
        value = value.strip().upper()
        if value not in PAYMENT_METHODS:
            raise ValueError("Payment method must be CASH, CARD or UPI.")
        return value



    @field_validator("amount")
    @classmethod
    def amount_to_paise(cls, value: float) -> float:
        return round(value, 2)



    @field_validator("reference")
    @classmethod
    def reference_clean(cls, value: Optional[str]) -> Optional[str]:
        return _text(value) or None



    @model_validator(mode="after")
    def reference_for_card_or_upi(self):
        if self.method in REFERENCE_METHODS and not self.reference:
            raise ValueError(f"{self.method} payments need a reference (transaction or UPI id).")
        return self




class SettleInput(BaseModel):
    """
    Payment lines for the full balance.
    - Balance above zero: lines must add up exactly to the balance due.
    - Deposit covers the bill: no lines. A CASH refund line is written for the difference.
    """
    model_config = ConfigDict(extra="forbid")



    payments: List[PaymentLineInput] = Field(default_factory=list)




# ---------------------------------------------------------
# 1. Hospital Operations Statistics & Live KPIs
# ---------------------------------------------------------
@router.get("/stats")
@router.get("/kpis")
async def get_hospital_kpi_stats(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(STAFF_ROLES)),
):
    """
    Returns aggregated hospital operations metrics for the Reception & Admin Dashboards.
    """
    try:
        token_count_res = await db.execute(select(func.count(OpdQueue.id)))
        total_intake = token_count_res.scalar() or 0



        fees_res = await db.execute(
            select(func.coalesce(func.sum(FinancialLedger.amount), 0.0)).where(
                func.upper(FinancialLedger.status) == "PAID"
            )
        )
        collected_fees = float(fees_res.scalar() or 0.0)



        doc_count_res = await db.execute(
            select(func.count(User.id)).where(
                func.lower(User.role) == "doctor",
                or_(User.is_on_duty == True, User.is_on_duty == None),
            )
        )
        active_doctors = doc_count_res.scalar() or 0



        beds_res = await db.execute(select(HospitalBed))
        all_beds = beds_res.scalars().all()
        total_beds = len(all_beds)
        occupied_beds = sum(1 for b in all_beds if (b.status or "").upper() == "OCCUPIED")
        vacant_beds = total_beds - occupied_beds



        waiting_res = await db.execute(
            select(func.count(OpdQueue.id)).where(
                func.upper(OpdQueue.status).in_(["WAITING", "IN_CONSULTATION", "DISPATCHED TO ER"])
            )
        )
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
            "status": "Operational",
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
            "status": "Degraded",
        }




# ---------------------------------------------------------
# 2. Doctors On Duty Endpoints
# ---------------------------------------------------------
@router.get("/doctors-on-duty")
@router.get("/doctors")
async def get_doctors_on_duty(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(STAFF_ROLES)),
):
    """
    Returns verified medical doctors available for outpatient consultations.
    """
    query = select(User).where(
        func.lower(User.role) == "doctor",
        or_(User.is_on_duty == True, User.is_on_duty == None),
    ).order_by(User.id.asc())
    result = await db.execute(query)
    doctors = result.scalars().all()



    if not doctors:
        fallback_query = select(User).where(func.lower(User.role) == "doctor")
        res = await db.execute(fallback_query)
        doctors = res.scalars().all()



    return [
        {
            "id": doc.staff_or_mrn_id or f"DOC-{doc.id}",
            "name": doc.full_name or doc.username.capitalize(),
            "department": doc.department or DEFAULT_DEPARTMENT,
            "chamber": getattr(doc, "chamber", "Room 302") or "Room 302",
            "room": getattr(doc, "chamber", "Room 302") or "Room 302",
            "fee": float(getattr(doc, "opd_fee", 50.0) or 50.0),
            "consultationFee": float(getattr(doc, "opd_fee", 50.0) or 50.0),
            "status": "Available" if getattr(doc, "is_on_duty", True) else "Off Duty",
        }
        for doc in doctors
    ]




# ---------------------------------------------------------
# 3. Bed Management
# ---------------------------------------------------------
@router.get("/beds")
@router.get("/hospital-beds")
async def get_hospital_beds(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(STAFF_ROLES)),
):
    """
    Returns all inpatient beds.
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
            "dailyRate": float(bed.daily_rate or 120.0),
        }
        for bed in beds
    ]




@router.post("/beds/release/{bed_id}")
async def release_bed(
    bed_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(DOCTOR_ROLES)),
):
    """
    Discharge. Doctor only. Frees the bed, ends the active admission and stops every
    ACTIVE order on that admission. Stopped orders keep their charge on the bill.
    The ledger deposit is not reversed. The bill stays open until it is settled.
    """
    doctor_name = _text(current_user.full_name, _text(current_user.username, "Doctor"))
    try:
        bed = (
            await db.execute(select(HospitalBed).where(HospitalBed.id == bed_id).with_for_update())
        ).scalar_one_or_none()
        if bed is None:
            raise HTTPException(status_code=404, detail="Bed not found. Nothing was changed.")
        if (bed.status or "").upper() == "VACANT":
            raise HTTPException(status_code=409, detail=f"Bed {bed.bed_number} is already vacant. Nothing was changed.")



        prior_mrn = bed.current_patient_mrn
        bed.status = "VACANT"
        bed.current_patient_mrn = None
        bed.current_patient_name = None



        orders_stopped = 0
        if prior_mrn:
            adm_res = await db.execute(
                select(InpatientAdmission).where(
                    InpatientAdmission.mrn == prior_mrn,
                    InpatientAdmission.is_active == True,  # noqa: E712
                )
            )
            discharged_at = utc_now_naive()
            for adm in adm_res.scalars().all():
                adm.is_active = False
                adm.discharged_at = discharged_at
                adm.recovery_status = "Discharged & Recovered"



                order_res = await db.execute(
                    select(AdmissionOrder).where(
                        AdmissionOrder.admission_id == adm.id,
                        AdmissionOrder.status == "ACTIVE",
                    )
                )
                for row in order_res.scalars().all():
                    row.status = "STOPPED"
                    row.stopped_by = doctor_name
                    row.stopped_at = discharged_at
                    orders_stopped += 1



        response = {
            "success": True,
            "message": f"Bed {bed.bed_number} released and marked VACANT",
            "ordersStopped": orders_stopped,
        }
        await db.commit()
    except HTTPException:
        await db.rollback()
        raise
    except Exception:
        await db.rollback()
        logger.exception("Discharge failed for bed %s", bed_id)
        raise HTTPException(status_code=500, detail="Discharge could not be saved. Nothing was changed. Please try again.")



    return response




# ---------------------------------------------------------
# 4. Admission (one step: admit, consultation, orders, tests, token close)
# ---------------------------------------------------------
@router.post("/admissions/admit", status_code=201)
async def admit_patient(
    payload: AdmitInput,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(DOCTOR_ROLES)),
):
    """
    Doctor only. All or nothing:
    - admits the patient to a VACANT bed and copies the bed's daily rate onto the admission
    - saves the consultation (SOAP, diagnosis, symptoms) linked to the token and the admission
    - saves the orders and the test orders (pending lab reports)
    - saves filled attendant details on the patient profile
    - closes the OPD token



    No payment is taken at admission. Billing is settled at discharge.
    Emergency tokens (DISPATCHED TO ER) can be admitted directly.



    Diagnoses and symptoms are checked before any lock or write.
    Locks the bed, the token and the patient, in that order, so two requests cannot race.
    """
    doctor_name = _text(current_user.full_name, _text(current_user.username, "Doctor"))
    doctor_department = _text(current_user.department, DEFAULT_DEPARTMENT)



    # Pick-only checks. These run before any lock or write, so a failure changes nothing.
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



    try:
        bed = (
            await db.execute(
                select(HospitalBed).where(HospitalBed.id == payload.bed_id).with_for_update()
            )
        ).scalar_one_or_none()
        if bed is None:
            raise HTTPException(status_code=404, detail="The bed was not found. Nothing was saved.")
        if (bed.status or "").upper() != "VACANT":
            occupant = bed.current_patient_name or bed.current_patient_mrn or "another patient"
            raise HTTPException(
                status_code=409,
                detail=f"Bed {bed.bed_number} is already occupied by {occupant}. Nothing was saved.",
            )



        token = (
            await db.execute(
                select(OpdQueue).where(OpdQueue.id == payload.token_id).with_for_update()
            )
        ).scalar_one_or_none()
        if token is None:
            raise HTTPException(status_code=404, detail="The OPD token was not found. Nothing was saved.")
        if _text(token.mrn) != payload.patient_mrn:
            raise HTTPException(
                status_code=409,
                detail="This token belongs to a different patient. Nothing was saved.",
            )
        if (token.status or "").upper() not in OPEN_TOKEN_STATUSES:
            raise HTTPException(
                status_code=409,
                detail=f"Token {token.token_number} is {token.status} and cannot be admitted. Nothing was saved.",
            )



        patient = (
            await db.execute(
                select(PatientProfile).where(PatientProfile.mrn == payload.patient_mrn).with_for_update()
            )
        ).scalar_one_or_none()
        if patient is None:
            raise HTTPException(status_code=404, detail="The patient was not found. Nothing was saved.")



        active_res = await db.execute(
            select(InpatientAdmission).where(
                InpatientAdmission.mrn == patient.mrn,
                InpatientAdmission.is_active == True,  # noqa: E712
            )
        )
        existing_admission = active_res.scalars().first()
        if existing_admission is not None:
            raise HTTPException(
                status_code=409,
                detail=f"{patient.full_name} is already admitted in bed {existing_admission.bed_number}. Nothing was saved.",
            )



        existing_encounter = (
            await db.execute(select(ClinicalEncounter.id).where(ClinicalEncounter.opd_token_id == token.id))
        ).first()
        if existing_encounter is not None:
            raise HTTPException(
                status_code=409,
                detail=f"Token {token.token_number} already has a consultation saved. Nothing was saved.",
            )



        now = utc_now_naive()
        admission_id = _new_id("ADM", 8)
        patient_name = patient.full_name
        patient_mrn = patient.mrn



        # Price and validate every order before anything is written.
        order_inputs: List[OrderInput] = list(payload.orders)
        order_inputs += [OrderInput(order_type="TEST", item_name=name) for name in payload.tests]



        new_orders: List[AdmissionOrder] = []
        new_labs: List[LabReport] = []
        for order in order_inputs:
            order_type, item_name, route = _normalise_order(order)
            price = await _find_price(db, order_type, item_name)
            row = _build_order_row(
                price, order, order_type, route, admission_id, patient_mrn, doctor_name, now
            )
            if order_type == "TEST":
                lab = _pending_lab(admission_id, patient_mrn, patient_name, price.item_name)
                new_labs.append(lab)
                row.lab_report_id = lab.id
            new_orders.append(row)



        # Writes.
        bed.status = "OCCUPIED"
        bed.current_patient_mrn = patient_mrn
        bed.current_patient_name = patient_name



        _apply_attendant(patient, payload)



        admission = InpatientAdmission(
            id=admission_id,
            mrn=patient_mrn,
            bed_id=bed.id,
            opd_token_id=token.id,
            ward=bed.ward_name,
            bed_number=bed.bed_number,
            attending_physician=doctor_name,
            admitted_at=now,
            discharged_at=None,
            recovery_status="Active Inpatient Telemetry",
            diagnosis=primary_value,
            is_active=True,
            bed_daily_rate=float(bed.daily_rate or 0.0),
        )
        db.add(admission)
        await db.flush()  # the admission row must exist before rows that reference it



        encounter = ClinicalEncounter(
            mrn=patient_mrn,
            last_doctor_name=doctor_name,
            specialty=doctor_department,
            visit_date=date.today().isoformat(),
            facility=DEFAULT_FACILITY,
            visit_source="HOSPITAL",
            opd_token_id=token.id,
            admission_id=admission_id,
            vitals={},
            subjective=payload.subjective,
            objective=payload.objective,
            assessment=payload.assessment,
            plan=payload.plan,
            primary_diagnosis=primary_value,
            secondary_diagnosis=secondary_value,
            symptoms=symptom_values,
            clinical_remarks=_text(payload.clinical_remarks),
            prescriptions=[],  # medicines and injections live in admission_orders
        )
        db.add(encounter)



        for lab in new_labs:
            db.add(lab)
        await db.flush()  # labs must exist before the orders that point at them



        for row in new_orders:
            db.add(row)



        token.status = "COMPLETED"



        await db.flush()  # assigns encounter.id before the response is built



        response = {
            "success": True,
            "message": f"{patient_name} admitted to {bed.bed_number} ({bed.ward_name}). Token {token.token_number} closed.",
            "admission": _admission_out(admission),
            "bed": {
                "id": bed.id,
                "ward": bed.ward_name,
                "bedNumber": bed.bed_number,
                "status": "OCCUPIED",
                "assignedPatientMrn": patient_mrn,
                "assignedPatientName": patient_name,
            },
            "token": {
                "id": token.id,
                "tokenNumber": token.token_number,
                "status": "COMPLETED",
            },
            "encounterId": encounter.id,
            "orders": [_order_out(row) for row in new_orders],
            "orderTotal": round(sum(row.total_amount for row in new_orders), 2),
        }
        token_number = token.token_number



        await db.commit()
    except HTTPException:
        await db.rollback()
        raise
    except IntegrityError:
        await db.rollback()
        logger.exception("Admission conflict for %s into %s", payload.patient_mrn, payload.bed_id)
        raise HTTPException(
            status_code=409,
            detail="Another admission or consultation was saved at the same time. Nothing was changed. Please refresh and try again.",
        )
    except Exception:
        await db.rollback()
        logger.exception("Admission failed for %s into %s", payload.patient_mrn, payload.bed_id)
        raise HTTPException(
            status_code=500,
            detail="Admission could not be saved. Nothing was changed. Please try again.",
        )



    try:
        await ws_manager.broadcast(
            "queue",
            {
                "event": "ADMITTED",
                "data": {"tokenNumber": token_number, "mrn": payload.patient_mrn},
            },
        )
    except Exception:
        logger.warning("WebSocket broadcast failed after admission %s", admission_id)



    return response




@router.get("/patients/{mrn}/attendant")
async def get_patient_attendant(
    mrn: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(DOCTOR_ROLES)),
):
    """
    Attendant details saved at intake. Doctor only. Used to show and correct them in the admit popup.
    """
    profile = (
        await db.execute(select(PatientProfile).where(PatientProfile.mrn == mrn))
    ).scalars().first()
    if profile is None:
        raise HTTPException(status_code=404, detail=f"No patient found for MRN {mrn}.")
    return _attendant_out(profile)




@router.get("/admissions/active")
async def list_active_admissions(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(DOCTOR_ROLES)),
):
    """
    Every active inpatient admission, for the doctor caseload. Doctor only.
    """
    adm_res = await db.execute(
        select(InpatientAdmission)
        .where(InpatientAdmission.is_active == True)  # noqa: E712
        .order_by(InpatientAdmission.admitted_at.desc())
    )
    admissions = adm_res.scalars().all()
    if not admissions:
        return []



    mrns = [adm.mrn for adm in admissions]
    bed_ids = [adm.bed_id for adm in admissions if adm.bed_id]



    patients_res = await db.execute(select(PatientProfile).where(PatientProfile.mrn.in_(mrns)))
    patients = {p.mrn: p for p in patients_res.scalars().all()}



    beds: Dict[str, HospitalBed] = {}
    if bed_ids:
        beds_res = await db.execute(select(HospitalBed).where(HospitalBed.id.in_(bed_ids)))
        beds = {b.id: b for b in beds_res.scalars().all()}



    return [
        {
            "id": adm.id,
            "mrn": adm.mrn,
            "patientName": patients[adm.mrn].full_name if adm.mrn in patients else adm.mrn,
            "bedId": adm.bed_id,
            "bedNumber": adm.bed_number,
            "ward": adm.ward,
            "diagnosis": adm.diagnosis,
            "attendingPhysician": adm.attending_physician,
            "admittedAt": to_utc_iso(adm.admitted_at) if adm.admitted_at else None,
            "recoveryStatus": adm.recovery_status,
            "opdTokenId": adm.opd_token_id,
        }
        for adm in admissions
    ]




@router.get("/admissions/patient/{mrn}")
async def get_patient_admission(
    mrn: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Admission status for a patient. Doctors can read any MRN. A patient can read only their own.
    """
    if not _may_view_admission_status(current_user, mrn):
        raise HTTPException(status_code=403, detail="You can only view your own admission status.")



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
            "admissionId": admission.id,
            "careType": "Inpatient Hospitalization",
            "ward": admission.ward,
            "bed": admission.bed_number,
            "status": "Active Admission",
            "admittedAt": admission.admitted_at.strftime("%b %d, %Y - %I:%M %p") if admission.admitted_at else None,
            "attendingPhysician": admission.attending_physician,
            "diagnosis": admission.diagnosis,
            "recoveryStatus": admission.recovery_status,
        }



    # Fallback text for non-admitted patients. The consultation page reads only isAdmitted and bed.
    return {
        "isAdmitted": False,
        "admissionId": None,
        "careType": "Outpatient",
        "ward": "Ambulatory Care",
        "bed": "None (Bed Released)",
        "status": "Discharged & Recovered",
        "admittedAt": None,
        "attendingPhysician": "Dr. Sarah Jenkins, MD",
        "diagnosis": "Routine Clinical Follow-Up",
        "recoveryStatus": "All Master Beds Released",
    }




@router.get("/admissions/history/{mrn}")
async def get_admission_history(
    mrn: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(DOCTOR_ROLES)),
):
    """
    Past and current admissions for a patient, with their orders. Doctor only.
    """
    adm_res = await db.execute(
        select(InpatientAdmission)
        .where(InpatientAdmission.mrn == mrn)
        .order_by(InpatientAdmission.admitted_at.desc())
    )
    admissions = adm_res.scalars().all()
    if not admissions:
        return []



    ids = [adm.id for adm in admissions]
    orders_res = await db.execute(
        select(AdmissionOrder)
        .where(AdmissionOrder.admission_id.in_(ids))
        .order_by(AdmissionOrder.ordered_at.asc())
    )
    by_admission: Dict[str, List[Dict[str, Any]]] = {}
    for order in orders_res.scalars().all():
        by_admission.setdefault(order.admission_id, []).append(_order_out(order))



    return [
        {**_admission_out(adm), "orders": by_admission.get(adm.id, [])}
        for adm in admissions
    ]




# ---------------------------------------------------------
# 5. Inpatient Orders
# ---------------------------------------------------------
@router.get("/admissions/{admission_id}/orders")
async def list_admission_orders(
    admission_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(DOCTOR_ROLES)),
):
    result = await db.execute(
        select(AdmissionOrder)
        .where(AdmissionOrder.admission_id == admission_id)
        .order_by(AdmissionOrder.ordered_at.asc())
    )
    return [_order_out(row) for row in result.scalars().all()]




@router.post("/admissions/{admission_id}/orders", status_code=201)
async def add_admission_order(
    admission_id: str,
    order: OrderInput,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(DOCTOR_ROLES)),
):
    """
    Adds one medicine, injection, IV fluid or test to an active admission.
    The charge is saved with the order. Test orders also create a pending lab report.
    """
    doctor_name = _text(current_user.full_name, _text(current_user.username, "Doctor"))
    order_type, item_name, route = _normalise_order(order)



    try:
        admission = (
            await db.execute(
                select(InpatientAdmission)
                .where(InpatientAdmission.id == admission_id)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if admission is None:
            raise HTTPException(status_code=404, detail="Admission not found. Nothing was saved.")
        if not admission.is_active:
            raise HTTPException(status_code=409, detail="This admission is closed. Orders cannot be added.")



        patient_name = (
            await db.execute(select(PatientProfile.full_name).where(PatientProfile.mrn == admission.mrn))
        ).scalar_one_or_none() or admission.mrn



        price = await _find_price(db, order_type, item_name)
        row = _build_order_row(
            price, order, order_type, route, admission.id, admission.mrn, doctor_name, utc_now_naive()
        )



        if order_type == "TEST":
            lab = _pending_lab(admission.id, admission.mrn, patient_name, price.item_name)
            db.add(lab)
            await db.flush()
            row.lab_report_id = lab.id



        db.add(row)
        response = {
            "success": True,
            "message": f"{price.item_name} ordered for {patient_name}.",
            "order": _order_out(row),
        }
        await db.commit()
    except HTTPException:
        await db.rollback()
        raise
    except Exception:
        await db.rollback()
        logger.exception("Order failed for admission %s", admission_id)
        raise HTTPException(status_code=500, detail="The order could not be saved. Nothing was changed. Please try again.")



    return response




@router.post("/admissions/orders/{order_id}/stop")
async def stop_admission_order(
    order_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(DOCTOR_ROLES)),
):
    """
    Stops an order. Orders are never deleted. The charge already saved stays on the bill
    unless billing removes the line.
    """
    doctor_name = _text(current_user.full_name, _text(current_user.username, "Doctor"))



    try:
        row = (
            await db.execute(
                select(AdmissionOrder).where(AdmissionOrder.id == order_id).with_for_update()
            )
        ).scalar_one_or_none()
        if row is None:
            raise HTTPException(status_code=404, detail="Order not found. Nothing was changed.")
        if (row.status or "").upper() == "STOPPED":
            raise HTTPException(status_code=409, detail="This order is already stopped.")



        row.status = "STOPPED"
        row.stopped_by = doctor_name
        row.stopped_at = utc_now_naive()



        response = {
            "success": True,
            "message": f"{row.item_name} stopped.",
            "order": _order_out(row),
        }
        await db.commit()
    except HTTPException:
        await db.rollback()
        raise
    except Exception:
        await db.rollback()
        logger.exception("Stop failed for order %s", order_id)
        raise HTTPException(status_code=500, detail="The order could not be stopped. Nothing was changed. Please try again.")



    return response




# ---------------------------------------------------------
# 6. Billing
# ---------------------------------------------------------
@router.get("/admissions/{admission_id}/bill")
async def get_admission_bill(
    admission_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(BILLING_ROLES + DOCTOR_ROLES)),
):
    """
    Itemised bill for an admission.
    - Bed charge is calculated from the admission's copied bed rate.
    - Totals leave out lines removed from the bill.
    - Billing roles see billing fields only (item, quantity, price, amount, status, removal details).
    - Doctors see the full order detail.
    """
    admission = await db.get(InpatientAdmission, admission_id)
    if admission is None:
        raise HTTPException(status_code=404, detail="Admission not found.")



    return await _build_bill(db, admission, show_full_detail=_role(current_user) == "doctor")




@router.post("/admissions/orders/{order_id}/remove-from-bill")
async def remove_order_from_bill(
    order_id: str,
    payload: BillRemovalInput,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(BILLING_ROLES)),
):
    """
    Removes one billable line from the bill. Billing roles only. A reason is required.
    The line stays in the record, marked with who removed it, when, and why.
    The doctor's order status does not change. Refused once the bill is settled.
    """
    actor = _actor_name(current_user, "Billing")



    try:
        order_admission_id = (
            await db.execute(select(AdmissionOrder.admission_id).where(AdmissionOrder.id == order_id))
        ).scalar_one_or_none()
        if order_admission_id is None:
            raise HTTPException(status_code=404, detail="Bill line not found. Nothing was changed.")



        # Lock the admission first, so a removal and a settlement cannot run at the same time.
        admission = (
            await db.execute(
                select(InpatientAdmission)
                .where(InpatientAdmission.id == order_admission_id)
                .with_for_update()
            )
        ).scalar_one_or_none()
        row = (
            await db.execute(
                select(AdmissionOrder).where(AdmissionOrder.id == order_id).with_for_update()
            )
        ).scalar_one_or_none()
        if row is None or admission is None:
            raise HTTPException(status_code=404, detail="Bill line not found. Nothing was changed.")



        if admission.bill_settled_at is not None:
            raise HTTPException(
                status_code=409,
                detail="This bill is already settled. Lines cannot be removed now. Nothing was changed.",
            )
        if row.billing_removed:
            raise HTTPException(
                status_code=409,
                detail=f"'{row.item_name}' is already removed from the bill. Nothing was changed.",
            )



        row.billing_removed = True
        row.billing_removed_by = actor
        row.billing_removed_at = utc_now_naive()
        row.billing_removed_reason = payload.reason



        response = {
            "success": True,
            "message": f"'{row.item_name}' removed from the bill.",
            "line": _bill_line_out(row),
        }
        await db.commit()
    except HTTPException:
        await db.rollback()
        raise
    except Exception:
        await db.rollback()
        logger.exception("Remove from bill failed for order %s", order_id)
        raise HTTPException(
            status_code=500,
            detail="The line could not be removed from the bill. Nothing was changed. Please try again.",
        )



    return response




@router.post("/admissions/{admission_id}/settle")
async def settle_admission_bill(
    admission_id: str,
    payload: SettleInput,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(BILLING_ROLES)),
):
    """
    Settles the full balance of a discharged admission. Once only. Billing roles only.
    - Balance above zero: payment lines must add up exactly to the balance due.
    - Deposit covers the bill: no payment lines. One CASH refund line is written for the difference.
    Every payment line is saved to the financial ledger. Nothing is saved if a check fails.
    """
    actor = _actor_name(current_user, "Billing")



    try:
        admission = (
            await db.execute(
                select(InpatientAdmission)
                .where(InpatientAdmission.id == admission_id)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if admission is None:
            raise HTTPException(status_code=404, detail="Admission not found. Nothing was saved.")
        if admission.bill_settled_at is not None:
            raise HTTPException(status_code=409, detail="This bill is already settled. Nothing was saved.")
        if admission.is_active:
            raise HTTPException(
                status_code=409,
                detail="The patient is still admitted. The bill can be settled after discharge. Nothing was saved.",
            )



        bill = await _build_bill(db, admission, show_full_detail=False)
        balance_cents = _cents(bill["balanceDue"])
        payment_cents = sum(_cents(line.amount) for line in payload.payments)



        patient_name = (
            await db.execute(select(PatientProfile.full_name).where(PatientProfile.mrn == admission.mrn))
        ).scalar_one_or_none() or admission.mrn



        now = utc_now_naive()
        entries: List[FinancialLedger] = []



        if balance_cents > 0:
            if not payload.payments:
                raise HTTPException(
                    status_code=422,
                    detail=f"The balance due is ₹{balance_cents / 100:.2f}. Add payment lines that add up to it. Nothing was saved.",
                )
            if payment_cents != balance_cents:
                raise HTTPException(
                    status_code=422,
                    detail=(
                        f"The payment lines add up to ₹{payment_cents / 100:.2f}, "
                        f"but the balance due is ₹{balance_cents / 100:.2f}. Nothing was saved."
                    ),
                )
            for line in payload.payments:
                entries.append(
                    FinancialLedger(
                        id=_new_id("LED", 8),
                        mrn=admission.mrn,
                        admission_id=admission.id,
                        patient_name=patient_name,
                        transaction_type=BILL_SETTLEMENT_LABEL,
                        amount=_money(line.amount),
                        payment_method=line.method,
                        reference=line.reference if line.method in REFERENCE_METHODS else None,
                        status="PAID",
                        created_at=now,
                    )
                )
        else:
            if payload.payments:
                raise HTTPException(
                    status_code=422,
                    detail="The deposit covers the bill, so no payment is taken. Remove the payment lines and try again. Nothing was saved.",
                )
            if balance_cents < 0:
                entries.append(
                    FinancialLedger(
                        id=_new_id("LED", 8),
                        mrn=admission.mrn,
                        admission_id=admission.id,
                        patient_name=patient_name,
                        transaction_type=DEPOSIT_REFUND_LABEL,
                        amount=_money(balance_cents / 100),  # negative
                        payment_method="CASH",
                        reference=None,
                        status="PAID",
                        created_at=now,
                    )
                )



        for entry in entries:
            db.add(entry)



        admission.bill_settled_at = now
        admission.bill_settled_by = actor



        await db.flush()  # the new ledger rows and the settlement marker are visible to the bill rebuild
        new_bill = await _build_bill(db, admission, show_full_detail=False)



        refund_amount = _money(max(0.0, -(balance_cents / 100)))
        if balance_cents > 0:
            message = f"Bill settled. ₹{balance_cents / 100:.2f} received."
        elif balance_cents < 0:
            message = f"Bill settled. Deposit refund of ₹{refund_amount:.2f} recorded."
        else:
            message = "Bill settled. The deposit covered the bill."



        response = {
            "success": True,
            "message": message,
            "refundAmount": refund_amount,
            "ledgerEntries": [
                {
                    "id": entry.id,
                    "transactionType": entry.transaction_type,
                    "amount": float(entry.amount),
                    "paymentMethod": entry.payment_method,
                    "reference": entry.reference,
                }
                for entry in entries
            ],
            "bill": new_bill,
        }
        await db.commit()
    except HTTPException:
        await db.rollback()
        raise
    except Exception:
        await db.rollback()
        logger.exception("Settlement failed for admission %s", admission_id)
        raise HTTPException(
            status_code=500,
            detail="The bill could not be settled. Nothing was saved. Please try again.",
        )



    return response




@router.get("/price-list")
async def list_price_items(
    item_type: Optional[str] = Query(default=None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(STAFF_ROLES)),
):
    query = (
        select(PriceItem)
        .where(PriceItem.is_active == True)  # noqa: E712
        .order_by(PriceItem.item_type.asc(), PriceItem.item_name.asc())
    )
    if item_type and item_type.strip():
        query = query.where(PriceItem.item_type == item_type.strip().upper())
    result = await db.execute(query)
    return [
        {
            "id": p.id,
            "itemType": p.item_type,
            "itemName": p.item_name,
            "unit": p.unit,
            "unitPrice": float(p.unit_price),
        }
        for p in result.scalars().all()
    ]




# ---------------------------------------------------------
# 7. OPD Tokens List
# ---------------------------------------------------------
@router.get("/opd-tokens")
async def get_opd_tokens(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(STAFF_ROLES)),
):
    """
    All OPD queue tokens, newest first.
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
            "estimatedTime": t.estimated_time,
        }
        for t in tokens
    ]




# ---------------------------------------------------------
# 8. Financial Ledger
# ---------------------------------------------------------
@router.get("/financial-ledger")
async def get_financial_ledger(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(BILLING_ROLES)),
):
    """
    Hospital income transactions. Billing roles only. Doctor is excluded.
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
            "reference": entry.reference,
            "status": entry.status,
            "createdAt": entry.created_at.isoformat() if entry.created_at else None,
        }
        for entry in entries
    ]