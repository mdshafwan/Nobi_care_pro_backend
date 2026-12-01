import logging
import math
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any, Dict, List, Optional, Tuple
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from app.core.database import get_db
from app.core.security import get_current_user, require_roles
from app.core.websocket import ws_manager
from app.models.advance import AdmissionAdvance, AdmissionAdvanceSetting
from app.models.custom_billing import CustomBillingItem
from app.models.domain import (
    AdmissionOrder,
    AuditLog,
    ClinicalEncounter,
    FinancialLedger,
    HospitalBed,
    InpatientAdmission,
    LabReport,
    OpdQueue,
    PatientProfile,
    PaymentMethodMaster,
    PaymentTypeMaster,
    PriceItem,
    User,
    utc_now_naive,
)
from app.models.opd_billing import OpdOrder, OpdVisitBill
from app.routers.clinical import resolve_diagnosis, resolve_symptoms

logger = logging.getLogger("nobicare.ops")

router = APIRouter(prefix="/api/ops", tags=["Hospital Operations"])

# Ledger transaction types. Refund rows are negative amounts.
ADMISSION_DEPOSIT_LABEL = "Admission Deposit"
DEPOSIT_REFUND_LABEL = "Deposit Refund"
BILL_SETTLEMENT_LABEL = "Bill Settlement"
RETURN_REFUND_LABEL = "Return Refund"

# Display label for the consultation fee line on a bill.
OPD_FEE_BILL_LABEL = "OPD consultation fee"
# Legacy label. Older rows of this type were written at token approval. Billing ignores them.
OPD_FEE_LABEL = "OPD Consultation Fee"

# Admission advance. One settings row holds the amount. One row per admission holds the advance due.
ADVANCE_SETTING_ID = "DEFAULT"
ADVANCE_DUE = "DUE"
ADVANCE_PAID = "PAID"
# The bill was closed before the advance was full. The full bill was collected at discharge.
ADVANCE_SETTLED = "SETTLED"

DEFAULT_FACILITY = "Nobi Care Pro Main Campus"
DEFAULT_DEPARTMENT = "Internal Medicine & Cardiology"

# Order types a doctor can add. CUSTOM is not in this list, so doctors cannot add it.
ORDER_TYPES = {"MEDICINE", "INJECTION", "IV_FLUID", "TEST"}
# Custom billing lines. Added only by reception, from the System Masters custom list.
CUSTOM_ORDER_TYPE = "CUSTOM"
INJECTION_ROUTES = {"IV", "IM", "SC"}

# Lines that can be returned after money is taken. Tests cannot, once any payment exists on the bill.
RETURNABLE_ORDER_TYPES = {"MEDICINE", "INJECTION", "IV_FLUID", CUSTOM_ORDER_TYPE}

# Refund rows always go out as CASH. This is fixed, not read from the masters.
REFUND_METHOD_CODE = "CASH"

# Payment lines shown in the payment record on a bill.
PAYMENT_LINE_TYPES = (
    BILL_SETTLEMENT_LABEL,
    DEPOSIT_REFUND_LABEL,
    RETURN_REFUND_LABEL,
    ADMISSION_DEPOSIT_LABEL,
)

# Emergency tokens (DISPATCHED TO ER) can be admitted directly by the doctor.
OPEN_TOKEN_STATUSES = {"WAITING", "IN_CONSULTATION", "DISPATCHED TO ER"}

# Role lists. Admin keeps the dashboard, the advance amount and the financial ledger.
# Admin does not touch bills.
DOCTOR_ROLES = ["doctor"]
BILLING_ROLES = ["receptionist"]
STAFF_ROLES = ["doctor", "admin", "receptionist"]
CLINICAL_STAFF_ROLES = ["doctor", "receptionist"]
ADVANCE_READ_ROLES = ["receptionist", "admin"]
ADVANCE_WRITE_ROLES = ["admin"]
LEDGER_ROLES = ["admin"]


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


def _value_or(value: Any, default: float) -> float:
    """Returns the saved value, including a real 0. The default is used only when the value is missing."""
    return float(default) if value is None else float(value)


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


def _build_opd_order_row(
    price: PriceItem,
    order: "OrderInput",
    order_type: str,
    route: Optional[str],
    token_id: str,
    mrn: str,
    ordered_by: str,
    now: datetime,
) -> OpdOrder:
    is_test = order_type == "TEST"
    return OpdOrder(
        id=_new_id("OPO", 8),
        opd_token_id=token_id,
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
        ordered_by=ordered_by,
        ordered_at=now,
        billing_removed=False,
    )


def _build_custom_admission_row(
    item: CustomBillingItem,
    price: float,
    admission_id: str,
    mrn: str,
    ordered_by: str,
    now: datetime,
) -> AdmissionOrder:
    """A custom billing line on an admission bill. Quantity is always 1. The name is copied from the list."""
    return AdmissionOrder(
        id=_new_id("ORD", 8),
        admission_id=admission_id,
        mrn=mrn,
        order_type=CUSTOM_ORDER_TYPE,
        item_name=item.item_name,
        dose=None,
        route=None,
        frequency=None,
        duration_days=None,
        instructions=None,
        quantity=1,
        unit_price=price,
        total_amount=price,
        status="ACTIVE",
        ordered_by=ordered_by,
        ordered_at=now,
        billing_removed=False,
    )


def _build_custom_opd_row(
    item: CustomBillingItem,
    price: float,
    token_id: str,
    mrn: str,
    ordered_by: str,
    now: datetime,
) -> OpdOrder:
    """A custom billing line on an OPD visit bill. Quantity is always 1. The name is copied from the list."""
    return OpdOrder(
        id=_new_id("OPO", 8),
        opd_token_id=token_id,
        mrn=mrn,
        order_type=CUSTOM_ORDER_TYPE,
        item_name=item.item_name,
        dose=None,
        route=None,
        frequency=None,
        duration_days=None,
        instructions=None,
        quantity=1,
        unit_price=price,
        total_amount=price,
        ordered_by=ordered_by,
        ordered_at=now,
        billing_removed=False,
    )


async def _custom_item_for_bill(db: AsyncSession, item_id: int) -> CustomBillingItem:
    """The custom list entry the receptionist picked. It must exist and be turned on."""
    item = await db.get(CustomBillingItem, item_id)
    if item is None:
        raise HTTPException(
            status_code=404,
            detail="This custom billing item was not found. Nothing was saved.",
        )
    if not item.is_active:
        raise HTTPException(
            status_code=422,
            detail=f"'{item.item_name}' is turned off in System Masters. Nothing was saved.",
        )
    return item


def _pending_lab(admission_id: Optional[str], mrn: str, patient_name: str, test_name: str) -> LabReport:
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


async def _token_orders(db: AsyncSession, token_id: str) -> List[OpdOrder]:
    res = await db.execute(
        select(OpdOrder)
        .where(OpdOrder.opd_token_id == token_id)
        .order_by(OpdOrder.ordered_at.asc())
    )
    return list(res.scalars().all())


async def _admission_for_token(db: AsyncSession, token_id: str) -> Optional[InpatientAdmission]:
    """The admission that closed this OPD token, if the visit became an admission."""
    res = await db.execute(
        select(InpatientAdmission)
        .where(InpatientAdmission.opd_token_id == token_id)
        .order_by(InpatientAdmission.admitted_at.desc())
    )
    return res.scalars().first()


async def _patient_name(db: AsyncSession, mrn: str) -> str:
    return (
        await db.execute(select(PatientProfile.full_name).where(PatientProfile.mrn == mrn))
    ).scalar_one_or_none() or mrn


async def _token_has_payment(db: AsyncSession, token_id: str) -> bool:
    """True when any bill payment exists on this OPD token."""
    res = await db.execute(
        select(FinancialLedger.id)
        .where(
            FinancialLedger.opd_token_id == token_id,
            FinancialLedger.transaction_type == BILL_SETTLEMENT_LABEL,
            FinancialLedger.status == "PAID",
        )
        .limit(1)
    )
    return res.first() is not None


def _sum_amount(rows: List[Any]) -> float:
    return _money(sum(float(r.total_amount or 0.0) for r in rows))


def _paid_sum(ledger_rows: List[FinancialLedger], transaction_type: str) -> float:
    """Sum of PAID rows of one transaction type. Refund rows are negative."""
    total = 0.0
    for entry in ledger_rows:
        if (entry.status or "").upper() != "PAID":
            continue
        if entry.transaction_type == transaction_type:
            total += float(entry.amount or 0.0)
    return _money(total)


def _has_money_in(ledger_rows: List[FinancialLedger], transaction_types: Tuple[str, ...]) -> bool:
    """True when at least one PAID row of these types exists. Locks tests and prices after the first payment."""
    return any(
        (entry.status or "").upper() == "PAID" and entry.transaction_type in transaction_types
        for entry in ledger_rows
    )


def _ledger_row(
    *,
    mrn: str,
    admission_id: Optional[str],
    opd_token_id: Optional[str],
    patient_name: str,
    transaction_type: str,
    amount: float,
    payment_method: str,
    payment_type: Optional[str],
    reference: Optional[str],
    recorded_by: str,
    now: datetime,
) -> FinancialLedger:
    """One ledger row. Money in is positive. Refunds are negative."""
    return FinancialLedger(
        id=_new_id("LED", 8),
        mrn=mrn,
        admission_id=admission_id,
        opd_token_id=opd_token_id,
        patient_name=patient_name,
        transaction_type=transaction_type,
        amount=_money(amount),
        payment_method=payment_method,
        payment_type=payment_type,
        reference=reference,
        status="PAID",
        recorded_by=recorded_by,
        created_at=now,
    )


