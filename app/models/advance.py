"""
Admission advance tables.
AdmissionAdvanceSetting: one row holding the advance amount that admin sets in System Masters.
AdmissionAdvance: one row per admission that was given an advance at admit time.
Status is DUE until the receptionist collects it (PAID). It becomes SETTLED if the bill
was settled before the advance was paid.
"""
from datetime import datetime
from typing import Optional

from sqlalchemy import DateTime, Float, ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base
from app.models.domain import utc_now_naive


class AdmissionAdvanceSetting(Base):
    __tablename__ = "admission_advance_settings"

    id: Mapped[str] = mapped_column(String(20), primary_key=True)
    amount: Mapped[float] = mapped_column(Float, default=0.0)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now_naive)
    updated_by: Mapped[Optional[str]] = mapped_column(String(150), nullable=True)


class AdmissionAdvance(Base):
    __tablename__ = "admission_advances"

    admission_id: Mapped[str] = mapped_column(
        String(50), ForeignKey("admissions.id"), primary_key=True
    )
    amount: Mapped[float] = mapped_column(Float, default=0.0)
    status: Mapped[str] = mapped_column(String(20), default="DUE", index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now_naive)
    closed_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    closed_by: Mapped[Optional[str]] = mapped_column(String(150), nullable=True)