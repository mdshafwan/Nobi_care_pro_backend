from datetime import datetime, timezone
from typing import Any, Dict, List, Optional


from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column


from app.core.database import Base


def utc_now_naive() -> datetime:
    """
    Current UTC time as a naive datetime.
    Used by the newer tables. asyncpg rejects timezone-aware values
    for TIMESTAMP WITHOUT TIME ZONE columns.
    """
    return datetime.now(timezone.utc).replace(tzinfo=None)


class User(Base):
    __tablename__ = "users"

    # Emails are unique regardless of case. Empty emails (NULL) do not collide.
    __table_args__ = (
        Index("uq_users_email_lower", text("lower(email)"), unique=True),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    staff_or_mrn_id: Mapped[str] = mapped_column(String(50), unique=True, index=True)
    role: Mapped[str] = mapped_column(String(30), index=True)
    username: Mapped[str] = mapped_column(String(100), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    full_name: Mapped[str] = mapped_column(String(150))
    email: Mapped[Optional[str]] = mapped_column(String(150), nullable=True)
    phone: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    department: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    chamber: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    opd_fee: Mapped[float | None] = mapped_column(Float, nullable=True)
    is_on_duty: Mapped[bool] = mapped_column(Boolean, default=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    must_change_password: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class PatientProfile(Base):
    __tablename__ = "patients"

    mrn: Mapped[str] = mapped_column(String(50), primary_key=True, index=True)
    user_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("users.id"), nullable=True)
    full_name: Mapped[str] = mapped_column(String(150))
    phone: Mapped[str] = mapped_column(String(50))
    dob: Mapped[str] = mapped_column(String(30))
    gender: Mapped[str] = mapped_column(String(20))
    blood_group: Mapped[str] = mapped_column(String(10), default="O+")
    allergies: Mapped[List[str]] = mapped_column(JSON, default=list)
    emergency_contact: Mapped[Optional[str]] = mapped_column(String(150), nullable=True)
    # Patient address. Added by a manual SQL step, not by create_all.
    address: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    # Relative or partner, entered at walk-in intake and shown to the doctor.
    attendant_name: Mapped[Optional[str]] = mapped_column(String(150), nullable=True)
    attendant_relation: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    attendant_phone: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    no_prior_visits: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class TokenRequest(Base):
    __tablename__ = "token_requests"

    id: Mapped[str] = mapped_column(String(50), primary_key=True)
    mrn: Mapped[str] = mapped_column(String(50), index=True)
    patient_name: Mapped[str] = mapped_column(String(150))
    phone: Mapped[str] = mapped_column(String(50))
    symptoms: Mapped[str] = mapped_column(Text)
    raw_symptoms: Mapped[List[str]] = mapped_column(JSON, default=list)
    preferred_doctor: Mapped[str] = mapped_column(String(150), default="Auto-Assign Available Duty Physician")
    doctor_assigned: Mapped[Optional[str]] = mapped_column(String(150), nullable=True)
    urgency: Mapped[str] = mapped_column(String(50), default="Routine")
    status: Mapped[str] = mapped_column(String(30), default="PENDING")
    requested_at: Mapped[str] = mapped_column(String(30))
    requested_date: Mapped[str] = mapped_column(String(30))
    notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class OpdQueue(Base):
    __tablename__ = "opd_queue"

    id: Mapped[str] = mapped_column(String(50), primary_key=True)
    token_number: Mapped[str] = mapped_column(String(30), index=True)
    patient_name: Mapped[str] = mapped_column(String(150))
    mrn: Mapped[str] = mapped_column(String(50), index=True)
    doctor_name: Mapped[str] = mapped_column(String(150))
    department: Mapped[str] = mapped_column(String(100))
    chamber: Mapped[str] = mapped_column(String(50))
    fee: Mapped[float] = mapped_column(Float, default=50.0)
    status: Mapped[str] = mapped_column(String(30), default="WAITING")
    priority: Mapped[str] = mapped_column(String(30), default="Routine")
    token_issued_at: Mapped[str] = mapped_column(String(30))
    estimated_time: Mapped[str] = mapped_column(String(30))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class ClinicalEncounter(Base):
    __tablename__ = "encounters"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    mrn: Mapped[str] = mapped_column(String(50), index=True)
    last_doctor_name: Mapped[str] = mapped_column(String(150))
    specialty: Mapped[str] = mapped_column(String(100))
    visit_date: Mapped[str] = mapped_column(String(30))
    facility: Mapped[str] = mapped_column(String(150), default="Nobi Care Metro Hospital")
    visit_source: Mapped[str] = mapped_column(String(20), default="HOSPITAL")
    # One consultation per OPD token. The database rejects a second save on the same token.
    opd_token_id: Mapped[Optional[str]] = mapped_column(
        String(50), ForeignKey("opd_queue.id"), unique=True, nullable=True
    )
    # Set when the consultation was made as part of an admission.
    admission_id: Mapped[Optional[str]] = mapped_column(
        String(50), ForeignKey("admissions.id"), nullable=True, index=True
    )
    vitals: Mapped[Dict[str, Any]] = mapped_column(JSON, default=dict)
    subjective: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    objective: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    assessment: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    plan: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    primary_diagnosis: Mapped[str] = mapped_column(String(255))
    secondary_diagnosis: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    clinical_remarks: Mapped[str] = mapped_column(Text)
    prescriptions: Mapped[List[Dict[str, str]]] = mapped_column(JSON, default=list)
    # Symptom names picked from the symptom master, stored by original name so they match the checker.
    symptoms: Mapped[List[str]] = mapped_column(JSON, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class PatientVital(Base):
    """
    One vitals reading. Recorded by a doctor during a consultation, at admission, or on the ward.
    Every value is optional. A value that was not measured stays empty. It is never filled with a default.
    Units: blood_sugar in mg/dL, temperature in Fahrenheit.
    blood_sugar_type is FASTING or RANDOM.
    """

    __tablename__ = "patient_vitals"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    mrn: Mapped[str] = mapped_column(String(50), index=True)
    # Set when the reading was taken on an admission (ward round or admit step).
    admission_id: Mapped[Optional[str]] = mapped_column(
        String(50), ForeignKey("admissions.id"), nullable=True, index=True
    )
    systolic: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    diastolic: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    heart_rate: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    spo2: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    blood_sugar: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    blood_sugar_type: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    temperature: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    notes: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    recorded_by: Mapped[Optional[str]] = mapped_column(String(150), nullable=True)
    recorded_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class Prescription(Base):
    __tablename__ = "prescriptions"

    id: Mapped[str] = mapped_column(String(50), primary_key=True)
    mrn: Mapped[str] = mapped_column(String(50), index=True)
    encounter_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    item_type: Mapped[str] = mapped_column(String(20), default="MEDICINE")
    medication_name: Mapped[str] = mapped_column(String(150))
    dosage: Mapped[str] = mapped_column(String(50))
    route: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    frequency: Mapped[str] = mapped_column(String(50))
    meal: Mapped[str] = mapped_column(String(50), default="After Food")
    instructions: Mapped[str] = mapped_column(String(255), default="Take orally")
    prescribed_by: Mapped[str] = mapped_column(String(150), default="Dr. Sarah Jenkins, MD")
    status: Mapped[str] = mapped_column(String(30), default="active")
    taken_today: Mapped[bool] = mapped_column(Boolean, default=False)
    adherence_score: Mapped[int] = mapped_column(Integer, default=100)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class HospitalWard(Base):
    """
    A ward that holds beds. A ward with no beds can exist.
    name is the label used on beds and on admissions. It is unique regardless of case.
    Beds still store the ward name as text, so admissions keep their own copy of the ward name.
    """

    __tablename__ = "hospital_wards"

    __table_args__ = (
        Index("uq_hospital_wards_name_lower", text("lower(name)"), unique=True),
    )

    id: Mapped[str] = mapped_column(String(50), primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now_naive)


class HospitalBed(Base):
    __tablename__ = "hospital_beds"

    id: Mapped[str] = mapped_column(String(50), primary_key=True)
    ward_name: Mapped[str] = mapped_column(String(100))
    bed_number: Mapped[str] = mapped_column(String(50), unique=True)
    bed_type: Mapped[str] = mapped_column(String(50))
    status: Mapped[str] = mapped_column(String(30), default="VACANT")
    current_patient_mrn: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    current_patient_name: Mapped[Optional[str]] = mapped_column(String(150), nullable=True)
    daily_rate: Mapped[float] = mapped_column(Float, default=150.0)


class InpatientAdmission(Base):
    __tablename__ = "admissions"

    # Only one active admission per bed, and only one active admission per patient.
    # The database enforces both, even if two requests race.
    __table_args__ = (
        Index(
            "uq_admissions_one_active_per_bed",
            "bed_id",
            unique=True,
            postgresql_where=text("is_active = true"),
        ),
        Index(
            "uq_admissions_one_active_per_mrn",
            "mrn",
            unique=True,
            postgresql_where=text("is_active = true"),
        ),
    )

    id: Mapped[str] = mapped_column(String(50), primary_key=True)
    mrn: Mapped[str] = mapped_column(String(50), index=True)
    bed_id: Mapped[Optional[str]] = mapped_column(String(50), ForeignKey("hospital_beds.id"), nullable=True)
    # The OPD token this admission closed. Admission closes the token in one step.
    opd_token_id: Mapped[Optional[str]] = mapped_column(String(50), ForeignKey("opd_queue.id"), nullable=True)
    ward: Mapped[str] = mapped_column(String(100))
    bed_number: Mapped[str] = mapped_column(String(50))
    attending_physician: Mapped[str] = mapped_column(String(150))
    admitted_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    discharged_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    recovery_status: Mapped[str] = mapped_column(String(100), default="Recovered & Released")
    diagnosis: Mapped[str] = mapped_column(String(255))
    is_active: Mapped[bool] = mapped_column(Boolean, default=False)
    # Daily bed rate, copied from the bed at admission. A later rate change does not change this bill.
    bed_daily_rate: Mapped[float] = mapped_column(Float, default=0.0)
    # Set when the bill is settled (after discharge). A settled bill cannot change.
    bill_settled_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    bill_settled_by: Mapped[Optional[str]] = mapped_column(String(150), nullable=True)


class LabReport(Base):
    __tablename__ = "lab_reports"

    id: Mapped[str] = mapped_column(String(50), primary_key=True)
    mrn: Mapped[str] = mapped_column(String(50), index=True)
    admission_id: Mapped[Optional[str]] = mapped_column(
        String(50), ForeignKey("admissions.id"), nullable=True, index=True
    )
    patient_name: Mapped[str] = mapped_column(String(150))
    test_name: Mapped[str] = mapped_column(String(150))
    collection_date: Mapped[str] = mapped_column(String(30))
    file_path: Mapped[str] = mapped_column(String(255))
    status: Mapped[str] = mapped_column(String(30), default="PROCESSING")
    biomarkers: Mapped[List[Dict[str, Any]]] = mapped_column(JSON, default=list)
    # On FAILED, this holds the reason shown to the patient. The response field is named message.
    ai_summary: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # Full OCR / PDF text, so the page can show what was read.
    raw_text: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # Kept in the database. Not returned to the page any more.
    has_critical: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class PaymentMethodMaster(Base):
    """
    Payment methods offered at the billing desk (Cash, Cheque, Card).
    code is the stable key stored on ledger rows. label is what the desk sees.
    requires_reference: the desk must enter a reference (cheque number, transaction ID) before saving.
    reference_label: the name of that reference on screen.
    """

    __tablename__ = "payment_methods"

    code: Mapped[str] = mapped_column(String(20), primary_key=True)
    label: Mapped[str] = mapped_column(String(50))
    requires_reference: Mapped[bool] = mapped_column(Boolean, default=False)
    reference_label: Mapped[Optional[str]] = mapped_column(String(60), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    sort_order: Mapped[int] = mapped_column(Integer, default=0)


class PaymentTypeMaster(Base):
    """
    Payment types under one payment method. Card can have many types
    (Axis Debit Card, Indian Debit Card, ICICI Credit Card).
    A method with no active types takes no type (Cash, Cheque).
    """

    __tablename__ = "payment_types"

    __table_args__ = (
        UniqueConstraint("method_code", "label", name="uq_payment_type_per_method"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    method_code: Mapped[str] = mapped_column(String(20), ForeignKey("payment_methods.code"), index=True)
    label: Mapped[str] = mapped_column(String(100))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    sort_order: Mapped[int] = mapped_column(Integer, default=0)


class FinancialLedger(Base):
    __tablename__ = "financial_ledger"

    id: Mapped[str] = mapped_column(String(50), primary_key=True)
    mrn: Mapped[str] = mapped_column(String(50), index=True)
    # Set on bill rows: admission deposits, settlements and refunds.
    # OPD consultation fees leave this empty. They belong to a token, not an admission.
    admission_id: Mapped[Optional[str]] = mapped_column(
        String(50), ForeignKey("admissions.id"), nullable=True, index=True
    )
    # Set on OPD bill rows: the token the settlement belongs to.
    opd_token_id: Mapped[Optional[str]] = mapped_column(
        String(50), ForeignKey("opd_queue.id"), nullable=True, index=True
    )
    patient_name: Mapped[str] = mapped_column(String(150))
    transaction_type: Mapped[str] = mapped_column(String(100))
    amount: Mapped[float] = mapped_column(Float)
    # Payment method code from payment_methods (CASH, CHEQUE, CARD).
    payment_method: Mapped[str] = mapped_column(String(50), default="CASH")
    # Payment type name, copied from payment_types at settlement (for example "Axis Debit Card").
    # Empty when the method has no types. A copy, so history stays the same if the master changes.
    payment_type: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    # Reference for methods that require one (cheque number, transaction ID). Empty for cash.
    reference: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    status: Mapped[str] = mapped_column(String(30), default="PAID")
    # Reason for a manual income or expense entry. Empty for billing rows.
    note: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    # Full name of the staff member who took the payment. Empty on rows saved before this column existed.
    recorded_by: Mapped[Optional[str]] = mapped_column(String(150), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class AuditLog(Base):
    __tablename__ = "audit_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    actor_id: Mapped[str] = mapped_column(String(50))
    role: Mapped[str] = mapped_column(String(30))
    action: Mapped[str] = mapped_column(String(255))
    ip_address: Mapped[str] = mapped_column(String(50), default="127.0.0.1")
    timestamp: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class PriceItem(Base):
    """Charge per unit for medicines, injections, IV fluids and tests. Edited without code changes."""

    __tablename__ = "price_list"

    __table_args__ = (
        UniqueConstraint("item_type", "item_name", name="uq_price_item"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    item_type: Mapped[str] = mapped_column(String(20), index=True)  # MEDICINE, INJECTION, IV_FLUID, TEST
    item_name: Mapped[str] = mapped_column(String(150))
    unit: Mapped[str] = mapped_column(String(50))  # e.g. "per tablet", "per bottle", "per dose", "per test"
    unit_price: Mapped[float] = mapped_column(Float)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now_naive)


class AdmissionOrder(Base):
    """
    One row per order on an admission. Orders are stopped, never deleted.
    The charge is saved with the order. unit_price is copied at order time,
    so later price changes do not change past bills.

    billing_removed marks a line the receptionist took off the bill (returned, not taken,
    or brought from outside). The row stays. Removal does not change the order status.
    """

    __tablename__ = "admission_orders"

    id: Mapped[str] = mapped_column(String(50), primary_key=True)
    admission_id: Mapped[str] = mapped_column(String(50), ForeignKey("admissions.id"), index=True)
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
    status: Mapped[str] = mapped_column(String(20), default="ACTIVE")  # ACTIVE or STOPPED
    ordered_by: Mapped[str] = mapped_column(String(150))
    ordered_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now_naive)
    stopped_by: Mapped[Optional[str]] = mapped_column(String(150), nullable=True)
    stopped_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    # For TEST orders: the pending lab report this order created.
    lab_report_id: Mapped[Optional[str]] = mapped_column(
        String(50), ForeignKey("lab_reports.id"), nullable=True
    )
    # Billing removal (see class note). Set by the receptionist, with a required reason.
    billing_removed: Mapped[bool] = mapped_column(Boolean, default=False)
    billing_removed_by: Mapped[Optional[str]] = mapped_column(String(150), nullable=True)
    billing_removed_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    billing_removed_reason: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)


class DiseaseMaster(Base):
    """
    Diseases from the symptom checker dataset (41 rows).
    original_name is kept exactly as the checker's model uses it. display_name is cleaned for screens.
    icd10_code stays empty until a person has verified it. Only diseases with a code can be picked as a diagnosis.
    """

    __tablename__ = "disease_master"

    __table_args__ = (
        UniqueConstraint("original_name", name="uq_disease_original_name"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    original_name: Mapped[str] = mapped_column(String(150))
    display_name: Mapped[str] = mapped_column(String(150))
    precaution_1: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    precaution_2: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    precaution_3: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    precaution_4: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    icd10_code: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)


class SymptomMaster(Base):
    """
    Symptoms from the symptom checker dataset header row.
    original_name is kept exactly as the checker's model uses it. display_name is cleaned for screens.
    """

    __tablename__ = "symptom_master"

    __table_args__ = (
        UniqueConstraint("original_name", name="uq_symptom_original_name"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    original_name: Mapped[str] = mapped_column(String(150))
    display_name: Mapped[str] = mapped_column(String(150))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)