def _ledger_entries_out(entries: List[FinancialLedger]) -> List[Dict[str, Any]]:
    return [
        {
            "id": entry.id,
            "transactionType": entry.transaction_type,
            "amount": float(entry.amount),
            "paymentMethod": entry.payment_method,
            "paymentType": entry.payment_type,
            "reference": entry.reference,
            "recordedBy": entry.recorded_by,
        }
        for entry in entries
    ]


def _refund_for_removal(bill_before: Dict[str, Any], line_total: float) -> float:
    """
    Refund when a line comes off a bill that already has money in.
    Refund = paid so far minus the new bill total, if above zero. Returns rupees.
    """
    paid_cents = _cents(bill_before["paidSoFar"])
    new_total_cents = _cents(bill_before["billTotal"]) - _cents(line_total)
    return max(0, paid_cents - new_total_cents) / 100


def _close_opd_visit(db: AsyncSession, token: OpdQueue, actor: str, now: datetime) -> None:
    db.add(OpdVisitBill(opd_token_id=token.id, settled_at=now, settled_by=actor))


async def _close_admission(
    db: AsyncSession,
    admission: InpatientAdmission,
    actor: str,
    now: datetime,
    patient_name: str,
) -> List[FinancialLedger]:
    """
    Closes a discharged admission bill. If the deposit covers more than the bill,
    the difference is refunded as a CASH Deposit Refund row. An advance still due is closed as SETTLED.
    """
    bill = await build_admission_bill(db, admission, show_full_detail=False)
    balance_cents = _cents(bill["balanceDue"])
    entries: List[FinancialLedger] = []
    if balance_cents < 0:
        entries.append(
            _ledger_row(
                mrn=admission.mrn,
                admission_id=admission.id,
                opd_token_id=None,
                patient_name=patient_name,
                transaction_type=DEPOSIT_REFUND_LABEL,
                amount=balance_cents / 100,  # negative
                payment_method=REFUND_METHOD_CODE,
                payment_type=None,
                reference=None,
                recorded_by=actor,
                now=now,
            )
        )
    for entry in entries:
        db.add(entry)
    admission.bill_settled_at = now
    admission.bill_settled_by = actor
    advance = await db.get(AdmissionAdvance, admission.id)
    if advance is not None and (advance.status or "").upper() == ADVANCE_DUE:
        advance.status = ADVANCE_SETTLED
        advance.closed_at = now
        advance.closed_by = actor
    return entries


