import logging
from typing import Annotated, Any, Dict, List, Optional


from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from pydantic.alias_generators import to_camel
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession


from app.core.database import get_db
from app.core.security import require_roles
from app.models.custom_billing import CustomBillingItem
from app.models.domain import AuditLog, User, utc_now_naive


logger = logging.getLogger("nobicare.custom_billing")


router = APIRouter(prefix="/api/ops/custom-billing", tags=["Custom Billing"])


# Admin manages the list. Receptionist only reads the active items, to pick them on a bill.
ADMIN_ROLES = ["admin"]
BILLING_PICK_ROLES = ["receptionist"]


ItemName = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=100),
]
DefaultPrice = Annotated[float, Field(ge=0, le=999999.99)]


# ---------------------------------------------------------
# Request and response models
# ---------------------------------------------------------


class _CamelOut(BaseModel):
    """Responses go out in camelCase, the same as the other routers."""

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
    )


class _CamelInput(BaseModel):
    """
    Requests come in as camelCase. Unknown fields are refused, so a request
    that sends a field that does not exist gets a 422.
    """

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
        extra="forbid",
    )


class CustomItemOut(_CamelOut):
    id: int
    item_name: str
    default_price: float
    is_active: bool
    updated_at: Optional[str] = None


class CustomItemCreate(_CamelInput):
    item_name: ItemName
    default_price: DefaultPrice


class CustomItemUpdate(_CamelInput):
    # Only fields that are sent are changed (the router uses exclude_unset).
    item_name: Optional[ItemName] = None
    default_price: Optional[DefaultPrice] = None
    is_active: Optional[bool] = None


# ---------------------------------------------------------
# Helpers
# ---------------------------------------------------------


def _text(value: Any, default: str = "") -> str:
    if value is None:
        return default
    text = str(value).strip()
    return text or default


def _round_price(value: float) -> float:
    return round(float(value), 2)


def _item_out(row: CustomBillingItem) -> Dict[str, Any]:
    return {
        "id": row.id,
        "itemName": row.item_name,
        "defaultPrice": float(row.default_price or 0),
        "isActive": bool(row.is_active),
        "updatedAt": (row.updated_at.isoformat() + "Z") if row.updated_at else None,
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


async def _item_or_404(db: AsyncSession, item_id: int, lock: bool = False) -> CustomBillingItem:
    query = select(CustomBillingItem).where(CustomBillingItem.id == item_id)
    if lock:
        query = query.with_for_update()
    row = (await db.execute(query)).scalar_one_or_none()
    if row is None:
        raise HTTPException(
            status_code=404,
            detail="This custom billing item was not found. Nothing was changed.",
        )
    return row


async def _ensure_name_free(
    db: AsyncSession,
    name: str,
    exclude_id: Optional[int] = None,
) -> None:
    """Names are unique across the custom list, ignoring case."""
    query = select(CustomBillingItem.id).where(
        func.lower(CustomBillingItem.item_name) == name.lower(),
    )
    if exclude_id is not None:
        query = query.where(CustomBillingItem.id != exclude_id)
    if (await db.execute(query)).first() is not None:
        raise HTTPException(
            status_code=409,
            detail=f"A custom billing item called '{name}' already exists. Nothing was changed.",
        )


def _refuse_empty_fields(changes: Dict[str, Any]) -> None:
    """Name and default price cannot be cleared, so a field sent as null is refused."""
    if any(value is None for value in changes.values()):
        raise HTTPException(
            status_code=422,
            detail="A field that was sent is empty. Nothing was changed.",
        )


# ---------------------------------------------------------
# 1. List for admin (active and inactive)
# ---------------------------------------------------------


@router.get("", response_model=List[CustomItemOut])
async def list_custom_items(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(ADMIN_ROLES)),
):
    query = select(CustomBillingItem).order_by(CustomBillingItem.item_name.asc())
    result = await db.execute(query)
    return [_item_out(row) for row in result.scalars().all()]


# ---------------------------------------------------------
# 2. Active items for the billing desk (receptionist picks from these)
# ---------------------------------------------------------


@router.get("/active", response_model=List[CustomItemOut])
async def list_active_custom_items(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(BILLING_PICK_ROLES)),
):
    query = (
        select(CustomBillingItem)
        .where(CustomBillingItem.is_active.is_(True))
        .order_by(CustomBillingItem.item_name.asc())
    )
    result = await db.execute(query)
    return [_item_out(row) for row in result.scalars().all()]


# ---------------------------------------------------------
# 3. Create
# ---------------------------------------------------------


@router.post("", status_code=201, response_model=CustomItemOut)
async def create_custom_item(
    payload: CustomItemCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(ADMIN_ROLES)),
):
    try:
        await _ensure_name_free(db, payload.item_name)
        row = CustomBillingItem(
            item_name=payload.item_name,
            default_price=_round_price(payload.default_price),
            is_active=True,
            updated_at=utc_now_naive(),
            updated_by=_text(current_user.full_name, _text(current_user.username, "unknown"))[:150],
        )
        db.add(row)
        await db.flush()
        await _audit(
            db,
            current_user,
            f"Custom billing item {row.id} created: {row.item_name} at {row.default_price}",
        )
        response = _item_out(row)
        await db.commit()
    except HTTPException:
        await db.rollback()
        raise
    except IntegrityError:
        await db.rollback()
        logger.exception("Custom billing item create conflict for %s", payload.item_name)
        raise HTTPException(
            status_code=409,
            detail="Another change was saved at the same time. Nothing was changed. Please refresh and try again.",
        )
    except Exception:
        await db.rollback()
        logger.exception("Custom billing item create failed for %s", payload.item_name)
        raise HTTPException(
            status_code=500,
            detail="The custom billing item could not be saved. Nothing was changed. Please try again.",
        )
    return response


# ---------------------------------------------------------
# 4. Update (rename, default price, on/off). Nothing is deleted.
# ---------------------------------------------------------


@router.patch("/{item_id}", response_model=CustomItemOut)
async def update_custom_item(
    item_id: int,
    payload: CustomItemUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(ADMIN_ROLES)),
):
    """
    Changes only the fields that were sent.
    A default price change affects new bill rows only. Rows already on a bill keep the price they were added at.
    Turning an item off hides it from the billing desk only. Past bills are not touched.
    """
    changes = payload.model_dump(exclude_unset=True)
    _refuse_empty_fields(changes)
    try:
        row = await _item_or_404(db, item_id, lock=True)

        if "item_name" in changes:
            await _ensure_name_free(db, changes["item_name"], exclude_id=row.id)
            row.item_name = changes["item_name"]
        if "default_price" in changes:
            row.default_price = _round_price(changes["default_price"])
        if "is_active" in changes:
            row.is_active = bool(changes["is_active"])

        if changes:
            row.updated_at = utc_now_naive()
            row.updated_by = _text(current_user.full_name, _text(current_user.username, "unknown"))[:150]
            await _audit(
                db,
                current_user,
                f"Custom billing item {row.id} updated: {_changes_text(changes)}",
            )
        await db.flush()
        response = _item_out(row)
        await db.commit()
    except HTTPException:
        await db.rollback()
        raise
    except IntegrityError:
        await db.rollback()
        logger.exception("Custom billing item update conflict for %s", item_id)
        raise HTTPException(
            status_code=409,
            detail="Another change was saved at the same time. Nothing was changed. Please refresh and try again.",
        )
    except Exception:
        await db.rollback()
        logger.exception("Custom billing item update failed for %s", item_id)
        raise HTTPException(
            status_code=500,
            detail="The custom billing item could not be saved. Nothing was changed. Please try again.",
        )
    return response