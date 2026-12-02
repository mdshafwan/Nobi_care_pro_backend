from datetime import datetime

from sqlalchemy import DateTime, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base
from app.models.domain import utc_now_naive


class SymptomCheck(Base):
    """
    One row per symptom check run by a logged-in patient.
    Stores only the result (top disease and ESI level), never the symptom list.
    Anonymous checks on /predict are not saved.
    """

    __tablename__ = "symptom_checks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    mrn: Mapped[str] = mapped_column(String(50), index=True)
    patient_user_id: Mapped[str] = mapped_column(String(64), index=True)
    top_disease: Mapped[str] = mapped_column(String(150))
    esi_level: Mapped[str] = mapped_column(String(20))
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=utc_now_naive, index=True
    )