def _order_out(row: AdmissionOrder) -> Dict[str, Any]:
    """Full order detail. Doctor only."""
    return {
        "id": row.id,
        "source": "ADMISSION",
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
        "source": "ADMISSION",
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


def _opd_order_out(row: OpdOrder) -> Dict[str, Any]:
    """Full OPD order detail. Doctor only."""
    return {
        "id": row.id,
        "source": "OPD",
        "tokenId": row.opd_token_id,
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
        "orderedBy": row.ordered_by,
        "orderedAt": to_utc_iso(row.ordered_at) if row.ordered_at else None,
        "labReportId": row.lab_report_id,
        "billingRemoved": bool(row.billing_removed),
        "billingRemovedBy": row.billing_removed_by,
        "billingRemovedAt": to_utc_iso(row.billing_removed_at) if row.billing_removed_at else None,
        "billingRemovedReason": row.billing_removed_reason,
    }


def _opd_bill_line_out(row: OpdOrder) -> Dict[str, Any]:
    """Billing fields only, for an OPD order line."""
    return {
        "id": row.id,
        "source": "OPD",
        "orderType": row.order_type,
        "itemName": row.item_name,
        "quantity": row.quantity,
        "unitPrice": float(row.unit_price or 0.0),
        "totalAmount": float(row.total_amount or 0.0),
        "status": "ACTIVE",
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


def _advance_setting_out(row: Optional[AdmissionAdvanceSetting]) -> Dict[str, Any]:
    if row is None:
        return {"amount": 0.0, "updatedAt": None, "updatedBy": None}
    return {
        "amount": _money(row.amount or 0.0),
        "updatedAt": to_utc_iso(row.updated_at) if row.updated_at else None,
        "updatedBy": row.updated_by,
    }


def _apply_attendant(patient: PatientProfile, payload: "AdmitInput") -> None:
    """A filled attendant value updates the profile. A blank one keeps the existing value."""
    if payload.attendant_name is not None:
        patient.attendant_name = payload.attendant_name
    if payload.attendant_relation is not None:
        patient.attendant_relation = payload.attendant_relation
    if payload.attendant_phone is not None:
        patient.attendant_phone = payload.attendant_phone


def _admission_ledger_totals(ledger_rows: List[FinancialLedger]) -> Tuple[float, float, float]:
    """
    Returns (deposit held net of refunds, deposit refunds paid out, money received net of returns).
    Return refunds are negative rows, so they reduce the money received.
    """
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
        elif entry.transaction_type in (BILL_SETTLEMENT_LABEL, RETURN_REFUND_LABEL):
            settlements += amount
    return _money(deposit_net), _money(refunds), _money(settlements)


def _payment_lines_out(ledger_rows: List[FinancialLedger]) -> List[Dict[str, Any]]:
    """
    Every PAID payment row on a bill, oldest first: advance, settlement, deposit refund and return refund.
    Shows the method, the type label copy, the reference and who took it.
    """
    ordered = sorted(ledger_rows, key=lambda e: (e.created_at or datetime.min, e.id or ""))
    lines: List[Dict[str, Any]] = []
    for entry in ordered:
        if (entry.status or "").upper() != "PAID":
            continue
        if entry.transaction_type not in PAYMENT_LINE_TYPES:
            continue
        lines.append({
            "id": entry.id,
            "transactionType": entry.transaction_type,
            "amount": _money(entry.amount or 0.0),
            "paymentMethod": entry.payment_method,
            "paymentType": entry.payment_type,
            "reference": entry.reference,
            "recordedBy": entry.recorded_by,
            "createdAt": to_utc_iso(entry.created_at) if entry.created_at else None,
        })
    return lines


async def build_admission_bill(db: AsyncSession, admission: InpatientAdmission, show_full_detail: bool) -> Dict[str, Any]:
    """
    Bill for one admission. Used by the bill view, by payments, by returns, by custom lines and by closing.
    Lines: OPD orders from the token this admission closed, then admission orders.
    Charges: the OPD consultation fee, OPD and admission orders (minus removed lines),
    and the bed charge calculated up to discharge (or up to now while active).
    Money in: the advance and deposit (net of refunds), bill payments, minus return refunds.
    Doctor view hides custom billing lines. Their charges still count in the totals.
    """
    adm_res = await db.execute(
        select(AdmissionOrder)
        .where(AdmissionOrder.admission_id == admission.id)
        .order_by(AdmissionOrder.ordered_at.asc())
    )
    adm_orders = list(adm_res.scalars().all())

    opd_orders: List[OpdOrder] = []
    token: Optional[OpdQueue] = None
    if admission.opd_token_id:
        opd_orders = await _token_orders(db, admission.opd_token_id)
        token = await db.get(OpdQueue, admission.opd_token_id)

    ledger_res = await db.execute(
        select(FinancialLedger).where(FinancialLedger.admission_id == admission.id)
    )
    ledger_rows = list(ledger_res.scalars().all())

    deposit_net, refunds, settlements = _admission_ledger_totals(ledger_rows)
    return_refunds = _money(-_paid_sum(ledger_rows, RETURN_REFUND_LABEL))
    payments = _payment_lines_out(ledger_rows)
    has_payments = _has_money_in(ledger_rows, (ADMISSION_DEPOSIT_LABEL, BILL_SETTLEMENT_LABEL))
    is_settled = admission.bill_settled_at is not None

    fee = _money(float(token.fee or 0.0)) if token is not None else 0.0

    adm_billed = [o for o in adm_orders if not o.billing_removed]
    adm_removed = [o for o in adm_orders if o.billing_removed]
    opd_billed = [o for o in opd_orders if not o.billing_removed]
    opd_removed = [o for o in opd_orders if o.billing_removed]

    orders_total = _sum_amount(adm_billed + opd_billed)
    removed_total = _sum_amount(adm_removed + opd_removed)
    active_total = _sum_amount(
        [o for o in adm_billed if (o.status or "").upper() == "ACTIVE"] + opd_billed
    )
    stopped_total = _money(orders_total - active_total)

    end_at = admission.discharged_at or utc_now_naive()
    bed_days = _bed_days(admission.admitted_at, end_at)
    bed_rate = float(admission.bed_daily_rate or 0.0)
    bed_charge = _money(bed_days * bed_rate)

    bill_total = _money(orders_total + bed_charge + fee)
    balance = _money(bill_total - deposit_net - settlements)
    paid_so_far = _money(deposit_net + settlements)

    advance_row = await db.get(AdmissionAdvance, admission.id)
    advance_out: Optional[Dict[str, Any]] = None
    advance_due = 0.0
    if advance_row is not None:
        target = _money(advance_row.amount or 0.0)
        advance_paid = _paid_sum(ledger_rows, ADMISSION_DEPOSIT_LABEL)
        if (advance_row.status or "").upper() == ADVANCE_DUE and not is_settled:
            advance_due = _money(max(0, _cents(target) - _cents(advance_paid)) / 100)
        advance_out = {
            "amount": target,
            "paid": advance_paid,
            "stillDue": advance_due,
            "status": advance_row.status,
            "createdAt": to_utc_iso(advance_row.created_at) if advance_row.created_at else None,
            "closedAt": to_utc_iso(advance_row.closed_at) if advance_row.closed_at else None,
            "closedBy": advance_row.closed_by,
        }

    is_discharged = not admission.is_active
    can_settle = is_discharged and not is_settled
    can_close = can_settle and _cents(balance) <= 0

    lines: List[Dict[str, Any]] = []
    for o in opd_orders:
        if show_full_detail and o.order_type == CUSTOM_ORDER_TYPE:
            continue
        lines.append(_opd_order_out(o) if show_full_detail else _opd_bill_line_out(o))
    for o in adm_orders:
        if show_full_detail and o.order_type == CUSTOM_ORDER_TYPE:
            continue
        lines.append(_order_out(o) if show_full_detail else _bill_line_out(o))

    opd_fee_out: Optional[Dict[str, Any]] = None
    if token is not None:
        opd_fee_out = {
            "tokenId": token.id,
            "tokenNumber": token.token_number,
            "label": OPD_FEE_BILL_LABEL,
            "amount": fee,
            "status": "COLLECTED" if is_settled else "DUE",
        }

    return {
        "billKind": "ADMISSION",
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
        "opdFee": opd_fee_out,
        "billTotal": bill_total,
        "depositPaid": deposit_net,
        "depositRefunded": refunds,
        "settlementPaid": settlements,
        "paidSoFar": paid_so_far,
        "returnRefunds": return_refunds,
        "balanceDue": balance,
        "amountDue": _money(max(0.0, balance)),
        "refundDue": _money(max(0.0, -balance)),
        "advance": advance_out,
        "advanceDue": advance_due,
        "canCollectAdvance": advance_due > 0,
        "isSettled": is_settled,
        "settledAt": to_utc_iso(admission.bill_settled_at) if admission.bill_settled_at else None,
        "settledBy": admission.bill_settled_by,
        "hasPayments": has_payments,
        "canRecordPayment": not is_settled,
        "canSettle": can_settle,
        "canClose": can_close,
        "payments": payments,
        "orders": lines,
    }


async def build_opd_visit_bill(db: AsyncSession, token: OpdQueue, show_full_detail: bool) -> Dict[str, Any]:
    """
    Bill for one OPD visit that did not become an admission.
    Charges: the consultation fee and the OPD orders (minus removed lines).
    Money in: bill payments, minus any return refunds.
    Doctor view hides custom billing lines. Their charges still count in the totals.
    """
    orders = await _token_orders(db, token.id)
    settled_row = await db.get(OpdVisitBill, token.id)

    ledger_res = await db.execute(
        select(FinancialLedger).where(
            FinancialLedger.opd_token_id == token.id,
            FinancialLedger.transaction_type.in_([BILL_SETTLEMENT_LABEL, RETURN_REFUND_LABEL]),
        )
    )
    ledger_rows = list(ledger_res.scalars().all())

    settlements = _money(
        sum(
            float(e.amount or 0.0)
            for e in ledger_rows
            if (e.status or "").upper() == "PAID"
        )
    )
    return_refunds = _money(-_paid_sum(ledger_rows, RETURN_REFUND_LABEL))
    payments = _payment_lines_out(ledger_rows)
    has_payments = _has_money_in(ledger_rows, (BILL_SETTLEMENT_LABEL,))

    fee = _money(float(token.fee or 0.0))
    billed = [o for o in orders if not o.billing_removed]
    removed = [o for o in orders if o.billing_removed]

    orders_total = _sum_amount(billed)
    removed_total = _sum_amount(removed)
    bill_total = _money(fee + orders_total)
    balance = _money(bill_total - settlements)

    is_settled = settled_row is not None
    can_settle = (not is_settled) and (token.status or "").upper() == "COMPLETED"
    can_close = can_settle and _cents(balance) <= 0

    lines = [
        _opd_order_out(o) if show_full_detail else _opd_bill_line_out(o)
        for o in orders
        if not (show_full_detail and o.order_type == CUSTOM_ORDER_TYPE)
    ]

    return {
        "billKind": "OPD_VISIT",
        "tokenId": token.id,
        "tokenNumber": token.token_number,
        "mrn": token.mrn,
        "patientName": token.patient_name,
        "doctorName": token.doctor_name,
        "department": token.department,
        "tokenStatus": token.status,
        "visitAt": to_utc_iso(token.created_at) if token.created_at else None,
        "fee": fee,
        "ordersTotal": orders_total,
        "removedTotal": removed_total,
        "billTotal": bill_total,
        "settlementPaid": settlements,
        "paidSoFar": settlements,
        "returnRefunds": return_refunds,
        "balanceDue": balance,
        "amountDue": _money(max(0.0, balance)),
        "refundDue": _money(max(0.0, -balance)),
        "isSettled": is_settled,
        "settledAt": to_utc_iso(settled_row.settled_at) if settled_row and settled_row.settled_at else None,
        "settledBy": settled_row.settled_by if settled_row else None,
        "hasPayments": has_payments,
        "canRecordPayment": can_settle,
        "canSettle": can_settle,
        "canClose": can_close,
        "payments": payments,
        "orders": lines,
    }


def _attendant_or_none(profile: Optional[PatientProfile]) -> Optional[Dict[str, Any]]:
    return _attendant_out(profile) if profile else None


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


class CustomItemInput(BaseModel):
    """
    Adds a custom billing line from the System Masters list.
    price is optional. Blank means the list's default price is used.
    """
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    custom_item_id: int = Field(..., ge=1, alias="customItemId")
    price: Optional[float] = Field(default=None, ge=0, le=999999.99)

    @field_validator("price")
    @classmethod
    def price_to_paise(cls, value: Optional[float]) -> Optional[float]:
        return None if value is None else round(value, 2)


class CustomPriceInput(BaseModel):
    """New price for one custom billing line. Only allowed while no payment is on the bill."""
    model_config = ConfigDict(extra="forbid")

    price: float = Field(..., ge=0, le=999999.99)

    @field_validator("price")
    @classmethod
    def price_to_paise(cls, value: float) -> float:
        return round(value, 2)


class PaymentLineInput(BaseModel):
    """
    One payment line. The method code and type are checked against the database masters
    by check_payment_lines(). Nothing about the method list is hardcoded here.
    """
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    method: str = Field(..., min_length=1, max_length=20)
    amount: float = Field(..., gt=0, le=10000000)
    reference: Optional[str] = Field(default=None, max_length=100)
    payment_type_id: Optional[int] = Field(default=None, alias="paymentTypeId")

    @field_validator("method")
    @classmethod
    def method_code_clean(cls, value: str) -> str:
        value = value.strip().upper()
        if not value:
            raise ValueError("Payment method is required.")
        return value

    @field_validator("amount")
    @classmethod
    def amount_to_paise(cls, value: float) -> float:
        rounded = round(value, 2)
        if rounded <= 0:
            raise ValueError("Every payment line needs an amount above zero.")
        return rounded

    @field_validator("reference")
    @classmethod
    def reference_clean(cls, value: Optional[str]) -> Optional[str]:
        return _text(value) or None


class PaymentsInput(BaseModel):
    """
    Payment lines for a bill. Part payments are allowed.
    - Lines can add up to less than the amount still due, never more.
    - An empty list is accepted only when nothing is due, and then closes the bill.
    """
    model_config = ConfigDict(extra="forbid")

    payments: List[PaymentLineInput] = Field(default_factory=list)


class AdvanceSettingInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    amount: float = Field(..., ge=0, le=10000000)

    @field_validator("amount")
    @classmethod
    def amount_to_paise(cls, value: float) -> float:
        return round(value, 2)


# ---------------------------------------------------------
# Payment masters (read from the database)
# ---------------------------------------------------------

@dataclass
class ValidatedPayment:
    method: str
    type_label: Optional[str]
    reference: Optional[str]
    amount: float


async def payment_options_out(db: AsyncSession) -> List[Dict[str, Any]]:
    """
    Active payment methods with their active types, in sort order.
    Used by the billing options route so the billing screen reads the masters, not a hardcoded list.
    """
    methods_res = await db.execute(
        select(PaymentMethodMaster)
        .where(PaymentMethodMaster.is_active == True)  # noqa: E712
        .order_by(PaymentMethodMaster.sort_order.asc(), PaymentMethodMaster.code.asc())
    )
    types_res = await db.execute(
        select(PaymentTypeMaster)
        .where(PaymentTypeMaster.is_active == True)  # noqa: E712
        .order_by(PaymentTypeMaster.sort_order.asc(), PaymentTypeMaster.id.asc())
    )
    types_by_method: Dict[str, List[Dict[str, Any]]] = {}
    for t in types_res.scalars().all():
        types_by_method.setdefault(t.method_code, []).append({"id": t.id, "label": t.label})
    return [
        {
            "code": m.code,
            "label": m.label,
            "requiresReference": bool(m.requires_reference),
            "referenceLabel": m.reference_label,
            "types": types_by_method.get(m.code, []),
        }
        for m in methods_res.scalars().all()
    ]


async def check_payment_lines(db: AsyncSession, lines: List[PaymentLineInput]) -> List[ValidatedPayment]:
    """
    Checks every payment line against the active masters. Runs before any write.
    - The method must be an active payment method.
    - If the method has active types, a type must be chosen and must belong to that method.
    - If the method has no active types, no type may be sent.
    - If the method requires a reference, the reference must be filled.
    Returns the values to store on the ledger: method code, type label (a copy), reference.
    """
    methods_res = await db.execute(
        select(PaymentMethodMaster).where(PaymentMethodMaster.is_active == True)  # noqa: E712
    )
    methods: Dict[str, PaymentMethodMaster] = {m.code: m for m in methods_res.scalars().all()}

    types_res = await db.execute(
        select(PaymentTypeMaster).where(PaymentTypeMaster.is_active == True)  # noqa: E712
    )
    types_by_method: Dict[str, Dict[int, PaymentTypeMaster]] = {}
    for t in types_res.scalars().all():
        types_by_method.setdefault(t.method_code, {})[t.id] = t

    checked: List[ValidatedPayment] = []
    for line in lines:
        method = methods.get(line.method)
        if method is None:
            raise HTTPException(
                status_code=422,
                detail=f"'{line.method}' is not an active payment method. Nothing was saved.",
            )

        method_types = types_by_method.get(method.code, {})
        type_label: Optional[str] = None
        if method_types:
            if line.payment_type_id is None:
                raise HTTPException(
                    status_code=422,
                    detail=f"Choose a type for the {method.label} payment. Nothing was saved.",
                )
            chosen = method_types.get(line.payment_type_id)
            if chosen is None:
                raise HTTPException(
                    status_code=422,
                    detail=f"The {method.label} type chosen is not valid. Nothing was saved.",
                )
            type_label = chosen.label
        elif line.payment_type_id is not None:
            raise HTTPException(
                status_code=422,
                detail=f"{method.label} has no types. Remove the type from this payment. Nothing was saved.",
            )

        reference: Optional[str] = None
        if method.requires_reference:
            if not line.reference:
                label = (method.reference_label or "reference").lower()
                raise HTTPException(
                    status_code=422,
                    detail=f"{method.label} payments need a {label}. Nothing was saved.",
                )
            reference = line.reference

        checked.append(
            ValidatedPayment(
                method=method.code,
                type_label=type_label,
                reference=reference,
                amount=line.amount,
            )
        )
    return checked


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
    Dashboard figures for reception, doctors and admin.
    - collectedConsultFees: money received at the billing desk, net of return refunds.
    - depositsHeld: admission deposits and advances still held (deposits minus refunds). Not income.
    - refundsPaid: deposit refunds and return refunds paid back to patients. Not income.
    Deposits and refunds are never counted as collected fees. Return refunds reduce collected fees.
    """
    try:
        token_count_res = await db.execute(select(func.count(OpdQueue.id)))
        total_intake = token_count_res.scalar() or 0

        ledger_res = await db.execute(
            select(
                FinancialLedger.transaction_type,
                func.coalesce(func.sum(FinancialLedger.amount), 0.0),
            )
            .where(func.upper(FinancialLedger.status) == "PAID")
            .group_by(FinancialLedger.transaction_type)
        )
        ledger_totals = {row[0]: float(row[1] or 0.0) for row in ledger_res.all()}

        settlements_in = ledger_totals.get(BILL_SETTLEMENT_LABEL, 0.0)
        return_refunds_out = ledger_totals.get(RETURN_REFUND_LABEL, 0.0)  # negative rows
        deposits_in = ledger_totals.get(ADMISSION_DEPOSIT_LABEL, 0.0)
        deposit_refunds_out = ledger_totals.get(DEPOSIT_REFUND_LABEL, 0.0)  # negative rows

        collected_fees = _money(settlements_in + return_refunds_out)
        deposits_held = _money(deposits_in + deposit_refunds_out)
        refunds_paid = _money(-(deposit_refunds_out + return_refunds_out))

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
            "depositsHeld": deposits_held,
            "refundsPaid": refunds_paid,
            "totalBeds": total_beds,
            "occupiedBeds": occupied_beds,
            "vacantBeds": vacant_beds,
            "waitingInQueue": waiting_count,
            "status": "Operational",
        }
    except Exception:
        logger.exception("Error computing operations KPIs")
        return {
            "totalIntakeToday": 0,
            "totalPatients": 0,
            "activeDoctorsOnDuty": 1,
            "avgWaitingWindow": "10 Mins",
            "collectedConsultFees": 0.0,
            "totalRevenue": 0.0,
            "depositsHeld": 0.0,
            "refundsPaid": 0.0,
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
    current_user: User = Depends(require_roles(CLINICAL_STAFF_ROLES)),
):
    """
    Returns verified medical doctors available for outpatient consultations.
    A saved fee of 0 stays 0. The default applies only when no fee is saved.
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
            "fee": _value_or(getattr(doc, "opd_fee", None), 50.0),
            "consultationFee": _value_or(getattr(doc, "opd_fee", None), 50.0),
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
    current_user: User = Depends(require_roles(CLINICAL_STAFF_ROLES)),
):
    """
    Returns all inpatient beds. A saved daily rate of 0 stays 0.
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
            "dailyRate": _value_or(bed.daily_rate, 120.0),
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
    ACTIVE clinical order on that admission. Custom billing lines are not clinical orders and are left as they are.
    Stopped orders keep their charge on the bill. The ledger deposit is not reversed.
    The bill stays open until it is closed.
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
                        AdmissionOrder.order_type != CUSTOM_ORDER_TYPE,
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
    - opens the admission advance due at the billing desk, if an advance amount is set
    - closes the OPD token
    The admission is not blocked by the advance. The receptionist takes it at the billing desk.
    The OPD consultation fee and any OPD orders already on the token move to the admission bill
    and are settled at discharge. Emergency tokens (DISPATCHED TO ER) can be admitted directly.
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

        advance_setting = await db.get(AdmissionAdvanceSetting, ADVANCE_SETTING_ID)
        advance_amount = _money(advance_setting.amount or 0.0) if advance_setting is not None else 0.0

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

        if advance_amount > 0:
            db.add(
                AdmissionAdvance(
                    admission_id=admission_id,
                    amount=advance_amount,
                    status=ADVANCE_DUE,
                    created_at=now,
                )
            )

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
            "advanceDue": advance_amount,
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
    Custom billing lines are not shown to doctors.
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
        if order.order_type == CUSTOM_ORDER_TYPE:
            continue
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
    """Admission orders for the doctor. Custom billing lines are not shown."""
    result = await db.execute(
        select(AdmissionOrder)
        .where(
            AdmissionOrder.admission_id == admission_id,
            AdmissionOrder.order_type != CUSTOM_ORDER_TYPE,
        )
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
    unless billing removes the line. Custom billing lines cannot be stopped by the doctor.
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
        if (row.order_type or "").upper() == CUSTOM_ORDER_TYPE:
            raise HTTPException(
                status_code=409,
                detail="Custom billing lines are managed at the billing desk. Nothing was changed.",
            )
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
# 5b. OPD Orders (doctor adds during the OPD consultation)
# ---------------------------------------------------------

@router.get("/opd-tokens/{token_id}/orders")
async def list_opd_orders(
    token_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(DOCTOR_ROLES)),
):
    """All OPD orders on one token, oldest first. Doctor only. Custom billing lines are not shown."""
    rows = await _token_orders(db, token_id)
    return [
        _opd_order_out(row)
        for row in rows
        if (row.order_type or "").upper() != CUSTOM_ORDER_TYPE
    ]


@router.post("/opd-tokens/{token_id}/orders", status_code=201)
async def add_opd_order(
    token_id: str,
    order: OrderInput,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(DOCTOR_ROLES)),
):
    """
    Adds one medicine, injection, IV fluid or test to an OPD visit.
    Allowed while the token is open or completed, as long as the visit is not admitted
    and its bill is not closed. Test orders also create a pending lab report.
    """
    doctor_name = _text(current_user.full_name, _text(current_user.username, "Doctor"))
    order_type, item_name, route = _normalise_order(order)

    try:
        token = (
            await db.execute(
                select(OpdQueue).where(OpdQueue.id == token_id).with_for_update()
            )
        ).scalar_one_or_none()
        if token is None:
            raise HTTPException(status_code=404, detail="The OPD token was not found. Nothing was saved.")

        token_status = (token.status or "").upper()
        if token_status not in OPEN_TOKEN_STATUSES and token_status != "COMPLETED":
            raise HTTPException(
                status_code=409,
                detail=f"Token {token.token_number} is {token.status}. Orders cannot be added. Nothing was saved.",
            )
        if await _admission_for_token(db, token.id) is not None:
            raise HTTPException(
                status_code=409,
                detail="This visit was admitted. Add the order on the admission instead. Nothing was saved.",
            )
        if await db.get(OpdVisitBill, token.id) is not None:
            raise HTTPException(
                status_code=409,
                detail="This visit bill is already closed. Nothing was saved.",
            )

        price = await _find_price(db, order_type, item_name)
        row = _build_opd_order_row(
            price, order, order_type, route, token.id, token.mrn, doctor_name, utc_now_naive()
        )
        if order_type == "TEST":
            lab = _pending_lab(None, token.mrn, token.patient_name, price.item_name)
            db.add(lab)
            await db.flush()
            row.lab_report_id = lab.id
        db.add(row)

        response = {
            "success": True,
            "message": f"{price.item_name} ordered for {token.patient_name}.",
            "order": _opd_order_out(row),
        }
        await db.commit()
    except HTTPException:
        await db.rollback()
        raise
    except Exception:
        await db.rollback()
        logger.exception("OPD order failed for token %s", token_id)
        raise HTTPException(status_code=500, detail="The order could not be saved. Nothing was changed. Please try again.")
    return response


@router.delete("/opd-orders/{order_id}")
async def delete_opd_order(
    order_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(DOCTOR_ROLES)),
):
    """
    Removes an OPD order the doctor added by mistake. Refused once the visit is admitted,
    its bill is closed, or any payment has been taken. A pending lab created by the order is removed with it.
    Custom billing lines cannot be deleted by the doctor.
    """
    try:
        token_id = (
            await db.execute(select(OpdOrder.opd_token_id).where(OpdOrder.id == order_id))
        ).scalar_one_or_none()
        if token_id is None:
            raise HTTPException(status_code=404, detail="Order not found. Nothing was changed.")

        # Lock the token first, so this cannot race with admission or payments.
        await db.execute(select(OpdQueue).where(OpdQueue.id == token_id).with_for_update())

        if await _admission_for_token(db, token_id) is not None:
            raise HTTPException(
                status_code=409,
                detail="This visit was admitted. Its orders are part of the admission bill and cannot be deleted.",
            )
        if await db.get(OpdVisitBill, token_id) is not None:
            raise HTTPException(status_code=409, detail="This visit bill is already closed. Nothing was changed.")
        if await _token_has_payment(db, token_id):
            raise HTTPException(
                status_code=409,
                detail="Payments have been taken on this visit. Return the line on the bill instead. Nothing was changed.",
            )

        row = (
            await db.execute(select(OpdOrder).where(OpdOrder.id == order_id).with_for_update())
        ).scalar_one_or_none()
        if row is None:
            raise HTTPException(status_code=404, detail="Order not found. Nothing was changed.")
        if (row.order_type or "").upper() == CUSTOM_ORDER_TYPE:
            raise HTTPException(
                status_code=409,
                detail="Custom billing lines are managed at the billing desk. Nothing was changed.",
            )

        item_name = row.item_name
        lab_id = row.lab_report_id
        await db.delete(row)
        await db.flush()

        if lab_id:
            lab = await db.get(LabReport, lab_id)
            if lab is not None and (lab.status or "").upper() == "ORDERED":
                await db.delete(lab)

        response = {"success": True, "message": f"{item_name} removed from the visit.", "id": order_id}
        await db.commit()
    except HTTPException:
        await db.rollback()
        raise
    except Exception:
        await db.rollback()
        logger.exception("Delete OPD order failed for %s", order_id)
        raise HTTPException(status_code=500, detail="The order could not be removed. Nothing was changed. Please try again.")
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
    Itemised bill for an admission. Receptionist and doctor only.
    - Bed charge is calculated from the admission's copied bed rate.
    - The OPD consultation fee and OPD orders from the admitted token are included.
    - Totals leave out lines removed from the bill.
    - The advance (target, paid, still due, status) is included.
    - Payment lines (method, type, reference, who took it) are listed.
    - Billing roles see billing fields only. Doctors see the full order detail, without custom lines.
    """
    admission = await db.get(InpatientAdmission, admission_id)
    if admission is None:
        raise HTTPException(status_code=404, detail="Admission not found.")
    return await build_admission_bill(db, admission, show_full_detail=_role(current_user) == "doctor")


@router.get("/opd-visits/{token_id}/bill")
async def get_opd_visit_bill(
    token_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(BILLING_ROLES + DOCTOR_ROLES)),
):
    """
    Bill for one OPD visit (consultation fee plus OPD orders). Receptionist and doctor only.
    Billing roles see billing fields only. Doctors see the full order detail, without custom lines.
    Payment lines are listed.
    """
    token = await db.get(OpdQueue, token_id)
    if token is None:
        raise HTTPException(status_code=404, detail="OPD visit not found.")
    return await build_opd_visit_bill(db, token, show_full_detail=_role(current_user) == "doctor")


