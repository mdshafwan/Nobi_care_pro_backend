"""
Custom billing items: the admin list of extra charges the receptionist can add to a bill.
Each item has a name and a default price. On a bill, the row starts at the default price and
the receptionist can change that price. The name is copied as listed and cannot be changed on the bill.
Nothing is deleted. Turn an item off with is_active = False.
Names are unique ignoring case. The router checks this when an item is added or renamed.
"""
from datetime import datetime
from typing import Optional


from sqlalchemy import Boolean, DateTime, Float, Integer, String
from sqlalchemy.orm import Mapped, mapped_column


from app.core.database import Base
from app.models.domain import utc_now_naive



class CustomBillingItem(Base):
    __tablename__ = "custom_billing_items"


    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    item_name: Mapped[str] = mapped_column(String(100), nullable=False)
    default_price: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, index=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now_naive)
    updated_by: Mapped[Optional[str]] = mapped_column(String(150), nullable=True)