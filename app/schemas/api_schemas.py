from datetime import date, datetime
from typing import List, Optional, Dict, Any
from pydantic import BaseModel, ConfigDict, Field, field_validator
from pydantic.alias_generators import to_camel







class CamelModel(BaseModel):
    """
    Base Pydantic Model that automatically maps snake_case (Python)
    to camelCase (React Frontend) in JSON responses and incoming requests.
    """
    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
        from_attributes=True,
    )







# 1. AUTHENTICATION & USER SCHEMAS
class LoginRequest(CamelModel):
    username: str
    password: str







class UserResponse(CamelModel):
    id: int
    staff_or_mrn_id: str
    role: str
    username: str
    full_name: str
    email: Optional[str] = None
    phone: Optional[str] = None
    department: Optional[str] = None
    chamber: Optional[str] = None
    opd_fee: Optional[float] = None
    is_on_duty: Optional[bool] = True







class TokenResponse(CamelModel):
    access_token: str
    token_type: str = "bearer"
    # CHANGED: user is a dict so the login route's extra fields (mrn, bloodGroup, etc.)
    # are not stripped from the response
    role: Optional[str] = None
    user: Dict[str, Any]








# 2. SYMPTOM CHECKER & ML SCHEMAS






class LegacyPredictionRequest(BaseModel):
    """Compatible with your original test script: {"symptoms": ["vomiting", "acidity"]}"""
    symptoms: List[str]







class LegacyPredictionResponse(BaseModel):
    disease: str
    confidence: float







class DifferentialItem(CamelModel):
    disease: str
    confidence: float
    concordance_percent: float







class DifferentialPredictionResponse(CamelModel):
    disease: str
    confidence: float
    top_differentials: List[DifferentialItem]
    esi_level: str
    esi_label: str
    urgency: str
    is_critical: bool
    recommended_department: str
    summary_note: str








# 3. RECEPTIONIST REQUESTS & OPD QUEUE SCHEMAS






class TokenRequestCreate(CamelModel):
    # CHANGED: mrn, patient_name and phone are no longer accepted from the body.
    # The server takes them from the logged-in patient's profile (queue.py).
    # Any identity fields sent by the client are ignored.
    symptoms: str
    raw_symptoms: List[str] = []
    preferred_doctor: str = "Auto-Assign Available Duty Physician"
    urgency: str = "NORMAL"
    notes: Optional[str] = None







class TokenRequestApprove(CamelModel):
    doctor_assigned: str
    department: str = "Internal Medicine"
    chamber: str = "Room 302"
    fee: float = 50.0
    priority: Optional[str] = "Routine"







class TokenRequestOut(CamelModel):
    id: str
    mrn: str
    patient_name: str
    phone: str
    symptoms: str
    raw_symptoms: List[str]
    preferred_doctor: str
    doctor_assigned: Optional[str] = None
    urgency: str
    status: str
    requested_at: str
    requested_date: str
    notes: Optional[str] = None







class OpdQueueOut(CamelModel):
    id: str
    token_number: str
    patient_name: str
    mrn: str
    doctor_name: str
    department: str
    chamber: str
    fee: float
    status: str
    priority: str
    token_issued_at: str
    estimated_time: str







class QueueStatusUpdate(CamelModel):
    status: str  # WAITING, IN_CONSULTATION, COMPLETED, CANCELLED








# 4. CLINICAL ENCOUNTERS & RX SCHEMAS






class PrescriptionItem(CamelModel):
    medication: str
    dosage: str
    duration: str







class EncounterCreate(CamelModel):
    mrn: str
    last_doctor_name: str
    specialty: str = "Internal Medicine"
    visit_date: Optional[str] = None
    facility: str = "Nobi Care Metro Hospital"
    vitals: Dict[str, Any] = {}
    primary_diagnosis: str
    secondary_diagnosis: Optional[str] = ""
    clinical_remarks: str
    prescriptions: List[PrescriptionItem] = []
    queue_token_id: Optional[str] = None  # If provided, marks the queue item as COMPLETED







class EncounterOut(CamelModel):
    id: int
    mrn: str
    last_doctor_name: str
    specialty: str
    visit_date: str
    facility: str
    vitals: Dict[str, Any]
    primary_diagnosis: str
    secondary_diagnosis: Optional[str] = None
    clinical_remarks: str
    prescriptions: List[PrescriptionItem]