@router.get("/admission-advance")
async def get_admission_advance_setting(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(ADVANCE_READ_ROLES)),
):
    """
    The admission advance amount. Receptionist and admin can read it. Zero means no advance.
    """
    row = await db.get(AdmissionAdvanceSetting, ADVANCE_SETTING_ID)
    return _advance_setting_out(row)


@router.put("/admission-advance")
async def set_admission_advance_setting(
    payload: AdvanceSettingInput,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(ADVANCE_WRITE_ROLES)),
):
    """
    Sets the admission advance amount. Admin only. Applies to admissions made from now on.
    Existing admissions keep the advance they were given. Zero turns the advance off.
    """
    actor = _actor_name(current_user, "Admin")
    try:
        row = (
            await db.execute(
                select(AdmissionAdvanceSetting)
                .where(AdmissionAdvanceSetting.id == ADVANCE_SETTING_ID)
                .with_for_update()
            )
        ).scalar_one_or_none()

        new_amount = _money(payload.amount)
        now = utc_now_naive()
        old_amount = _money(row.amount or 0.0) if row is not None else 0.0

        if row is None:
            row = AdmissionAdvanceSetting(
                id=ADVANCE_SETTING_ID,
                amount=new_amount,
                updated_at=now,
                updated_by=actor,
            )
            db.add(row)
        else:
            row.amount = new_amount
            row.updated_at = now
            row.updated_by = actor

        db.add(
            AuditLog(
                actor_id=_text(current_user.staff_or_mrn_id, "UNKNOWN"),
                role=_role(current_user),
                action=f"Admission advance changed: ₹{old_amount:.2f} to ₹{new_amount:.2f}"[:255],
                ip_address=None,
                timestamp=now,
            )
        )

        response = {
            "success": True,
            "message": f"Admission advance set to ₹{new_amount:.2f}. It applies to admissions made from now on.",
            "setting": _advance_setting_out(row),
        }
        await db.commit()
    except HTTPException:
        await db.rollback()
        raise
    except Exception:
        await db.rollback()
        logger.exception("Admission advance change failed")
        raise HTTPException(
            status_code=500,
            detail="The advance could not be saved. Nothing was changed. Please try again.",
        )
    return response


