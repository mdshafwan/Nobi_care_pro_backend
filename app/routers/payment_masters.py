import logging
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.security import require_roles
from app.models.domain import (
    AuditLog,
    PaymentMethodMaster,
    PaymentTypeMaster,
    User,
    utc_now_naive,
)
from app.routers.ops import REFUND_METHOD_CODE
from app.schemas.payment_masters import (
    PaymentMethodCreate,
    PaymentMethodOut,
    PaymentMethodUpdate,
    PaymentTypeCreate,
    PaymentTypeUpdate,
)


logger = logging.getLogger("nobicare.payment_masters")

router = APIRouter(prefix="/api/ops/payment-masters", tags=["Payment Masters"])

ADMIN_ROLES = ["admin", "super_admin"]


# ---------------------------------------------------------
# Helpers
# ---------------------------------------------------------

def _text(value: Any, default: str = "") -> str:
    if value is None:
        return default
    text = str(value).strip()
    return text or default


def _type_out(row: PaymentTypeMaster) -> Dict[str, Any]:
    return {
        "id": row.id,
        "label": row.label,
        "isActive": bool(row.is_active),
        "sortOrder": row.sort_order or 0,
    }


def _method_out(method: PaymentMethodMaster, types: List[PaymentTypeMaster]) -> Dict[str, Any]:
    return {
        "code": method.code,
        "label": method.label,
        "requiresReference": bool(method.requires_reference),
        "referenceLabel": method.reference_label,
        "isActive": bool(method.is_active),
        "sortOrder": method.sort_order or 0,
        "types": [_type_out(t) for t in types],
    }


def _changes_text(changes: Dict[str, Any]) -> str:
    return ", ".join(f"{key}={value}" for key, value in changes.items())


async def _audit(db: AsyncSession, actor: User, action: str) -> None:
    """Written in the same transaction as the change. If the change rolls back, the audit row rolls back too."""
    db.add(
        AuditLog(
            actor_id=_text(actor.staff_or_mrn_id, _text(actor.username, "unknown"))[:50],
            role=_text(actor.role, "unknown")[:30],
            action=action[:255],
            timestamp=utc_now_naive(),
        )
    )


async def _load_types(db: AsyncSession, method_code: str) -> List[PaymentTypeMaster]:
    res = await db.execute(
        select(PaymentTypeMaster)
        .where(PaymentTypeMaster.method_code == method_code)
        .order_by(PaymentTypeMaster.sort_order.asc(), PaymentTypeMaster.id.asc())
    )
    return list(res.scalars().all())


async def _method_or_404(db: AsyncSession, code: str, lock: bool = False) -> PaymentMethodMaster:
    query = select(PaymentMethodMaster).where(PaymentMethodMaster.code == code)
    if lock:
        query = query.with_for_update()
    method = (await db.execute(query)).scalar_one_or_none()
    if method is None:
        raise HTTPException(
            status_code=404,
            detail=f"Payment method {code} was not found. Nothing was changed.",
        )
    return method


async def _type_or_404(
    db: AsyncSession, method_code: str, type_id: int, lock: bool = False
) -> PaymentTypeMaster:
    query = select(PaymentTypeMaster).where(
        PaymentTypeMaster.id == type_id,
        PaymentTypeMaster.method_code == method_code,
    )
    if lock:
        query = query.with_for_update()
    row = (await db.execute(query)).scalar_one_or_none()
    if row is None:
        raise HTTPException(
            status_code=404,
            detail="This payment type was not found for this method. Nothing was changed.",
        )
    return row


async def _ensure_method_label_free(
    db: AsyncSession, label: str, exclude_code: Optional[str] = None
) -> None:
    query = select(PaymentMethodMaster.code).where(
        func.lower(PaymentMethodMaster.label) == label.lower()
    )
    if exclude_code is not None:
        query = query.where(PaymentMethodMaster.code != exclude_code)
    if (await db.execute(query)).first() is not None:
        raise HTTPException(
            status_code=409,
            detail=f"Another payment method is already called '{label}'. Nothing was changed.",
        )


async def _ensure_type_label_free(
    db: AsyncSession, method_code: str, label: str, exclude_id: Optional[int] = None
) -> None:
    query = select(PaymentTypeMaster.id).where(
        PaymentTypeMaster.method_code == method_code,
        func.lower(PaymentTypeMaster.label) == label.lower(),
    )
    if exclude_id is not None:
        query = query.where(PaymentTypeMaster.id != exclude_id)
    if (await db.execute(query)).first() is not None:
        raise HTTPException(
            status_code=409,
            detail=f"This payment method already has a type called '{label}'. Nothing was changed.",
        )


