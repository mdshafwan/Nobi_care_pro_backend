from datetime import datetime
from typing import Optional

from sqlalchemy import Boolean, DateTime, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base
from app.models.domain import utc_now_naive


AI_ROLES = ("receptionist", "doctor", "patient")


class AiServiceSettings(Base):
    __tablename__ = "ai_service_settings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    base_url: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utc_now_naive)
    updated_by: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)


class AiRoleKey(Base):
    __tablename__ = "ai_role_keys"

    role: Mapped[str] = mapped_column(String(20), primary_key=True)
    encrypted_key: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    key_last4: Mapped[Optional[str]] = mapped_column(String(4), nullable=True)
    is_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utc_now_naive)
    updated_by: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)