@router.post("/admissions/{admission_id}/payments")
async def record_admission_payments(
    admission_id: str,
    payload: PaymentsInput,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(BILLING_ROLES)),
):
    """
    Records payments on an admission bill. Receptionist only.
    - Part payments are allowed at any time while the bill is open, including while admitted.
    - Each line can be at most the amount still due. Lines can add up to less than that.
    - While the advance is not full, money goes to the advance first. A line that crosses that
      point is saved as two ledger rows (advance, then bill) with the same method, type and reference.
    - The bill closes when the balance is zero and the patient is discharged.
    - An empty list closes a discharged bill when nothing is due. If the deposit covers more than
      the bill, the difference is refunded in CASH. This is the only close with no payment.
    Every check runs before anything is written.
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
            raise HTTPException(status_code=409, detail="This bill is already closed. Nothing was saved.")

        before = await build_admission_bill(db, admission, show_full_detail=False)
        due_cents = _cents(before["amountDue"])
        pay_cents = sum(_cents(line.amount) for line in payload.payments)
        patient_name = await _patient_name(db, admission.mrn)

        advance = (
            await db.execute(
                select(AdmissionAdvance)
                .where(AdmissionAdvance.admission_id == admission.id)
                .with_for_update()
            )
        ).scalar_one_or_none()

        now = utc_now_naive()
        entries: List[FinancialLedger] = []
        to_advance_cents = 0
        to_bill_cents = 0

        if not payload.payments:
            if due_cents > 0:
                raise HTTPException(
                    status_code=422,
                    detail=f"The balance due is ₹{due_cents / 100:.2f}. Add a payment line to take a payment. Nothing was saved.",
                )
            if admission.is_active:
                raise HTTPException(
                    status_code=409,
                    detail="The patient is still admitted. The bill closes after discharge, once it is fully paid. Nothing was saved.",
                )
            entries = await _close_admission(db, admission, actor, now, patient_name)
        else:
            if due_cents <= 0:
                raise HTTPException(
                    status_code=422,
                    detail="Nothing is due on this bill, so no payment is taken. Nothing was saved.",
                )
            if pay_cents > due_cents:
                raise HTTPException(
                    status_code=422,
                    detail=f"The payments add up to ₹{pay_cents / 100:.2f}, but only ₹{due_cents / 100:.2f} is still due. Nothing was saved.",
                )

            checked = await check_payment_lines(db, payload.payments)

            advance_left = _cents(before["advanceDue"])
            for line in checked:
                cents = _cents(line.amount)
                part_advance = min(cents, advance_left)
                advance_left -= part_advance
                part_bill = cents - part_advance
                to_advance_cents += part_advance
                to_bill_cents += part_bill

                if part_advance > 0:
                    entries.append(
                        _ledger_row(
                            mrn=admission.mrn,
                            admission_id=admission.id,
                            opd_token_id=None,
                            patient_name=patient_name,
                            transaction_type=ADMISSION_DEPOSIT_LABEL,
                            amount=part_advance / 100,
                            payment_method=line.method,
                            payment_type=line.type_label,
                            reference=line.reference,
                            recorded_by=actor,
                            now=now,
                        )
                    )
                if part_bill > 0:
                    entries.append(
                        _ledger_row(
                            mrn=admission.mrn,
                            admission_id=admission.id,
                            opd_token_id=None,
                            patient_name=patient_name,
                            transaction_type=BILL_SETTLEMENT_LABEL,
                            amount=part_bill / 100,
                            payment_method=line.method,
                            payment_type=line.type_label,
                            reference=line.reference,
                            recorded_by=actor,
                            now=now,
                        )
                    )

            for entry in entries:
                db.add(entry)

            if (
                advance is not None
                and (advance.status or "").upper() == ADVANCE_DUE
                and advance_left == 0
            ):
                advance.status = ADVANCE_PAID
                advance.closed_at = now
                advance.closed_by = actor

            await db.flush()
            mid = await build_admission_bill(db, admission, show_full_detail=False)
            if not admission.is_active and _cents(mid["balanceDue"]) <= 0:
                entries += await _close_admission(db, admission, actor, now, patient_name)

        await db.flush()
        new_bill = await build_admission_bill(db, admission, show_full_detail=False)

        refund_amount = _money(
            max(0.0, -sum(float(e.amount) for e in entries if e.transaction_type == DEPOSIT_REFUND_LABEL))
        )

        if payload.payments:
            message = f"Payment of ₹{pay_cents / 100:.2f} recorded."
            if to_advance_cents > 0:
                message += f" ₹{to_advance_cents / 100:.2f} went to the advance and ₹{to_bill_cents / 100:.2f} to the bill."
        else:
            message = "Bill closed."

        if new_bill["isSettled"]:
            if payload.payments:
                message += " Bill closed."
            if refund_amount > 0:
                message += f" Deposit refund of ₹{refund_amount:.2f} recorded."
        else:
            message += f" ₹{_money(new_bill['amountDue']):.2f} still due."

        response = {
            "success": True,
            "message": message,
            "refundAmount": refund_amount,
            "ledgerEntries": _ledger_entries_out(entries),
            "bill": new_bill,
        }
        await db.commit()
    except HTTPException:
        await db.rollback()
        raise
    except Exception:
        await db.rollback()
        logger.exception("Payment failed for admission %s", admission_id)
        raise HTTPException(
            status_code=500,
            detail="The payment could not be saved. Nothing was saved. Please try again.",
        )
    return response


@router.post("/opd-visits/{token_id}/payments")
async def record_opd_visit_payments(
    token_id: str,
    payload: PaymentsInput,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(BILLING_ROLES)),
):
    """
    Records payments on an OPD visit bill. Receptionist only.
    - Part payments are allowed. Each line can be at most the amount still due.
    - The bill closes automatically when the balance reaches zero.
    - An empty list closes the bill when nothing is due. This is the only close with no payment.
    - Refused if the visit became an admission (pay on the admission bill).
    Every check runs before anything is written.
    """
    actor = _actor_name(current_user, "Billing")
    try:
        token = (
            await db.execute(
                select(OpdQueue).where(OpdQueue.id == token_id).with_for_update()
            )
        ).scalar_one_or_none()
        if token is None:
            raise HTTPException(status_code=404, detail="OPD visit not found. Nothing was saved.")
        if await _admission_for_token(db, token.id) is not None:
            raise HTTPException(
                status_code=409,
                detail="This visit became an admission. Take payments on the admission bill. Nothing was saved.",
            )
        if await db.get(OpdVisitBill, token.id) is not None:
            raise HTTPException(status_code=409, detail="This visit bill is already closed. Nothing was saved.")
        if (token.status or "").upper() != "COMPLETED":
            raise HTTPException(
                status_code=409,
                detail="The consultation is not completed yet. The bill opens after the consultation. Nothing was saved.",
            )

        before = await build_opd_visit_bill(db, token, show_full_detail=False)
        balance_cents = _cents(before["balanceDue"])
        due_cents = _cents(before["amountDue"])
        pay_cents = sum(_cents(line.amount) for line in payload.payments)

        if balance_cents < 0:
            raise HTTPException(status_code=422, detail="This visit has a negative balance. Nothing was saved.")

        now = utc_now_naive()
        entries: List[FinancialLedger] = []

        if not payload.payments:
            if due_cents > 0:
                raise HTTPException(
                    status_code=422,
                    detail=f"The balance due is ₹{due_cents / 100:.2f}. Add a payment line to take a payment. Nothing was saved.",
                )
            _close_opd_visit(db, token, actor, now)
        else:
            if due_cents <= 0:
                raise HTTPException(
                    status_code=422,
                    detail="Nothing is due on this visit, so no payment is taken. Nothing was saved.",
                )
            if pay_cents > due_cents:
                raise HTTPException(
                    status_code=422,
                    detail=f"The payments add up to ₹{pay_cents / 100:.2f}, but only ₹{due_cents / 100:.2f} is still due. Nothing was saved.",
                )

            checked = await check_payment_lines(db, payload.payments)
            for line in checked:
                entries.append(
                    _ledger_row(
                        mrn=token.mrn,
                        admission_id=None,
                        opd_token_id=token.id,
                        patient_name=token.patient_name,
                        transaction_type=BILL_SETTLEMENT_LABEL,
                        amount=_cents(line.amount) / 100,
                        payment_method=line.method,
                        payment_type=line.type_label,
                        reference=line.reference,
                        recorded_by=actor,
                        now=now,
                    )
                )
            for entry in entries:
                db.add(entry)

            await db.flush()
            mid = await build_opd_visit_bill(db, token, show_full_detail=False)
            if _cents(mid["balanceDue"]) <= 0:
                _close_opd_visit(db, token, actor, now)

        await db.flush()
        new_bill = await build_opd_visit_bill(db, token, show_full_detail=False)

        if payload.payments:
            message = f"Payment of ₹{pay_cents / 100:.2f} recorded."
            if new_bill["isSettled"]:
                message += " Visit bill closed."
            else:
                message += f" ₹{_money(new_bill['amountDue']):.2f} still due."
        else:
            message = "Visit bill closed. Nothing was due."

        response = {
            "success": True,
            "message": message,
            "ledgerEntries": _ledger_entries_out(entries),
            "bill": new_bill,
        }
        await db.commit()
    except HTTPException:
        await db.rollback()
        raise
    except Exception:
        await db.rollback()
        logger.exception("Payment failed for OPD visit %s", token_id)
        raise HTTPException(
            status_code=500,
            detail="The payment could not be saved. Nothing was saved. Please try again.",
        )
    return response


@router.get("/billing/history")
async def list_billing_history(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(BILLING_ROLES)),
):
    """
    Closed bills, newest closing first. Receptionist only. Read-only record.
    Covers admissions closed after discharge and OPD visits closed at the billing desk.
    Admitted visits appear only as admissions.
    Each row lists its payment lines (method, type, reference, who took it, amount).
    """
    rows: List[Dict[str, Any]] = []

    adm_res = await db.execute(
        select(InpatientAdmission)
        .where(InpatientAdmission.bill_settled_at.isnot(None))
        .order_by(InpatientAdmission.bill_settled_at.desc())
    )
    for admission in adm_res.scalars().all():
        bill = await build_admission_bill(db, admission, show_full_detail=False)
        patient_name = await _patient_name(db, admission.mrn)
        rows.append({
            "rowType": "ADMISSION",
            "admissionId": admission.id,
            "tokenId": admission.opd_token_id,
            "tokenNumber": None,
            "mrn": admission.mrn,
            "patientName": patient_name,
            "ward": admission.ward,
            "bedNumber": admission.bed_number,
            "doctorName": admission.attending_physician,
            "admittedAt": bill["admittedAt"],
            "dischargedAt": bill["dischargedAt"],
            "visitAt": None,
            "billTotal": bill["billTotal"],
            "depositPaid": bill["depositPaid"],
            "depositRefunded": bill["depositRefunded"],
            "settlementPaid": bill["settlementPaid"],
            "paidSoFar": bill["paidSoFar"],
            "returnRefunds": bill["returnRefunds"],
            "amountDue": bill["amountDue"],
            "refundDue": bill["refundDue"],
            "settledAt": bill["settledAt"],
            "settledBy": bill["settledBy"],
            "payments": bill["payments"],
        })

    visit_res = await db.execute(
        select(OpdVisitBill, OpdQueue)
        .join(OpdQueue, OpdQueue.id == OpdVisitBill.opd_token_id)
        .order_by(OpdVisitBill.settled_at.desc())
    )
    for settled_row, token in visit_res.all():
        bill = await build_opd_visit_bill(db, token, show_full_detail=False)
        rows.append({
            "rowType": "OPD_VISIT",
            "admissionId": None,
            "tokenId": token.id,
            "tokenNumber": token.token_number,
            "mrn": token.mrn,
            "patientName": token.patient_name,
            "ward": None,
            "bedNumber": None,
            "doctorName": token.doctor_name,
            "admittedAt": None,
            "dischargedAt": None,
            "visitAt": bill["visitAt"],
            "billTotal": bill["billTotal"],
            "depositPaid": 0.0,
            "depositRefunded": 0.0,
            "settlementPaid": bill["settlementPaid"],
            "paidSoFar": bill["paidSoFar"],
            "returnRefunds": bill["returnRefunds"],
            "amountDue": bill["amountDue"],
            "refundDue": bill["refundDue"],
            "settledAt": bill["settledAt"],
            "settledBy": bill["settledBy"],
            "payments": bill["payments"],
        })

    rows.sort(key=lambda r: r["settledAt"] or "", reverse=True)
    return rows


@router.post("/admissions/{admission_id}/custom-items", status_code=201)
async def add_custom_item_to_admission_bill(
    admission_id: str,
    payload: CustomItemInput,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(BILLING_ROLES)),
):
    """
    Adds one custom billing line to an admission bill. Receptionist only.
    The name is copied from the System Masters list. The price starts at the list default
    unless a price is sent. Refused when the bill is closed or the list item is off.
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
            raise HTTPException(status_code=409, detail="This bill is already closed. Nothing was saved.")

        item = await _custom_item_for_bill(db, payload.custom_item_id)
        price = _money(payload.price if payload.price is not None else float(item.default_price or 0.0))

        now = utc_now_naive()
        row = _build_custom_admission_row(item, price, admission.id, admission.mrn, actor, now)
        db.add(row)
        await db.flush()

        db.add(
            AuditLog(
                actor_id=_text(current_user.staff_or_mrn_id, "UNKNOWN"),
                role=_role(current_user),
                action=f"Custom billing line added: {item.item_name} at ₹{price:.2f} on {admission.id}"[:255],
                ip_address=None,
                timestamp=now,
            )
        )
        await db.flush()

        new_bill = await build_admission_bill(db, admission, show_full_detail=False)
        response = {
            "success": True,
            "message": f"'{item.item_name}' added to the bill at ₹{price:.2f}.",
            "line": _bill_line_out(row),
            "bill": new_bill,
        }
        await db.commit()
    except HTTPException:
        await db.rollback()
        raise
    except Exception:
        await db.rollback()
        logger.exception("Custom line failed for admission %s", admission_id)
        raise HTTPException(
            status_code=500,
            detail="The custom line could not be saved. Nothing was saved. Please try again.",
        )
    return response