def _check_reference(requires: bool, reference_label: Optional[str]) -> Optional[str]:
    """A method that needs a reference must say what the reference is called. Otherwise the label is cleared."""
    if not requires:
        return None
    if not reference_label:
        raise HTTPException(
            status_code=422,
            detail="A method that needs a reference must have a reference label, for example 'Cheque number'. Nothing was changed.",
        )
    return reference_label


def _refuse_refund_method_off(code: str, is_active: bool) -> None:
    """Deposit refunds are always paid in CASH, so CASH must stay on."""
    if code == REFUND_METHOD_CODE and not is_active:
        raise HTTPException(
            status_code=409,
            detail=f"{code} cannot be turned off, because deposit refunds are paid in {code}. Nothing was changed.",
        )


def _refuse_empty_fields(changes: Dict[str, Any], fields: tuple) -> None:
    """A field that was sent as null is refused. Only reference_label may be cleared."""
    for field in fields:
        if field in changes and changes[field] is None:
            raise HTTPException(
                status_code=422,
                detail="A field that was sent is empty. Nothing was changed.",
            )


# ---------------------------------------------------------
# 1. List (active and inactive, with their types)
# ---------------------------------------------------------

@router.get("", response_model=List[PaymentMethodOut])
async def list_payment_masters(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(ADMIN_ROLES)),
):
    methods_res = await db.execute(
        select(PaymentMethodMaster).order_by(
            PaymentMethodMaster.sort_order.asc(), PaymentMethodMaster.code.asc()
        )
    )
    types_res = await db.execute(
        select(PaymentTypeMaster).order_by(
            PaymentTypeMaster.sort_order.asc(), PaymentTypeMaster.id.asc()
        )
    )
    types_by_method: Dict[str, List[PaymentTypeMaster]] = {}
    for t in types_res.scalars().all():
        types_by_method.setdefault(t.method_code, []).append(t)
    return [
        _method_out(m, types_by_method.get(m.code, []))
        for m in methods_res.scalars().all()
    ]


# ---------------------------------------------------------
# 2. Payment methods
# ---------------------------------------------------------

@router.post("/methods", status_code=201, response_model=PaymentMethodOut)
async def create_payment_method(
    payload: PaymentMethodCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(ADMIN_ROLES)),
):
    code = payload.code
    try:
        _refuse_refund_method_off(code, payload.is_active)
        reference_label = _check_reference(payload.requires_reference, payload.reference_label)
        await _ensure_method_label_free(db, payload.label)
        existing = await db.get(PaymentMethodMaster, code)
        if existing is not None:
            raise HTTPException(
                status_code=409,
                detail=f"Payment method {code} already exists. Nothing was changed.",
            )
        method = PaymentMethodMaster(
            code=code,
            label=payload.label,
            requires_reference=payload.requires_reference,
            reference_label=reference_label,
            is_active=payload.is_active,
            sort_order=payload.sort_order,
        )
        db.add(method)
        await db.flush()
        await _audit(db, current_user, f"Payment method {code} created: {payload.label}")
        response = _method_out(method, [])
        await db.commit()
    except HTTPException:
        await db.rollback()
        raise
    except IntegrityError:
        await db.rollback()
        logger.exception("Payment method create conflict for %s", code)
        raise HTTPException(
            status_code=409,
            detail="Another change was saved at the same time. Nothing was changed. Please refresh and try again.",
        )
    except Exception:
        await db.rollback()
        logger.exception("Payment method create failed for %s", code)
        raise HTTPException(
            status_code=500,
            detail="The payment method could not be saved. Nothing was changed. Please try again.",
        )
    return response


