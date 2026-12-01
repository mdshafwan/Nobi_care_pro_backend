"""
OPD visit billing tables.

OpdOrder: medicines, injections, IV fluids and tests suggested by the doctor during an OPD consultation.
OpdVisitBill: one row per OPD token once its visit bill is settled.
If the token becomes an admission, its OPD orders are billed on the admission bill instead.
"""
from datetime import datetime
from typing import Optional

from sqlalchemy import Boolean, DateTime, Float, ForeignKey, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base
from app.models.domain import utc_now_naive


class OpdOrder(Base):
    __tablename__ = "opd_orders"

    id: Mapped[str] = mapped_column(String(50), primary_key=True)
    opd_token_id: Mapped[str] = mapped_column(String(50), ForeignKey("opd_queue.id"), index=True)
    mrn: Mapped[str] = mapped_column(String(50), index=True)
    order_type: Mapped[str] = mapped_column(String(20))  # MEDICINE, INJECTION, IV_FLUID, TEST
    item_name: Mapped[str] = mapped_column(String(150))
    dose: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    route: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)  # IV, IM, SC for injections
    frequency: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    duration_days: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    instructions: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    quantity: Mapped[int] = mapped_column(Integer, default=1)
    unit_price: Mapped[float] = mapped_column(Float)
    total_amount: Mapped[float] = mapped_column(Float)
    ordered_by: Mapped[str] = mapped_column(String(150))
    ordered_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now_naive)
    # For TEST orders: the pending lab report this order created.
    lab_report_id: Mapped[Optional[str]] = mapped_column(
        String(50), ForeignKey("lab_reports.id"), nullable=True
    )
    # Billing removal. Set by the receptionist, with a required reason.
    billing_removed: Mapped[bool] = mapped_column(Boolean, default=False)
    billing_removed_by: Mapped[Optional[str]] = mapped_column(String(150), nullable=True)
    billing_removed_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    billing_removed_reason: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)


class OpdVisitBill(Base):
    """Written once, when the OPD visit bill is settled. Its existence means the visit is closed for billing."""

    __tablename__ = "opd_visit_bills"

    opd_token_id: Mapped[str] = mapped_column(String(50), ForeignKey("opd_queue.id"), primary_key=True)
    settled_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now_naive)
    settled_by: Mapped[str] = mapped_column(String(150))