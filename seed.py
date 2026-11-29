"""
Nobi Care Pro - demo database seeder.

Run from the project root with uvicorn STOPPED:
    python -m seed

WARNING: this drops and recreates ALL tables. Existing data is erased.
"""
import asyncio
import json
import logging
import random
import uuid
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import Date, DateTime, String, event
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.orm import Session as SyncSession

from app.core.database import Base, engine
from app.core.security import get_password_hash as hash_password
from app.models.domain import (
    User,
    PatientProfile,
    OpdQueue,
    ClinicalEncounter,
    PatientVital,
    Prescription,
    InpatientAdmission,
    LabReport,
    HospitalBed,
    FinancialLedger,
    AuditLog,
)

logging.basicConfig(level=logging.INFO, format="%(levelname)s:%(name)s:%(message)s")
logger = logging.getLogger("seed")

random.seed(42)


# ---------------------------------------------------------------------------
# Type coercion: makes Python values match the real PostgreSQL column types
# (several columns such as dob, visit_date, actor_id are VARCHAR).
# Also fills string primary keys that have no default (financial_ledger.id).
# ---------------------------------------------------------------------------
@event.listens_for(SyncSession, "before_flush")
def coerce_column_types(session, flush_context, instances):
    # 1) Fill string primary keys that have no default (fixes financial_ledger.id)
    for obj in list(session.new):
        mapper = sa_inspect(obj).mapper
        for pk_col in mapper.primary_key:
            if not isinstance(pk_col.type, String):
                continue
            if pk_col.default is not None or pk_col.server_default is not None:
                continue
            attr = mapper.get_property_by_column(pk_col)
            if getattr(obj, attr.key) is None:
                setattr(obj, attr.key, str(uuid.uuid4()))

    # 2) Coerce every value to its real column type
    for obj in list(session.new) + list(session.dirty):
        mapper = sa_inspect(obj).mapper
        for attr in mapper.column_attrs:
            value = getattr(obj, attr.key)
            if value is None:
                continue
            col_type = attr.columns[0].type

            if isinstance(col_type, String):
                if isinstance(value, (dict, list)):
                    setattr(obj, attr.key, json.dumps(value))
                elif isinstance(value, (date, datetime)):
                    setattr(obj, attr.key, value.isoformat())
                elif isinstance(value, (int, float)) and not isinstance(value, bool):
                    setattr(obj, attr.key, str(value))

            elif isinstance(col_type, Date):
                if isinstance(value, str):
                    setattr(obj, attr.key, date.fromisoformat(value[:10]))
                elif isinstance(value, datetime):
                    setattr(obj, attr.key, value.date())

            elif isinstance(col_type, DateTime):
                if isinstance(value, str):
                    setattr(obj, attr.key, datetime.fromisoformat(value))
                elif type(value) is date:
                    setattr(obj, attr.key, datetime.combine(value, datetime.min.time()))


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def utc_now() -> datetime:
    # Columns are TIMESTAMP WITHOUT TIME ZONE, so store naive UTC.
    return datetime.now(timezone.utc).replace(tzinfo=None)


def digits_only(phone: str) -> str:
    return "".join(ch for ch in phone if ch.isdigit())


def login_username(first_name: str, phone: str) -> str:
    return f"{first_name.lower()}{digits_only(phone)[-4:]}"


def login_password(first_name: str) -> str:
    return f"{first_name.lower()}@123"


# ---------------------------------------------------------------------------
# Demo data
# ---------------------------------------------------------------------------
STAFF = [
    {
        "staff_or_mrn_id": "SEC-990184",
        "role": "super_admin",
        "username": "superadmin",
        "password": "super123",
        "full_name": "Super Administrator",
        "email": "superadmin@nobicare.local",
        "phone": "5550000001",
        "department": "Administration",
        "chamber": "Administrative Office",
        "opd_fee": 0.0,
        "is_on_duty": True,
    },
    {
        "staff_or_mrn_id": "ADM-001948",
        "role": "admin",
        "username": "admin",
        "password": "admin123",
        "full_name": "Hospital Administrator",
        "email": "admin@nobicare.local",
        "phone": "5550000002",
        "department": "Administration",
        "chamber": "Administrative Office",
        "opd_fee": 0.0,
        "is_on_duty": True,
    },
    {
        "staff_or_mrn_id": "DOC-482910",
        "role": "doctor",
        "username": "doctor",
        "password": "doctor123",
        "full_name": "Dr. Sarah Jenkins",
        "email": "sarah.jenkins@nobicare.local",
        "phone": "5550000003",
        "department": "Internal Medicine & Cardiology",
        "chamber": "Room 302",
        "opd_fee": 50.0,
        "is_on_duty": True,
    },
    {
        "staff_or_mrn_id": "REC-104288",
        "role": "receptionist",
        "username": "receptionist",
        "password": "reception123",
        "full_name": "Maria Chen",
        "email": "maria.chen@nobicare.local",
        "phone": "5550000004",
        "department": "Front Desk",
        "chamber": "Reception Desk",
        "opd_fee": 0.0,
        "is_on_duty": True,
    },
]

