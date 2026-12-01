import logging
from typing import Annotated, Any, Dict, List, Literal, Optional


from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from pydantic.alias_generators import to_camel
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession


from app.core.database import get_db
from app.core.security import require_roles
from app.models.domain import AuditLog, PriceItem, User, utc_now_naive


logger = logging.getLogger("nobicare.price_masters")


router = APIRouter(prefix="/api/ops/price-masters", tags=["Price Masters"])


ADMIN_ROLES = ["admin", "super_admin"]
ITEM_TYPES = {"MEDICINE", "INJECTION", "IV_FLUID", "TEST"}
CREATABLE_TYPES = {"MEDICINE", "INJECTION", "IV_FLUID"}
# TEST names and units are fixed. Admin can change only the price and on/off for tests.
FIXED_TYPES = {"TEST"}


ItemName = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=100),
]
ItemUnit = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=30),
]
UnitPrice = Annotated[float, Field(ge=0, le=999999.99)]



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
    that tries to change a locked field (for example the item type) gets a 422.
    """


    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
        extra="forbid",
    )



class PriceItemOut(_CamelOut):
    id: int
    item_type: str
    item_name: str
    unit: str
    unit_price: float
    is_active: bool
    updated_at: Optional[str] = None



class PriceItemCreate(_CamelInput):
    # TEST is not in this list on purpose. Tests are created by the system, not by admin.
    item_type: Literal["MEDICINE", "INJECTION", "IV_FLUID"]
    item_name: ItemName
    unit: ItemUnit
    unit_price: UnitPrice



class PriceItemUpdate(_CamelInput):
    # No item_type field on purpose. Sending it returns 422.
    # Only fields that are sent are changed (the router uses exclude_unset).
    item_name: Optional[ItemName] = None
    unit: Optional[ItemUnit] = None
    unit_price: Optional[UnitPrice] = None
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



def _item_out(row: PriceItem) -> Dict[str, Any]:
    return {
        "id": row.id,
        "itemType": row.item_type,
        "itemName": row.item_name,
        "unit": row.unit,
        "unitPrice": float(row.unit_price or 0),
        "isActive": bool(row.is_active),
        "updatedAt": row.updated_at.isoformat() if row.updated_at else None,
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



async def _item_or_404(db: AsyncSession, item_id: int, lock: bool = False) -> PriceItem:
    query = select(PriceItem).where(PriceItem.id == item_id)
    if lock:
        query = query.with_for_update()
    row = (await db.execute(query)).scalar_one_or_none()
    if row is None:
        raise HTTPException(
            status_code=404,
            detail="This price item was not found. Nothing was changed.",
        )
    return row



async def _ensure_name_free(
    db: AsyncSession,
    item_type: str,
    name: str,
    exclude_id: Optional[int] = None,
) -> None:
    """Names are unique within one item type, ignoring case."""
    query = select(PriceItem.id).where(
        PriceItem.item_type == item_type,
        func.lower(PriceItem.item_name) == name.lower(),
    )
    if exclude_id is not None:
        query = query.where(PriceItem.id != exclude_id)
    if (await db.execute(query)).first() is not None:
        raise HTTPException(
            status_code=409,
            detail=f"A {item_type.replace('_', ' ').lower()} called '{name}' already exists. Nothing was changed.",
        )



def _refuse_empty_fields(changes: Dict[str, Any]) -> None:
    """Every field on a price item is required, so a field sent as null is refused."""
    if any(value is None for value in changes.values()):
        raise HTTPException(
            status_code=422,
            detail="A field that was sent is empty. Nothing was changed.",
        )



# ---------------------------------------------------------
# 1. List (active and inactive)
# ---------------------------------------------------------


@router.get("", response_model=List[PriceItemOut])
async def list_price_items(
    item_type: Optional[str] = Query(default=None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(ADMIN_ROLES)),
):
    query = select(PriceItem)
    if item_type is not None:
        wanted = _text(item_type).upper()
        if wanted not in ITEM_TYPES:
            raise HTTPException(status_code=422, detail="Unknown item type.")
        query = query.where(PriceItem.item_type == wanted)
    query = query.order_by(PriceItem.item_type.asc(), PriceItem.item_name.asc())
    result = await db.execute(query)
    return [_item_out(row) for row in result.scalars().all()]



# ---------------------------------------------------------
# 2. Create (medicine, injection, IV fluid only)
# ---------------------------------------------------------


@router.post("", status_code=201, response_model=PriceItemOut)
async def create_price_item(
    payload: PriceItemCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(ADMIN_ROLES)),
):
    try:
        await _ensure_name_free(db, payload.item_type, payload.item_name)
        row = PriceItem(
            item_type=payload.item_type,
            item_name=payload.item_name,
            unit=payload.unit,
            unit_price=_round_price(payload.unit_price),
            is_active=True,
            updated_at=utc_now_naive(),
        )
        db.add(row)
        await db.flush()
        await _audit(
            db,
            current_user,
            f"Price item {row.id} created: {row.item_type} {row.item_name} at {row.unit_price}",
        )
        response = _item_out(row)
        await db.commit()
    except HTTPException:
        await db.rollback()
        raise
    except IntegrityError:
        await db.rollback()
        logger.exception("Price item create conflict for %s", payload.item_name)
        raise HTTPException(
            status_code=409,
            detail="Another change was saved at the same time. Nothing was changed. Please refresh and try again.",
        )
    except Exception:
        await db.rollback()
        logger.exception("Price item create failed for %s", payload.item_name)
        raise HTTPException(
            status_code=500,
            detail="The price item could not be saved. Nothing was changed. Please try again.",
        )
    return response



# ---------------------------------------------------------
# 3. Update (rename, unit, price, on/off). Nothing is deleted.
# ---------------------------------------------------------


@router.patch("/{item_id}", response_model=PriceItemOut)
async def update_price_item(
    item_id: int,
    payload: PriceItemUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(ADMIN_ROLES)),
):
    """
    Changes only the fields that were sent.
    A price change affects new orders only. Each saved order keeps the unit price it was placed at.
    Turning an item off hides it from new picks only. Past bills are not touched.
    """
    changes = payload.model_dump(exclude_unset=True)
    _refuse_empty_fields(changes)
    try:
        row = await _item_or_404(db, item_id, lock=True)


        if row.item_type in FIXED_TYPES and ("item_name" in changes or "unit" in changes):
            raise HTTPException(
                status_code=422,
                detail="Test names and units are fixed. You can change the price or turn a test on or off. Nothing was changed.",
            )


        if "item_name" in changes:
            await _ensure_name_free(db, row.item_type, changes["item_name"], exclude_id=row.id)
            row.item_name = changes["item_name"]
        if "unit" in changes:
            row.unit = changes["unit"]
        if "unit_price" in changes:
            row.unit_price = _round_price(changes["unit_price"])
        if "is_active" in changes:
            row.is_active = bool(changes["is_active"])


        if changes:
            row.updated_at = utc_now_naive()
            await _audit(
                db,
                current_user,
                f"Price item {row.id} ({row.item_type}) updated: {_changes_text(changes)}",
            )
        await db.flush()
        response = _item_out(row)
        await db.commit()
    except HTTPException:
        await db.rollback()
        raise
    except IntegrityError:
        await db.rollback()
        logger.exception("Price item update conflict for %s", item_id)
        raise HTTPException(
            status_code=409,
            detail="Another change was saved at the same time. Nothing was changed. Please refresh and try again.",
        )
    except Exception:
        await db.rollback()
        logger.exception("Price item update failed for %s", item_id)
        raise HTTPException(
            status_code=500,
            detail="The price item could not be saved. Nothing was changed. Please try again.",
        )
    return response