@router.patch("/methods/{code}", response_model=PaymentMethodOut)
async def update_payment_method(
    code: str,
    payload: PaymentMethodUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(ADMIN_ROLES)),
):
    """
    Changes only the fields that were sent. The code is locked and cannot be sent.
    Turning a method off does not touch old ledger rows. They keep the code and the type copy they were saved with.
    """
    changes = payload.model_dump(exclude_unset=True)
    _refuse_empty_fields(changes, ("label", "requires_reference", "is_active", "sort_order"))
    try:
        method = await _method_or_404(db, code, lock=True)

        new_label = changes.get("label", method.label)
        new_active = changes.get("is_active", method.is_active)
        new_requires = changes.get("requires_reference", method.requires_reference)
        new_reference_label = _check_reference(
            new_requires,
            changes.get("reference_label", method.reference_label),
        )

        _refuse_refund_method_off(code, new_active)
        if "label" in changes:
            await _ensure_method_label_free(db, new_label, exclude_code=code)

        method.label = new_label
        method.requires_reference = bool(new_requires)
        method.reference_label = new_reference_label
        method.is_active = bool(new_active)
        method.sort_order = changes.get("sort_order", method.sort_order)

        if changes:
            await _audit(
                db,
                current_user,
                f"Payment method {code} updated: {_changes_text(changes)}",
            )
        await db.flush()
        types = await _load_types(db, code)
        response = _method_out(method, types)
        await db.commit()
    except HTTPException:
        await db.rollback()
        raise
    except IntegrityError:
        await db.rollback()
        logger.exception("Payment method update conflict for %s", code)
        raise HTTPException(
            status_code=409,
            detail="Another change was saved at the same time. Nothing was changed. Please refresh and try again.",
        )
    except Exception:
        await db.rollback()
        logger.exception("Payment method update failed for %s", code)
        raise HTTPException(
            status_code=500,
            detail="The payment method could not be saved. Nothing was changed. Please try again.",
        )
    return response


# ---------------------------------------------------------
# 3. Payment types (under one method)
# ---------------------------------------------------------

@router.post("/methods/{code}/types", status_code=201, response_model=PaymentMethodOut)
async def create_payment_type(
    code: str,
    payload: PaymentTypeCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(ADMIN_ROLES)),
):
    try:
        method = await _method_or_404(db, code, lock=True)
        await _ensure_type_label_free(db, code, payload.label)
        row = PaymentTypeMaster(
            method_code=code,
            label=payload.label,
            is_active=True,
            sort_order=payload.sort_order,
        )
        db.add(row)
        await db.flush()
        await _audit(db, current_user, f"Payment type added to {code}: {payload.label}")
        types = await _load_types(db, code)
        response = _method_out(method, types)
        await db.commit()
    except HTTPException:
        await db.rollback()
        raise
    except IntegrityError:
        await db.rollback()
        logger.exception("Payment type create conflict for %s", code)
        raise HTTPException(
            status_code=409,
            detail="Another change was saved at the same time. Nothing was changed. Please refresh and try again.",
        )
    except Exception:
        await db.rollback()
        logger.exception("Payment type create failed for %s", code)
        raise HTTPException(
            status_code=500,
            detail="The payment type could not be saved. Nothing was changed. Please try again.",
        )
    return response


@router.patch("/methods/{code}/types/{type_id}", response_model=PaymentMethodOut)
async def update_payment_type(
    code: str,
    type_id: int,
    payload: PaymentTypeUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(ADMIN_ROLES)),
):
    """
    Renames, turns on or off, or reorders a type. Nothing is deleted.
    Old ledger rows keep the type label they were saved with.
    """
    changes = payload.model_dump(exclude_unset=True)
    _refuse_empty_fields(changes, ("label", "is_active", "sort_order"))
    try:
        method = await _method_or_404(db, code, lock=True)
        row = await _type_or_404(db, code, type_id, lock=True)

        if "label" in changes:
            await _ensure_type_label_free(db, code, changes["label"], exclude_id=type_id)
            row.label = changes["label"]
        if "is_active" in changes:
            row.is_active = bool(changes["is_active"])
        if "sort_order" in changes:
            row.sort_order = changes["sort_order"]

        if changes:
            await _audit(
                db,
                current_user,
                f"Payment type {row.id} on {code} updated: {_changes_text(changes)}",
            )
        await db.flush()
        types = await _load_types(db, code)
        response = _method_out(method, types)
        await db.commit()
    except HTTPException:
        await db.rollback()
        raise
    except IntegrityError:
        await db.rollback()
        logger.exception("Payment type update conflict for %s/%s", code, type_id)
        raise HTTPException(
            status_code=409,
            detail="Another change was saved at the same time. Nothing was changed. Please refresh and try again.",
        )
    except Exception:
        await db.rollback()
        logger.exception("Payment type update failed for %s/%s", code, type_id)
        raise HTTPException(
            status_code=500,
            detail="The payment type could not be saved. Nothing was changed. Please try again.",
        )
    return response