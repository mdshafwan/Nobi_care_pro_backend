"""
Manual income and expense entries on the Financial Ledger. Admin only.

Rules:
- Only admin can add an entry. Entries can be added but never edited or deleted.
- Income is saved as a positive amount. Expense is saved as a negative amount, the same way refunds are.
- Payment method and type are checked against the payment masters, the same as billing.
- Reason is required (max 255 characters).
- Each entry is saved with the time it was saved (UTC). No backdating.
"""
import uuid
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.security import require_roles
from app.models.domain import AuditLog, FinancialLedger, User, utc_now_naive
from app.routers.ops import PaymentLineInput, check_payment_lines

router = APIRouter(prefix="/api/ops/financial-ledger", tags=["Financial Ledger (Manual)"])

MANUAL_ADMIN_ROLES = ["admin"]
MANUAL_INCOME_LABEL = "Manual Income"
MANUAL_EXPENSE_LABEL = "Manual Expense"
MANUAL_PATIENT_LABEL = "Manual entry"


class ManualEntryInput(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    entry_type: Literal["INCOME", "EXPENSE"] = Field(..., alias="entryType")
    amount: float = Field(..., gt=0, le=10000000)
    reason: str = Field(..., min_length=1, max_length=255)
    payment_method: str = Field(..., min_length=1, max_length=20, alias="paymentMethod")
    payment_type_id: Optional[int] = Field(default=None, alias="paymentTypeId")
    reference: Optional[str] = Field(default=None, max_length=100)

    @field_validator("reason")
    @classmethod
    def reason_clean(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Reason is required.")
        return cleaned

    @field_validator("amount")
    @classmethod
    def amount_to_paise(cls, value: float) -> float:
        rounded = round(value, 2)
        if rounded <= 0:
            raise ValueError("Amount must be more than zero.")
        return rounded

    @field_validator("payment_method")
    @classmethod
    def method_clean(cls, value: str) -> str:
        cleaned = value.strip().upper()
        if not cleaned:
            raise ValueError("Payment method is required.")
        return cleaned


def _money(value: float) -> float:
    """Rounds to paise. Adding 0.0 turns -0.0 into 0.0."""
    return round(float(value), 2) + 0.0


def _new_entry_id() -> str:
    return f"LED-{uuid.uuid4().hex[:8].upper()}"


@router.post("/manual", status_code=201)
async def add_manual_entry(
    body: ManualEntryInput,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(MANUAL_ADMIN_ROLES)),
):
    # Same payment rules as billing: active method, valid type, reference when required.
    checked = await check_payment_lines(
        db,
        [
            PaymentLineInput(
                method=body.payment_method,
                amount=body.amount,
                reference=body.reference,
                paymentTypeId=body.payment_type_id,
            )
        ],
    )
    line = checked[0]

    is_expense = body.entry_type == "EXPENSE"
    signed_amount = -body.amount if is_expense else body.amount
    transaction_type = MANUAL_EXPENSE_LABEL if is_expense else MANUAL_INCOME_LABEL
    recorded_by = (current_user.full_name or current_user.username or "Admin")[:150]
    now = utc_now_naive()

    entry = FinancialLedger(
        id=_new_entry_id(),
        mrn="",
        admission_id=None,
        opd_token_id=None,
        patient_name=MANUAL_PATIENT_LABEL,
        transaction_type=transaction_type,
        amount=_money(signed_amount),
        payment_method=line.method,
        payment_type=line.type_label,
        reference=line.reference,
        status="PAID",
        recorded_by=recorded_by,
        note=body.reason,
        created_at=now,
    )

    audit = AuditLog(
        actor_id=(current_user.staff_or_mrn_id or current_user.username or "unknown")[:50],
        role=(current_user.role or "unknown")[:30],
        action=f"{transaction_type} INR {body.amount:.2f} recorded: {body.reason}"[:255],
        timestamp=now,
    )

    try:
        db.add(entry)
        db.add(audit)
        await db.commit()
    except Exception:
        await db.rollback()
        raise HTTPException(
            status_code=500,
            detail="The ledger entry could not be saved. Nothing was changed. Please try again.",
        )

    label = "expense" if is_expense else "income"
    return {
        "success": True,
        "message": f"Manual {label} of ₹{body.amount:,.2f} saved.",
        "entry": {
            "id": entry.id,
            "transactionType": entry.transaction_type,
            "amount": entry.amount,
            "paymentMethod": entry.payment_method,
            "paymentType": entry.payment_type,
            "reference": entry.reference,
            "note": entry.note,
            "recordedBy": entry.recorded_by,
            "createdAt": now.isoformat() + "Z",
        },
    }