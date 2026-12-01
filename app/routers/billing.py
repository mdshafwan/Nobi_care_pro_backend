from typing import Any, Dict, List

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession


from app.core.database import get_db
from app.core.security import require_roles
from app.models.domain import InpatientAdmission, OpdQueue, PatientProfile, User
from app.models.opd_billing import OpdVisitBill
from app.routers.ops import (
    ADMISSION_DEPOSIT_LABEL,
    BILLING_ROLES,
    BILL_SETTLEMENT_LABEL,
    DEPOSIT_REFUND_LABEL,
    REFUND_METHOD_CODE,
    RETURN_REFUND_LABEL,
    build_admission_bill,
    build_opd_visit_bill,
    payment_options_out,
)


router = APIRouter(prefix="/api/ops/billing", tags=["Billing"])


# Transaction type labels only. Payment methods and their types now come from the
# database masters through payment_options_out() in ops.py.
TRANSACTION_TYPE_OPTIONS = [
    {"code": ADMISSION_DEPOSIT_LABEL, "label": "Admission deposit", "direction": "IN"},
    {"code": BILL_SETTLEMENT_LABEL, "label": "Bill settlement", "direction": "IN"},
    {"code": DEPOSIT_REFUND_LABEL, "label": "Deposit refund", "direction": "OUT"},
    {"code": RETURN_REFUND_LABEL, "label": "Return refund", "direction": "OUT"},
]


def _still_due(bill: Dict[str, Any]) -> float:
    """
    What the relative still owes on this bill: bill total minus everything paid so far.
    Never below zero. Money owed back to the patient is shown separately as refundDue.
    """
    return max(0.0, round(float(bill["billTotal"]) - float(bill["paidSoFar"]), 2))


def _advance_fields(bill: Dict[str, Any]) -> Dict[str, Any]:
    """
    Advance values for an admission row. Safe when there is no advance row.
    """
    advance = bill.get("advance")
    if not advance:
        return {
            "advanceStatus": None,
            "advanceAmount": 0.0,
            "advancePaid": 0.0,
            "advanceStillDue": 0.0,
            "advanceDue": bill["advanceDue"],
        }
    return {
        "advanceStatus": advance["status"],
        "advanceAmount": advance["amount"],
        "advancePaid": advance.get("paid", 0.0),
        "advanceStillDue": advance.get("stillDue", 0.0),
        "advanceDue": bill["advanceDue"],
    }


@router.get("/options")
async def get_billing_options(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(BILLING_ROLES)),
) -> Dict[str, Any]:
    """
    Payment methods (with their types) and transaction types for the billing screen.
    Methods and types are read from the database masters, not hardcoded.
    """
    return {
        "paymentMethods": await payment_options_out(db),
        "transactionTypes": TRANSACTION_TYPE_OPTIONS,
        "refundMethod": REFUND_METHOD_CODE,
    }


@router.get("/admissions")
async def list_unsettled_admissions(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(BILLING_ROLES)),
) -> List[Dict[str, Any]]:
    """
    Every admission whose bill is not closed yet, newest first.
    Includes active admissions (bill stays open while admitted) and discharged ones.
    Each row carries paid so far, still due and the advance status for Open Bills.
    """
    adm_res = await db.execute(
        select(InpatientAdmission)
        .where(InpatientAdmission.bill_settled_at.is_(None))
        .order_by(InpatientAdmission.admitted_at.desc())
    )
    admissions = adm_res.scalars().all()
    if not admissions:
        return []


    mrns = list({adm.mrn for adm in admissions})
    patients_res = await db.execute(select(PatientProfile).where(PatientProfile.mrn.in_(mrns)))
    patients = {p.mrn: p for p in patients_res.scalars().all()}


    rows: List[Dict[str, Any]] = []
    for adm in admissions:
        bill = await build_admission_bill(db, adm, show_full_detail=False)
        profile = patients.get(adm.mrn)
        row = {
            "rowType": "ADMISSION",
            "admissionId": adm.id,
            "mrn": adm.mrn,
            "patientName": profile.full_name if profile else adm.mrn,
            "ward": adm.ward,
            "bedNumber": adm.bed_number,
            "isActive": bill["isActive"],
            "admittedAt": bill["admittedAt"],
            "dischargedAt": bill["dischargedAt"],
            "bedDays": bill["bedDays"],
            "billTotal": bill["billTotal"],
            "depositPaid": bill["depositPaid"],
            "settlementPaid": bill["settlementPaid"],
            "paidSoFar": bill["paidSoFar"],
            "stillDue": _still_due(bill),
            "balanceDue": bill["balanceDue"],
            "amountDue": bill["amountDue"],
            "refundDue": bill["refundDue"],
            "hasPayments": bill["hasPayments"],
            "canRecordPayment": bill["canRecordPayment"],
            "canCollectAdvance": bill["canCollectAdvance"],
            "canSettle": bill["canSettle"],
            "canClose": bill["canClose"],
        }
        row.update(_advance_fields(bill))
        rows.append(row)
    return rows


@router.get("/opd-visits")
async def list_opd_visits(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(BILLING_ROLES)),
) -> List[Dict[str, Any]]:
    """
    Completed OPD visits that did not become an admission and whose visit bill is not closed.
    Newest first. Each row carries the visit bill totals (consultation fee plus OPD orders)
    and what has been paid so far.
    """
    admitted_token_ids = (
        select(InpatientAdmission.opd_token_id)
        .where(InpatientAdmission.opd_token_id.is_not(None))
    )
    settled_token_ids = select(OpdVisitBill.opd_token_id)


    res = await db.execute(
        select(OpdQueue)
        .where(OpdQueue.status == "COMPLETED")
        .where(OpdQueue.id.not_in(admitted_token_ids))
        .where(OpdQueue.id.not_in(settled_token_ids))
        .order_by(OpdQueue.created_at.desc())
    )
    tokens = res.scalars().all()


    rows: List[Dict[str, Any]] = []
    for token in tokens:
        bill = await build_opd_visit_bill(db, token, show_full_detail=False)
        rows.append(
            {
                "rowType": "OPD_VISIT",
                "tokenId": token.id,
                "tokenNumber": token.token_number,
                "mrn": token.mrn,
                "patientName": token.patient_name,
                "doctorName": token.doctor_name,
                "department": token.department,
                "visitAt": bill["visitAt"],
                "fee": bill["fee"],
                "ordersTotal": bill["ordersTotal"],
                "billTotal": bill["billTotal"],
                "settlementPaid": bill["settlementPaid"],
                "paidSoFar": bill["paidSoFar"],
                "stillDue": _still_due(bill),
                "balanceDue": bill["balanceDue"],
                "amountDue": bill["amountDue"],
                "refundDue": bill["refundDue"],
                "hasPayments": bill["hasPayments"],
                "canRecordPayment": bill["canRecordPayment"],
                "canSettle": bill["canSettle"],
                "canClose": bill["canClose"],
            }
        )
    return rows