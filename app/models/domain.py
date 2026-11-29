from datetime import datetime
from typing import List, Optional, Dict, Any
from sqlalchemy import String, Integer, Float, Boolean, DateTime, Text, JSON, ForeignKey
from sqlalchemy.orm import Mapped, mapped_column
from app.core.database import Base


class User(Base):
    __tablename__ = "users"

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
    opd_fee: Mapped[float] = mapped_column(Float, default=50.0)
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
    vitals: Mapped[Dict[str, Any]] = mapped_column(JSON, default=dict)
    primary_diagnosis: Mapped[str] = mapped_column(String(255))
    secondary_diagnosis: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    clinical_remarks: Mapped[str] = mapped_column(Text)
    prescriptions: Mapped[List[Dict[str, str]]] = mapped_column(JSON, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class PatientVital(Base):
    __tablename__ = "patient_vitals"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    mrn: Mapped[str] = mapped_column(String(50), index=True)
    systolic: Mapped[int] = mapped_column(Integer)
    diastolic: Mapped[int] = mapped_column(Integer)
    heart_rate: Mapped[int] = mapped_column(Integer)
    spo2: Mapped[int] = mapped_column(Integer, default=98)
    blood_sugar: Mapped[float] = mapped_column(Float, default=98.0)
    temperature: Mapped[float] = mapped_column(Float, default=98.6)
    notes: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    recorded_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class Prescription(Base):
    __tablename__ = "prescriptions"

    id: Mapped[str] = mapped_column(String(50), primary_key=True)
    mrn: Mapped[str] = mapped_column(String(50), index=True)
    encounter_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    medication_name: Mapped[str] = mapped_column(String(150))
    dosage: Mapped[str] = mapped_column(String(50))
    frequency: Mapped[str] = mapped_column(String(50))
    meal: Mapped[str] = mapped_column(String(50), default="After Food")
    instructions: Mapped[str] = mapped_column(String(255), default="Take orally")
    prescribed_by: Mapped[str] = mapped_column(String(150), default="Dr. Sarah Jenkins, MD")
    status: Mapped[str] = mapped_column(String(30), default="active")
    taken_today: Mapped[bool] = mapped_column(Boolean, default=False)
    adherence_score: Mapped[int] = mapped_column(Integer, default=100)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class InpatientAdmission(Base):
    __tablename__ = "admissions"

    id: Mapped[str] = mapped_column(String(50), primary_key=True)
    mrn: Mapped[str] = mapped_column(String(50), index=True)
    ward: Mapped[str] = mapped_column(String(100))
    bed_number: Mapped[str] = mapped_column(String(50))
    attending_physician: Mapped[str] = mapped_column(String(150))
    admitted_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    discharged_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    recovery_status: Mapped[str] = mapped_column(String(100), default="Recovered & Released")
    diagnosis: Mapped[str] = mapped_column(String(255))
    is_active: Mapped[bool] = mapped_column(Boolean, default=False)


class LabReport(Base):
    __tablename__ = "lab_reports"

    id: Mapped[str] = mapped_column(String(50), primary_key=True)
    mrn: Mapped[str] = mapped_column(String(50), index=True)
    patient_name: Mapped[str] = mapped_column(String(150))
    test_name: Mapped[str] = mapped_column(String(150))
    collection_date: Mapped[str] = mapped_column(String(30))
    file_path: Mapped[str] = mapped_column(String(255))
    status: Mapped[str] = mapped_column(String(30), default="PROCESSING")
    biomarkers: Mapped[List[Dict[str, Any]]] = mapped_column(JSON, default=list)
    ai_summary: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    has_critical: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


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


class FinancialLedger(Base):
    __tablename__ = "financial_ledger"

    id: Mapped[str] = mapped_column(String(50), primary_key=True)
    mrn: Mapped[str] = mapped_column(String(50), index=True)
    patient_name: Mapped[str] = mapped_column(String(150))
    transaction_type: Mapped[str] = mapped_column(String(100))
    amount: Mapped[float] = mapped_column(Float)
    payment_method: Mapped[str] = mapped_column(String(50), default="Card / Copay")
    status: Mapped[str] = mapped_column(String(30), default="PAID")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class AuditLog(Base):
    __tablename__ = "audit_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    actor_id: Mapped[str] = mapped_column(String(50))
    role: Mapped[str] = mapped_column(String(30))
    action: Mapped[str] = mapped_column(String(255))
    ip_address: Mapped[str] = mapped_column(String(50), default="127.0.0.1")
    timestamp: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)