# 5. PATIENT INTAKE (RECEPTION PROVISIONING)
class PatientIntakeCreate(CamelModel):
    # Required
    full_name: str
    phone: str
    dob: str  # YYYY-MM-DD. patients.dob is stored as text.
    gender: str





    # Optional demographics
    email: Optional[str] = None
    address: Optional[str] = None
    blood_group: str = "O+"
    allergies: List[str] = []
    emergency_contact: Optional[str] = None





    # Attendant or relative / partner (optional). Saved on the patient profile.
    # Blank values are treated as not given. For a returning patient, blank values
    # leave the existing profile details unchanged.
    attendant_name: Optional[str] = Field(default=None, max_length=150)
    attendant_relation: Optional[str] = Field(default=None, max_length=50)
    attendant_phone: Optional[str] = Field(default=None, max_length=20)





    # Visit details (sent by the receptionist form)
    chief_complaint: Optional[str] = None
    assigned_doctor: Optional[str] = None
    department: Optional[str] = None
    room: Optional[str] = None
    consultation_fee: Optional[float] = None
    is_emergency: bool = False
    priority: str = "Routine"
    payment_method: Optional[str] = None





    @field_validator("dob")
    @classmethod
    def validate_dob(cls, value: str) -> str:
        value = value.strip()
        try:
            parsed = datetime.strptime(value, "%Y-%m-%d").date()
        except ValueError:
            raise ValueError("dob must be in YYYY-MM-DD format")
        if parsed > date.today():
            raise ValueError("dob cannot be in the future")
        return value





    @field_validator("attendant_name", "attendant_relation", "attendant_phone", mode="before")
    @classmethod
    def blank_attendant_to_none(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        cleaned = str(value).strip()
        return cleaned or None





    @field_validator("attendant_phone")
    @classmethod
    def validate_attendant_phone(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        digits = "".join(ch for ch in value if ch.isdigit())
        if len(digits) < 7:
            raise ValueError("attendant phone must have at least 7 digits")
        return value







class PatientIntakeResponse(CamelModel):
    mrn: str
    full_name: str
    username: str
    temporary_password: str
    phone: str
    dob: str
    gender: str
    blood_group: str







# 6. LAB REPORTS & OCR EXTRACTION SCHEMAS
class BiomarkerItem(CamelModel):
    analyte: str
    value: str  # Text, exactly as printed in the report (e.g. "11.2")
    unit: str  # Unit as printed, or "Not stated in report"
    ref_range: str  # Range as printed, or "Not stated in report"
    status: str  # NORMAL, LOW, HIGH, or "Not stated in report" (when no range is printed)







class LabReportOut(CamelModel):
    id: str
    mrn: str
    patient_name: str
    test_name: str
    collection_date: str
    status: str  # PROCESSING, COMPLETED, FAILED
    biomarkers: List[BiomarkerItem]
    # Database column is still ai_summary. The response field is named message.
    # On FAILED, message holds the reason shown to the patient.
    # ai.py must set this explicitly, because from_attributes will not map the renamed field.
    message: Optional[str] = None
    # Full OCR / PDF text, so the page can show what was read.
    raw_text: Optional[str] = None







# 7. HOSPITAL OPERATIONS & BED MANAGEMENT
class HospitalBedOut(CamelModel):
    id: str
    ward_name: str
    bed_number: str
    bed_type: str
    status: str
    current_patient_mrn: Optional[str] = None
    current_patient_name: Optional[str] = None
    daily_rate: float







class BedAssignRequest(CamelModel):
    bed_id: str
    patient_mrn: str
    patient_name: str







class FinancialLedgerOut(CamelModel):
    id: str
    mrn: str
    patient_name: str
    transaction_type: str
    amount: float
    payment_method: str
    status: str
    created_at: str







# 8. AGENTIC AI COPILOT SCHEMAS
class AgentChatRequest(CamelModel):
    message: str
    patient_mrn: Optional[str] = None
    session_id: Optional[str] = "default"







class AgentChatResponse(CamelModel):
    reply: str
    role_scope: str
    suggested_actions: List[str] = []







# 9. SELF-SERVICE PROFILE & PASSWORD (any logged-in user, own account only)
# Blank strings become None. auth.py checks which fields each role may save.
# Field-level rules (required name, email format, gender, phone) are checked in the route
# so the error text matches the rest of the app.
class ProfileUpdateRequest(CamelModel):
    full_name: Optional[str] = Field(default=None, max_length=150)
    email: Optional[str] = Field(default=None, max_length=150)
    phone: Optional[str] = Field(default=None, max_length=50)
    dob: Optional[str] = None
    gender: Optional[str] = Field(default=None, max_length=20)
    address: Optional[str] = Field(default=None, max_length=255)
    attendant_name: Optional[str] = Field(default=None, max_length=150)
    attendant_relation: Optional[str] = Field(default=None, max_length=50)
    attendant_phone: Optional[str] = Field(default=None, max_length=20)
    department: Optional[str] = Field(default=None, max_length=100)





    @field_validator(
        "full_name", "email", "phone", "dob", "gender", "address",
        "attendant_name", "attendant_relation", "attendant_phone", "department",
        mode="before",
    )
    @classmethod
    def blank_to_none(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        cleaned = str(value).strip()
        return cleaned or None





    @field_validator("dob")
    @classmethod
    def validate_dob(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        try:
            parsed = datetime.strptime(value, "%Y-%m-%d").date()
        except ValueError:
            raise ValueError("dob must be in YYYY-MM-DD format")
        if parsed > date.today():
            raise ValueError("dob cannot be in the future")
        return value







class PasswordChangeRequest(CamelModel):
    # Length and matching rules are checked in auth.py so the message is clear.
    current_password: str = Field(default="", max_length=200)
    new_password: str = Field(default="", max_length=200)