@router.post("/opd-visits/{token_id}/custom-items", status_code=201)
async def add_custom_item_to_opd_bill(
    token_id: str,
    payload: CustomItemInput,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(BILLING_ROLES)),
):
    """
    Adds one custom billing line to an OPD visit bill. Receptionist only.
    Only after the consultation is COMPLETED. Refused when the visit became an admission,
    the bill is closed, or the list item is off.
    """
    actor = _actor_name(current_user, "Billing")
    try:
        token = (
            await db.execute(
                select(OpdQueue).where(OpdQueue.id == token_id).with_for_update()
            )
        ).scalar_one_or_none()
        if token is None:
            raise HTTPException(status_code=404, detail="OPD visit not found. Nothing was saved.")
        if await _admission_for_token(db, token.id) is not None:
            raise HTTPException(
                status_code=409,
                detail="This visit became an admission. Add the custom line on the admission bill. Nothing was saved.",
            )
        if await db.get(OpdVisitBill, token.id) is not None:
            raise HTTPException(status_code=409, detail="This visit bill is already closed. Nothing was saved.")
        if (token.status or "").upper() != "COMPLETED":
            raise HTTPException(
                status_code=409,
                detail="The consultation is not completed yet. The bill opens after the consultation. Nothing was saved.",
            )

        item = await _custom_item_for_bill(db, payload.custom_item_id)
        price = _money(payload.price if payload.price is not None else float(item.default_price or 0.0))

        now = utc_now_naive()
        row = _build_custom_opd_row(item, price, token.id, token.mrn, actor, now)
        db.add(row)
        await db.flush()

        db.add(
            AuditLog(
                actor_id=_text(current_user.staff_or_mrn_id, "UNKNOWN"),
                role=_role(current_user),
                action=f"Custom billing line added: {item.item_name} at ₹{price:.2f} on {token.id}"[:255],
                ip_address=None,
                timestamp=now,
            )
        )
        await db.flush()

        new_bill = await build_opd_visit_bill(db, token, show_full_detail=False)
        response = {
            "success": True,
            "message": f"'{item.item_name}' added to the bill at ₹{price:.2f}.",
            "line": _opd_bill_line_out(row),
            "bill": new_bill,
        }
        await db.commit()
    except HTTPException:
        await db.rollback()
        raise
    except Exception:
        await db.rollback()
        logger.exception("Custom line failed for OPD token %s", token_id)
        raise HTTPException(
            status_code=500,
            detail="The custom line could not be saved. Nothing was saved. Please try again.",
        )
    return response


