import base64
import hashlib
import logging
from typing import Optional

from cryptography.fernet import Fernet, InvalidToken
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import get_db
from app.core.security import require_roles
from app.models.ai_settings import AI_ROLES, AiRoleKey, AiServiceSettings
from app.models.domain import AuditLog, User, utc_now_naive


logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/ops", tags=["AI Settings"])

ADMIN_ROLES = ["admin"]

ROLE_LABELS = {
    "receptionist": "Receptionist Chat",
    "doctor": "Doctor Chat",
    "patient": "Patient Chat",
}

BASE_URL_MAX = 255
KEY_MIN = 20
KEY_MAX = 200
GROQ_SUFFIX = "/openai/v1"


class BaseUrlBody(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    base_url: Optional[str] = Field(default=None, alias="baseUrl")


class KeyBody(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    api_key: Optional[str] = Field(default=None, alias="apiKey")


class ToggleBody(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    is_active: bool = Field(alias="isActive")


def _encryption_ready() -> bool:
    return bool(settings.AI_KEY_SECRET)


def _fernet() -> Fernet:
    secret = settings.AI_KEY_SECRET or ""
    if not secret:
        raise HTTPException(
            status_code=500,
            detail="AI_KEY_SECRET is not set in .env. Nothing was saved.",
        )
    digest = hashlib.sha256(secret.encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def _utc_iso(value) -> Optional[str]:
    if value is None:
        return None
    return value.replace(microsecond=0).isoformat() + "Z"


def _check_role(role: str) -> None:
    if role not in AI_ROLES:
        raise HTTPException(status_code=404, detail="Unknown chat role. Nothing was changed.")


def _clean_base_url(raw: Optional[str]) -> Optional[str]:
    value = (raw or "").strip()
    if not value:
        return None
    if len(value) > BASE_URL_MAX:
        raise HTTPException(status_code=422, detail="The address is too long. Nothing was saved.")
    if not value.lower().startswith("https://") or any(ch.isspace() for ch in value):
        raise HTTPException(status_code=422, detail="The address must start with https://. Nothing was saved.")
    value = value.rstrip("/")
    if value.lower().endswith(GROQ_SUFFIX):
        value = value[: -len(GROQ_SUFFIX)]
    return value


def _clean_api_key(raw: Optional[str]) -> str:
    value = (raw or "").strip()
    if not value:
        raise HTTPException(status_code=422, detail="Paste the API key. Nothing was saved.")
    if len(value) < KEY_MIN or len(value) > KEY_MAX or any(ch.isspace() for ch in value):
        raise HTTPException(status_code=422, detail="The API key looks wrong. Nothing was saved.")
    return value


async def _settings_row_or_new(db: AsyncSession) -> AiServiceSettings:
    row = await db.get(AiServiceSettings, 1)
    if row is None:
        row = AiServiceSettings(id=1)
        db.add(row)
    return row


async def _role_row_or_new(db: AsyncSession, role: str) -> AiRoleKey:
    row = await db.get(AiRoleKey, role)
    if row is None:
        row = AiRoleKey(role=role, is_enabled=True)
        db.add(row)
    return row


def _audit(db: AsyncSession, actor: User, action: str) -> None:
    db.add(
        AuditLog(
            actor_id=actor.staff_or_mrn_id or actor.username,
            role=actor.role,
            action=action[:255],
            timestamp=utc_now_naive(),
        )
    )


def _key_payload(row: Optional[AiRoleKey], role: str) -> dict:
    """Shape the admin page expects. Never includes the key itself."""
    if row is None:
        return {
            "role": role,
            "isSet": False,
            "last4": None,
            "isActive": False,
            "updatedAt": None,
        }

    is_set = bool(row.encrypted_key)
    return {
        "role": role,
        "isSet": is_set,
        "last4": row.key_last4 if is_set else None,
        "isActive": bool(is_set and row.is_enabled),
        "updatedAt": _utc_iso(row.updated_at),
    }


async def load_role_api_key(db: AsyncSession, role: str) -> Optional[str]:
    """For the chat service only. Returns the decrypted key, or None if not usable.
    Never send the result to the browser."""
    row = await db.get(AiRoleKey, role)
    if row is None or not row.encrypted_key or not row.is_enabled:
        return None
    if not _encryption_ready():
        return None
    try:
        return _fernet().decrypt(row.encrypted_key.encode("utf-8")).decode("utf-8")
    except InvalidToken:
        logger.error("Stored AI key for %s cannot be decrypted. Check AI_KEY_SECRET.", role)
        return None


async def load_ai_base_url(db: AsyncSession) -> Optional[str]:
    row = await db.get(AiServiceSettings, 1)
    return row.base_url if row is not None else None


@router.get("/ai-settings")
async def get_ai_settings(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(ADMIN_ROLES)),
):
    settings_row = await db.get(AiServiceSettings, 1)
    result = await db.execute(select(AiRoleKey))
    rows = {row.role: row for row in result.scalars().all()}

    return {
        "baseUrl": settings_row.base_url if settings_row is not None else None,
        "encryptionReady": _encryption_ready(),
        "keys": [_key_payload(rows.get(role), role) for role in AI_ROLES],
    }


@router.put("/ai-settings/base-url")
async def save_ai_base_url(
    body: BaseUrlBody,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(ADMIN_ROLES)),
):
    cleaned = _clean_base_url(body.base_url)

    row = await _settings_row_or_new(db)
    row.base_url = cleaned
    row.updated_at = utc_now_naive()
    row.updated_by = current_user.username

    _audit(db, current_user, "AI service address saved" if cleaned else "AI service address cleared")

    try:
        await db.commit()
    except Exception:
        await db.rollback()
        logger.exception("AI service address save failed")
        raise HTTPException(
            status_code=500,
            detail="The AI service address could not be saved. Nothing was changed. Please try again.",
        )

    return {
        "status": "success",
        "message": "The AI service address is saved." if cleaned else "The AI service address is cleared.",
        "baseUrl": cleaned,
    }


@router.put("/ai-keys/{role}")
async def save_ai_key(
    role: str,
    body: KeyBody,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(ADMIN_ROLES)),
):
    _check_role(role)
    key = _clean_api_key(body.api_key)
    fernet = _fernet()

    row = await _role_row_or_new(db, role)
    row.encrypted_key = fernet.encrypt(key.encode("utf-8")).decode("utf-8")
    row.key_last4 = key[-4:]
    row.updated_at = utc_now_naive()
    row.updated_by = current_user.username

    _audit(db, current_user, f"AI key saved for {ROLE_LABELS[role]}")

    try:
        await db.commit()
    except Exception:
        await db.rollback()
        logger.exception("AI key save failed for role %s", role)
        raise HTTPException(
            status_code=500,
            detail="The key could not be saved. Nothing was changed. Please try again.",
        )

    return {
        "status": "success",
        "message": f"The key is saved for {ROLE_LABELS[role]}. Only the last 4 characters show now.",
        "key": _key_payload(row, role),
    }


@router.patch("/ai-keys/{role}")
async def toggle_ai_key(
    role: str,
    body: ToggleBody,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles(ADMIN_ROLES)),
):
    _check_role(role)

    existing = await db.get(AiRoleKey, role)
    if body.is_active and (existing is None or not existing.encrypted_key):
        raise HTTPException(status_code=409, detail="Save a key for this role first. Nothing was changed.")

    row = await _role_row_or_new(db, role)
    row.is_enabled = body.is_active
    row.updated_at = utc_now_naive()
    row.updated_by = current_user.username

    state = "turned on" if body.is_active else "turned off"
    _audit(db, current_user, f"AI key {state} for {ROLE_LABELS[role]}")

    try:
        await db.commit()
    except Exception:
        await db.rollback()
        logger.exception("AI key toggle failed for role %s", role)
        raise HTTPException(
            status_code=500,
            detail="The change could not be saved. Nothing was changed. Please try again.",
        )

    return {
        "status": "success",
        "message": f"{ROLE_LABELS[role]} is {state}.",
        "key": _key_payload(row, role),
    }