BEDS = [
    # ward_name, bed_number, bed_type, daily_rate
    ("General Ward A", "GW-101", "Standard Medical", 150.0),
    ("General Ward A", "GW-102", "Standard Medical", 150.0),
    ("General Ward A", "GW-103", "Standard Medical", 150.0),
    ("General Ward B", "GW-104", "Standard Medical", 150.0),
    ("Intensive Care Unit", "ICU-201", "Critical Care Bed", 850.0),
    ("Intensive Care Unit", "ICU-202", "Critical Care Bed", 850.0),
    ("Intensive Care Unit", "ICU-203", "Critical Care Bed", 850.0),
    ("Semi-Private Wing", "SP-301", "Semi-Private Electric", 320.0),
    ("Semi-Private Wing", "SP-302", "Semi-Private Electric", 320.0),
    ("Private Suite Ward", "PV-401", "Deluxe Electric", 550.0),
    ("Private Suite Ward", "PV-402", "Deluxe Electric", 550.0),
    ("Emergency Ward", "ER-001", "Emergency Stretcher", 400.0),
]

OCCUPIED_BEDS = {
    "GW-101": ("MRN-2025-0003", "Omar Khan"),
}

PATIENTS = [
    {
        "first_name": "Liam",
        "full_name": "Liam Anderson",
        "phone": "5559021101",
        "mrn": "MRN-2025-0001",
        "email": "liam.anderson@example.com",
        "dob": date(1976, 4, 12),
        "gender": "Male",
        "blood_group": "O+",
        "allergies": "Penicillin",
        "emergency_contact": "Anna Anderson (5559021199)",
        "base_bp": (142, 90),
        "base_hr": 78,
        "base_spo2": 97,
        "base_temp": 98.4,
        "base_sugar": 102,
    },
    {
        "first_name": "Maya",
        "full_name": "Maya Patel",
        "phone": "5559021202",
        "mrn": "MRN-2025-0002",
        "email": "maya.patel@example.com",
        "dob": date(1990, 9, 3),
        "gender": "Female",
        "blood_group": "A+",
        "allergies": "None",
        "emergency_contact": "Raj Patel (5559021299)",
        "base_bp": (128, 82),
        "base_hr": 84,
        "base_spo2": 98,
        "base_temp": 98.6,
        "base_sugar": 164,
    },
    {
        "first_name": "Omar",
        "full_name": "Omar Khan",
        "phone": "5559021303",
        "mrn": "MRN-2025-0003",
        "email": "omar.khan@example.com",
        "dob": date(1978, 1, 22),
        "gender": "Male",
        "blood_group": "B+",
        "allergies": "Dust, pollen",
        "emergency_contact": "Sara Khan (5559021399)",
        "base_bp": (124, 80),
        "base_hr": 96,
        "base_spo2": 93,
        "base_temp": 99.1,
        "base_sugar": 110,
    },
]

LIAM, MAYA, OMAR = PATIENTS