@router.patch("/admissions/orders/{order_id}/custom-price")
async def change_admission_custom_price(
    order_id: str,
    payload: CustomPriceInput,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(BILLING_ROLES)),
):
    """
    Changes the price of one custom line on an admission bill. Receptionist only.
    Allowed while the bill is open and no payment has been taken. After the first payment the price is locked.
    """
    actor = _actor_name(current_user, "Billing")
    try:
        order_admission_id = (
            await db.execute(select(AdmissionOrder.admission_id).where(AdmissionOrder.id == order_id))
        ).scalar_one_or_none()
        if order_admission_id is None:
            raise HTTPException(status_code=404, detail="Bill line not found. Nothing was changed.")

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

        if (row.order_type or "").upper() != CUSTOM_ORDER_TYPE:
            raise HTTPException(
                status_code=422,
                detail="Only custom billing lines can change price here. Nothing was changed.",
            )
        if row.billing_removed:
            raise HTTPException(
                status_code=409,
                detail=f"'{row.item_name}' is already removed from the bill. Nothing was changed.",
            )

        before = await build_admission_bill(db, admission, show_full_detail=False)
        if before["isSettled"]:
            raise HTTPException(status_code=409, detail="This bill is already closed. Nothing was changed.")
        if before["hasPayments"]:
            raise HTTPException(
                status_code=409,
                detail="A payment has been taken on this bill, so the price is locked. Nothing was changed.",
            )

        old_price = _money(row.unit_price or 0.0)
        new_price = _money(payload.price)
        changed = _cents(new_price) != _cents(old_price)

        if changed:
            now = utc_now_naive()
            row.unit_price = new_price
            row.total_amount = _money(new_price * (row.quantity or 1))
            db.add(
                AuditLog(
                    actor_id=_text(current_user.staff_or_mrn_id, "UNKNOWN"),
                    role=_role(current_user),
                    action=f"Custom line price changed: {row.item_name} from ₹{old_price:.2f} to ₹{new_price:.2f} on {admission.id}"[:255],
                    ip_address=None,
                    timestamp=now,
                )
            )
            await db.flush()

        new_bill = await build_admission_bill(db, admission, show_full_detail=False)
        if changed:
            message = f"'{row.item_name}' price changed from ₹{old_price:.2f} to ₹{new_price:.2f}."
        else:
            message = f"'{row.item_name}' is already ₹{new_price:.2f}. Nothing changed."

        response = {
            "success": True,
            "message": message,
            "line": _bill_line_out(row),
            "bill": new_bill,
        }
        await db.commit()
    except HTTPException:
        await db.rollback()
        raise
    except Exception:
        await db.rollback()
        logger.exception("Custom price change failed for order %s", order_id)
        raise HTTPException(
            status_code=500,
            detail="The price could not be changed. Nothing was changed. Please try again.",
        )
    return response


@router.patch("/opd-orders/{order_id}/custom-price")
async def change_opd_custom_price(
    order_id: str,
    payload: CustomPriceInput,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(BILLING_ROLES)),
):
    """
    Changes the price of one custom line on an OPD visit bill. Receptionist only.
    Allowed while the bill is open and no payment has been taken. After the first payment the price is locked.
    """
    actor = _actor_name(current_user, "Billing")
    try:
        token_id = (
            await db.execute(select(OpdOrder.opd_token_id).where(OpdOrder.id == order_id))
        ).scalar_one_or_none()
        if token_id is None:
            raise HTTPException(status_code=404, detail="Bill line not found. Nothing was changed.")

        token = (
            await db.execute(select(OpdQueue).where(OpdQueue.id == token_id).with_for_update())
        ).scalar_one_or_none()
        if token is None:
            raise HTTPException(status_code=404, detail="Bill line not found. Nothing was changed.")

        admission = await _admission_for_token(db, token_id)
        locked_admission: Optional[InpatientAdmission] = None
        if admission is not None:
            locked_admission = (
                await db.execute(
                    select(InpatientAdmission)
                    .where(InpatientAdmission.id == admission.id)
                    .with_for_update()
                )
            ).scalar_one()

        row = (
            await db.execute(select(OpdOrder).where(OpdOrder.id == order_id).with_for_update())
        ).scalar_one_or_none()
        if row is None:
            raise HTTPException(status_code=404, detail="Bill line not found. Nothing was changed.")

        if (row.order_type or "").upper() != CUSTOM_ORDER_TYPE:
            raise HTTPException(
                status_code=422,
                detail="Only custom billing lines can change price here. Nothing was changed.",
            )
        if row.billing_removed:
            raise HTTPException(
                status_code=409,
                detail=f"'{row.item_name}' is already removed from the bill. Nothing was changed.",
            )

        if locked_admission is not None:
            before = await build_admission_bill(db, locked_admission, show_full_detail=False)
        else:
            before = await build_opd_visit_bill(db, token, show_full_detail=False)

        if before["isSettled"]:
            raise HTTPException(status_code=409, detail="This bill is already closed. Nothing was changed.")
        if before["hasPayments"]:
            raise HTTPException(
                status_code=409,
                detail="A payment has been taken on this bill, so the price is locked. Nothing was changed.",
            )

        old_price = _money(row.unit_price or 0.0)
        new_price = _money(payload.price)
        changed = _cents(new_price) != _cents(old_price)

        if changed:
            now = utc_now_naive()
            row.unit_price = new_price
            row.total_amount = _money(new_price * (row.quantity or 1))
            db.add(
                AuditLog(
                    actor_id=_text(current_user.staff_or_mrn_id, "UNKNOWN"),
                    role=_role(current_user),
                    action=f"Custom line price changed: {row.item_name} from ₹{old_price:.2f} to ₹{new_price:.2f} on {token_id}"[:255],
                    ip_address=None,
                    timestamp=now,
                )
            )
            await db.flush()

        if locked_admission is not None:
            new_bill = await build_admission_bill(db, locked_admission, show_full_detail=False)
        else:
            new_bill = await build_opd_visit_bill(db, token, show_full_detail=False)

        if changed:
            message = f"'{row.item_name}' price changed from ₹{old_price:.2f} to ₹{new_price:.2f}."
        else:
            message = f"'{row.item_name}' is already ₹{new_price:.2f}. Nothing changed."

        response = {
            "success": True,
            "message": message,
            "line": _opd_bill_line_out(row),
            "bill": new_bill,
        }
        await db.commit()
    except HTTPException:
        await db.rollback()
        raise
    except Exception:
        await db.rollback()
        logger.exception("Custom price change failed for OPD order %s", order_id)
        raise HTTPException(
            status_code=500,
            detail="The price could not be changed. Nothing was changed. Please try again.",
        )
    return response