# ---------------------------------------------------------------------------
# Seeding
# ---------------------------------------------------------------------------
async def seed_data(session) -> None:
    now = utc_now()

    # 1) Staff
    logger.info("Seeding staff...")
    staff = {}
    for s in STAFF:
        user = User(
            staff_or_mrn_id=s["staff_or_mrn_id"],
            role=s["role"],
            username=s["username"],
            password_hash=hash_password(s["password"]),
            full_name=s["full_name"],
            email=s["email"],
            phone=s["phone"],
            department=s["department"],
            chamber=s["chamber"],
            opd_fee=s["opd_fee"],
            is_on_duty=s["is_on_duty"],
            is_active=True,
            must_change_password=False,
            created_at=now,
        )
        session.add(user)
        staff[s["username"]] = user
    await session.flush()  # ids are needed below

    doctor = staff["doctor"]
    superadmin = staff["superadmin"]

    # 2) Beds
    logger.info("Seeding hospital beds...")
    for ward, bed_number, bed_type, rate in BEDS:
        occupant = OCCUPIED_BEDS.get(bed_number)
        session.add(
            HospitalBed(
                ward_name=ward,
                bed_number=bed_number,
                bed_type=bed_type,
                status="OCCUPIED" if occupant else "AVAILABLE",
                current_patient_mrn=occupant[0] if occupant else None,
                current_patient_name=occupant[1] if occupant else None,
                daily_rate=rate,
            )
        )

    # 3) Patients: login accounts first, then profiles
    logger.info("Seeding patients...")
    patient_users = {}
    for p in PATIENTS:
        user = User(
            staff_or_mrn_id=p["mrn"],
            role="patient",
            username=login_username(p["first_name"], p["phone"]),
            password_hash=hash_password(login_password(p["first_name"])),
            full_name=p["full_name"],
            email=p["email"],
            phone=p["phone"],
            department="Patient",
            chamber="N/A",
            opd_fee=0.0,
            is_on_duty=False,
            is_active=True,
            must_change_password=False,
            created_at=now,
        )
        session.add(user)
        patient_users[p["mrn"]] = user
    await session.flush()

    for p in PATIENTS:
        session.add(
            PatientProfile(
                mrn=p["mrn"],
                user_id=patient_users[p["mrn"]].id,
                full_name=p["full_name"],
                phone=p["phone"],
                dob=p["dob"],
                gender=p["gender"],
                blood_group=p["blood_group"],
                allergies=p["allergies"],
                emergency_contact=p["emergency_contact"],
                created_at=now,
            )
        )
    await session.flush()

    # 4) Seven days of vitals per patient
    logger.info("Seeding 7-day vitals history...")
    for p in PATIENTS:
        sys_base, dia_base = p["base_bp"]
        for days_ago in range(6, -1, -1):
            recorded = now - timedelta(days=days_ago, hours=random.randint(0, 2))
            session.add(
                PatientVital(
                    mrn=p["mrn"],
                    systolic=sys_base + random.randint(-6, 6),
                    diastolic=dia_base + random.randint(-4, 4),
                    heart_rate=p["base_hr"] + random.randint(-5, 5),
                    spo2=min(100, p["base_spo2"] + random.randint(-1, 1)),
                    blood_sugar=p["base_sugar"] + random.randint(-8, 8),
                    temperature=round(p["base_temp"] + random.uniform(-0.3, 0.3), 1),
                    notes="Routine daily check",
                    recorded_at=recorded,
                )
            )

    # 5) Liam's encounter and prescriptions
    logger.info("Seeding clinical encounter and prescriptions...")
    encounter = ClinicalEncounter(
        mrn=LIAM["mrn"],
        last_doctor_name=doctor.full_name,
        specialty="Internal Medicine & Cardiology",
        visit_date=now - timedelta(days=3),
        facility="Nobi Care Pro Main Campus",
        vitals={
            "systolic": 142,
            "diastolic": 90,
            "heart_rate": 78,
            "spo2": 97,
            "temperature": 98.4,
            "blood_sugar": 102,
        },
        primary_diagnosis="Essential hypertension (I10)",
        secondary_diagnosis="Hyperlipidemia (E78.5)",
        clinical_remarks="Blood pressure above target. Continue medication, "
                         "low-sodium diet, follow up in 4 weeks.",
        prescriptions=[
            "Amlodipine 5 mg, once daily, morning",
            "Atorvastatin 10 mg, once daily, night",
        ],
        created_at=now,
    )
    session.add(encounter)
    await session.flush()  # encounter.id is needed for prescriptions

    session.add_all(
        [
            Prescription(
                mrn=LIAM["mrn"],
                encounter_id=encounter.id,
                medication_name="Amlodipine",
                dosage="5 mg",
                frequency="Once daily",
                meal="Morning",
                instructions="Take with or without food. Do not skip doses.",
                prescribed_by=doctor.full_name,
                status="ACTIVE",
                taken_today=True,
                adherence_score=85,
                created_at=now,
            ),
            Prescription(
                mrn=LIAM["mrn"],
                encounter_id=encounter.id,
                medication_name="Atorvastatin",
                dosage="10 mg",
                frequency="Once daily",
                meal="Night",
                instructions="Take at bedtime.",
                prescribed_by=doctor.full_name,
                status="ACTIVE",
                taken_today=False,
                adherence_score=90,
                created_at=now,
            ),
        ]
    )

    # 6) OPD queue (all with Dr. Sarah Jenkins)
    logger.info("Seeding OPD queue...")
    queue_rows = [
        (1, LIAM, "COMPLETED", "ESI-5"),
        (2, OMAR, "IN_CONSULTATION", "ESI-3"),
        (3, MAYA, "WAITING", "ESI-4"),
    ]
    for token, patient, status, priority in queue_rows:
        issued = now - timedelta(minutes=(4 - token) * 15)
        session.add(
            OpdQueue(
                token_number=token,
                patient_name=patient["full_name"],
                mrn=patient["mrn"],
                doctor_name=doctor.full_name,
                department=doctor.department,
                chamber=doctor.chamber,
                fee=50.0,
                status=status,
                priority=priority,
                token_issued_at=issued,
                estimated_time=issued + timedelta(minutes=30),
                created_at=now,
            )
        )

    # 7) Omar's admission
    logger.info("Seeding inpatient admission...")
    session.add(
        InpatientAdmission(
            mrn=OMAR["mrn"],
            ward="General Ward A",
            bed_number="GW-101",
            attending_physician=doctor.full_name,
            admitted_at=now - timedelta(days=2),
            discharged_at=None,
            recovery_status="Stable",
            diagnosis="Asthma exacerbation (J45.901)",
            is_active=True,
        )
    )

    # 8) Maya's lab report
    logger.info("Seeding lab report...")
    session.add(
        LabReport(
            mrn=MAYA["mrn"],
            patient_name=MAYA["full_name"],
            test_name="HbA1c",
            collection_date=(now - timedelta(days=4)).date(),
            file_path="/uploads/labs/maya_hba1c.pdf",
            status="COMPLETED",
            biomarkers={"HbA1c": 8.2},
            ai_summary="HbA1c 8.2% is above the 4.0-5.6% reference range, "
                       "consistent with poorly controlled diabetes.",
            has_critical=False,
            created_at=now,
        )
    )

    # 9) Financial ledger (total $450)
    logger.info("Seeding financial ledger...")
    ledger_rows = [
        (LIAM, 50.0, "CASH"),
        (OMAR, 50.0, "CARD"),
        (MAYA, 50.0, "CASH"),
        (OMAR, 300.0, "CARD"),  # admission deposit
    ]
    for patient, amount, method in ledger_rows:
        session.add(
            FinancialLedger(
                mrn=patient["mrn"],
                patient_name=patient["full_name"],
                transaction_type="INCOME",
                amount=amount,
                payment_method=method,
                status="PAID",
                created_at=now,
            )
        )

    # 10) Audit entry
    logger.info("Seeding audit log...")
    session.add(
        AuditLog(
            actor_id=str(superadmin.id),
            role="super_admin",
            action="SEED_DATABASE",
            ip_address="127.0.0.1",
            timestamp=now,
        )
    )


async def run_seed() -> None:
    logger.info("Initializing database schema...")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)

    SessionLocal = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with SessionLocal() as session:
            try:
                await seed_data(session)
                await session.commit()
            except Exception:
                await session.rollback()
                logger.exception("Seeding failed. Nothing was saved.")
                raise

        logger.info("Seeding complete.")
        print_summary()
    finally:
        await engine.dispose()


def print_summary() -> None:
    print("\n" + "=" * 60)
    print("SEED COMPLETE")
    print("=" * 60)
    print("Staff logins:")
    for s in STAFF:
        print(f"  {s['role']:<13} {s['username']:<14} / {s['password']}")
    print("\nPatient logins:")
    for p in PATIENTS:
        username = login_username(p["first_name"], p["phone"])
        password = login_password(p["first_name"])
        print(f"  {p['full_name']:<15} {username:<12} / {password:<12} phone {p['phone']}")
    print("\nReceptionist test: search 5559021101 -> Liam Anderson")
    print("=" * 60)


if __name__ == "__main__":
    asyncio.run(run_seed())