@router.post("/admissions/orders/{order_id}/remove-from-bill")
async def remove_order_from_bill(
    order_id: str,
    payload: BillRemovalInput,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(BILLING_ROLES)),
):
    """
    Removes one admission order from the bill. Receptionist only. A reason is required.
    - No money taken yet: the line comes off the bill. No money moves.
    - Money already taken: the line comes off. If the money paid is more than the new total,
      the extra is refunded in CASH and recorded as a Return Refund.
    - Tests cannot be removed once any payment has been taken on the bill.
    - Refused once the bill is closed.
    The line stays in the record, marked with who removed it, when, and why.
    The doctor's order status does not change.
    """
    actor = _actor_name(current_user, "Billing")
    try:
        order_admission_id = (
            await db.execute(select(AdmissionOrder.admission_id).where(AdmissionOrder.id == order_id))
        ).scalar_one_or_none()
        if order_admission_id is None:
            raise HTTPException(status_code=404, detail="Bill line not found. Nothing was changed.")

        # Lock the admission first, so a removal and a payment cannot run at the same time.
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

        before = await build_admission_bill(db, admission, show_full_detail=False)
        if before["isSettled"]:
            raise HTTPException(status_code=409, detail="This bill is already closed. Nothing was changed.")
        if row.billing_removed:
            raise HTTPException(
                status_code=409,
                detail=f"'{row.item_name}' is already removed from the bill. Nothing was changed.",
            )
        if before["hasPayments"] and row.order_type not in RETURNABLE_ORDER_TYPES:
            raise HTTPException(
                status_code=409,
                detail="Tests cannot be returned once a payment is taken. Nothing was changed.",
            )

        refund_amount = _refund_for_removal(before, row.total_amount)
        now = utc_now_naive()
        patient_name = await _patient_name(db, admission.mrn)

        row.billing_removed = True
        row.billing_removed_by = actor
        row.billing_removed_at = now
        row.billing_removed_reason = payload.reason

        if refund_amount > 0:
            db.add(
                _ledger_row(
                    mrn=admission.mrn,
                    admission_id=admission.id,
                    opd_token_id=None,
                    patient_name=patient_name,
                    transaction_type=RETURN_REFUND_LABEL,
                    amount=-refund_amount,
                    payment_method=REFUND_METHOD_CODE,
                    payment_type=None,
                    reference=None,
                    recorded_by=actor,
                    now=now,
                )
            )

        await db.flush()
        new_bill = await build_admission_bill(db, admission, show_full_detail=False)

        # A bill with money taken closes when a return brings the balance to zero after discharge.
        # A bill with no money taken is closed only with the Close bill action.
        if (
            before["hasPayments"]
            and not admission.is_active
            and not new_bill["isSettled"]
            and _cents(new_bill["balanceDue"]) <= 0
        ):
            await _close_admission(db, admission, actor, now, patient_name)
            await db.flush()
            new_bill = await build_admission_bill(db, admission, show_full_detail=False)

        if refund_amount > 0:
            message = f"'{row.item_name}' returned. ₹{refund_amount:.2f} refunded as {REFUND_METHOD_CODE}."
        elif before["hasPayments"]:
            message = f"'{row.item_name}' returned. Nothing to refund."
        else:
            message = f"'{row.item_name}' removed from the bill."

        response = {
            "success": True,
            "message": message,
            "refundAmount": refund_amount,
            "line": _bill_line_out(row),
            "bill": new_bill,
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


@router.post("/opd-orders/{order_id}/remove-from-bill")
async def remove_opd_order_from_bill(
    order_id: str,
    payload: BillRemovalInput,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(BILLING_ROLES)),
):
    """
    Removes one OPD order from the bill. Receptionist only. A reason is required.
    Same rules as admission lines: no money taken means the line comes off with no money moving;
    money taken means the excess over the new total is refunded in CASH. Tests cannot be removed
    once a payment exists on the bill. Refused once the bill is closed.
    """
    actor = _actor_name(current_user, "Billing")
    try:
        token_id = (
            await db.execute(select(OpdOrder.opd_token_id).where(OpdOrder.id == order_id))
        ).scalar_one_or_none()
        if token_id is None:
            raise HTTPException(status_code=404, detail="Bill line not found. Nothing was changed.")

        # Same lock order as admit and payments: token first, then admission.
        token = (
            await db.execute(select(OpdQueue).where(OpdQueue.id == token_id).with_for_update())
        ).scalar_one_or_none()
        if token is None:
            raise HTTPException(status_code=404, detail="Bill line not found. Nothing was changed.")

        admission = await _admission_for_token(db, token_id)
        locked_admission: Optional[InpatientAdmission] = None
        if admission is not None:
            locked_admission = (
                await db.execute(
                    select(InpatientAdmission)
                    .where(InpatientAdmission.id == admission.id)
                    .with_for_update()
                )
            ).scalar_one()

        row = (
            await db.execute(select(OpdOrder).where(OpdOrder.id == order_id).with_for_update())
        ).scalar_one_or_none()
        if row is None:
            raise HTTPException(status_code=404, detail="Bill line not found. Nothing was changed.")

        if locked_admission is not None:
            before = await build_admission_bill(db, locked_admission, show_full_detail=False)
        else:
            before = await build_opd_visit_bill(db, token, show_full_detail=False)

        if before["isSettled"]:
            raise HTTPException(status_code=409, detail="This bill is already closed. Nothing was changed.")
        if row.billing_removed:
            raise HTTPException(
                status_code=409,
                detail=f"'{row.item_name}' is already removed from the bill. Nothing was changed.",
            )
        if before["hasPayments"] and row.order_type not in RETURNABLE_ORDER_TYPES:
            raise HTTPException(
                status_code=409,
                detail="Tests cannot be returned once a payment is taken. Nothing was changed.",
            )

        refund_amount = _refund_for_removal(before, row.total_amount)
        now = utc_now_naive()

        row.billing_removed = True
        row.billing_removed_by = actor
        row.billing_removed_at = now
        row.billing_removed_reason = payload.reason

        if refund_amount > 0:
            if locked_admission is not None:
                db.add(
                    _ledger_row(
                        mrn=locked_admission.mrn,
                        admission_id=locked_admission.id,
                        opd_token_id=None,
                        patient_name=token.patient_name,
                        transaction_type=RETURN_REFUND_LABEL,
                        amount=-refund_amount,
                        payment_method=REFUND_METHOD_CODE,
                        payment_type=None,
                        reference=None,
                        recorded_by=actor,
                        now=now,
                    )
                )
            else:
                db.add(
                    _ledger_row(
                        mrn=token.mrn,
                        admission_id=None,
                        opd_token_id=token.id,
                        patient_name=token.patient_name,
                        transaction_type=RETURN_REFUND_LABEL,
                        amount=-refund_amount,
                        payment_method=REFUND_METHOD_CODE,
                        payment_type=None,
                        reference=None,
                        recorded_by=actor,
                        now=now,
                    )
                )

        await db.flush()

        if locked_admission is not None:
            new_bill = await build_admission_bill(db, locked_admission, show_full_detail=False)
            if (
                before["hasPayments"]
                and not locked_admission.is_active
                and not new_bill["isSettled"]
                and _cents(new_bill["balanceDue"]) <= 0
            ):
                await _close_admission(db, locked_admission, actor, now, token.patient_name)
                await db.flush()
                new_bill = await build_admission_bill(db, locked_admission, show_full_detail=False)
        else:
            new_bill = await build_opd_visit_bill(db, token, show_full_detail=False)
            if (
                before["hasPayments"]
                and (token.status or "").upper() == "COMPLETED"
                and not new_bill["isSettled"]
                and _cents(new_bill["balanceDue"]) <= 0
            ):
                _close_opd_visit(db, token, actor, now)
                await db.flush()
                new_bill = await build_opd_visit_bill(db, token, show_full_detail=False)

        if refund_amount > 0:
            message = f"'{row.item_name}' returned. ₹{refund_amount:.2f} refunded as {REFUND_METHOD_CODE}."
        elif before["hasPayments"]:
            message = f"'{row.item_name}' returned. Nothing to refund."
        else:
            message = f"'{row.item_name}' removed from the bill."

        response = {
            "success": True,
            "message": message,
            "refundAmount": refund_amount,
            "line": _opd_bill_line_out(row),
            "bill": new_bill,
        }
        await db.commit()
    except HTTPException:
        await db.rollback()
        raise
    except Exception:
        await db.rollback()
        logger.exception("Remove OPD line from bill failed for order %s", order_id)
        raise HTTPException(
            status_code=500,
            detail="The line could not be removed from the bill. Nothing was changed. Please try again.",
        )
    return response


@router.get("/price-list")
async def list_price_items(
    item_type: Optional[str] = Query(default=None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(CLINICAL_STAFF_ROLES)),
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
    current_user: User = Depends(require_roles(CLINICAL_STAFF_ROLES)),
):
    """
    All OPD queue tokens, newest first. A saved fee of 0 stays 0.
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
            "fee": _value_or(t.fee, 50.0),
            "consultationFee": _value_or(t.fee, 50.0),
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
    current_user: User = Depends(require_roles(LEDGER_ROLES)),
):
    """
    Hospital income transactions. Admin only. Billing and doctor roles are excluded.
    """
    query = select(FinancialLedger).order_by(FinancialLedger.created_at.desc())
    result = await db.execute(query)
    entries = result.scalars().all()
    return [
        {
            "id": entry.id,
            "mrn": entry.mrn,
            "patientName": entry.patient_name,
            "admissionId": entry.admission_id,
            "opdTokenId": entry.opd_token_id,
            "transactionType": entry.transaction_type,
            "amount": float(entry.amount or 0.0),
            "paymentMethod": entry.payment_method,
            "paymentType": entry.payment_type,
            "reference": entry.reference,
            "recordedBy": entry.recorded_by,
            "status": entry.status,
            "note": entry.note,
            "createdAt": (entry.created_at.isoformat() + "Z") if entry.created_at else None,
        }
        for entry in entries
    ]