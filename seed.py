import asyncio
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional


from app.core.database import AsyncSessionLocal, Base, engine
from app.core.security import get_password_hash
from app.models.domain import (
    AdmissionOrder,
    AuditLog,
    ClinicalEncounter,
    DiseaseMaster,
    FinancialLedger,
    HospitalBed,
    InpatientAdmission,
    LabReport,
    OpdQueue,
    PatientProfile,
    PatientVital,
    PaymentMethodMaster,
    PaymentTypeMaster,
    PriceItem,
    Prescription,
    SymptomMaster,
    User,
    utc_now_naive,
)
import app.models.advance  
from app.models.opd_billing import OpdOrder, OpdVisitBill  # noqa: F401
# Registers the care tables (care_threads, care_messages) on Base.metadata.
# Without this import, drop_all skips them and fails on the admissions foreign key.
import app.models.care  # noqa: F401


DOCTOR_NAME = "Dr. Sarah Jenkins"
DOCTOR_DEPARTMENT = "Internal Medicine & Cardiology"
MAIN_FACILITY = "Nobi Care Pro Main Campus"
OPD_FEE = 500.0
ADMISSION_DEPOSIT = 25000.0
ADMISSION_DEPOSIT_LABEL = "Admission Deposit"


LIAM_MRN = "MRN-2025-0001"
MAYA_MRN = "MRN-2025-0002"
OMAR_MRN = "MRN-2025-0003"
ADMISSION_ID = "adm-seed-0001"


# ---------------------------------------------------------------------------
# Time helpers
# ---------------------------------------------------------------------------


def days_ago(days: int) -> datetime:
    return utc_now_naive() - timedelta(days=days)


def hours_ago(hours: int) -> datetime:
    return utc_now_naive() - timedelta(hours=hours)


def minutes_ago(minutes: int) -> datetime:
    return utc_now_naive() - timedelta(minutes=minutes)


def day_string(days: int) -> str:
    return (date.today() - timedelta(days=days)).isoformat()


# ---------------------------------------------------------------------------
# Symptom checker masters
# ---------------------------------------------------------------------------


# (original name exactly as the checker uses it, display name, precaution 1, 2, 3, 4, ICD-10 code)
# Empty precautions are None. Original names are kept as in the file, except that
# leading and trailing spaces are removed ("Diabetes ", "Hypertension ").
# ICD-10 code is None when there is no verified code. A disease with no code cannot be picked as a diagnosis.
DISEASES: List[tuple] = [
    ("Drug Reaction", "Drug reaction", "stop irritation", "consult nearest hospital", "stop taking drug", "follow up", "T88.7"),
    ("Malaria", "Malaria", "Consult nearest hospital", "avoid oily food", "avoid non veg food", "keep mosquitos out", "B54"),
    ("Allergy", "Allergy", "apply calamine", "cover area with bandage", None, "use ice to compress itching", "T78.4"),
    ("Hypothyroidism", "Hypothyroidism", "reduce stress", "exercise", "eat healthy", "get proper sleep", "E03.9"),
    ("Psoriasis", "Psoriasis", "wash hands with warm soapy water", "stop bleeding using pressure", "consult doctor", "salt baths", "L40.9"),
    ("GERD", "GERD", "avoid fatty spicy food", "avoid lying down after eating", "maintain healthy weight", "exercise", "K21.9"),
    ("Chronic cholestasis", "Chronic cholestasis", "cold baths", "anti itch medicine", "consult doctor", "eat healthy", None),
    ("hepatitis A", "Hepatitis A", "Consult nearest hospital", "wash hands through", "avoid fatty spicy food", "medication", "B15.9"),
    ("Osteoarthristis", "Osteoarthritis", "acetaminophen", "consult nearest hospital", "follow up", "salt baths", "M19.9"),
    ("(vertigo) Paroymsal  Positional Vertigo", "Paroxysmal positional vertigo", "lie down", "avoid sudden change in body", "avoid abrupt head movment", "relax", "H81.1"),
    ("Hypoglycemia", "Hypoglycemia", "lie down on side", "check in pulse", "drink sugary drinks", "consult doctor", "E16.2"),
    ("Acne", "Acne", "bath twice", "avoid fatty spicy food", "drink plenty of water", "avoid too many products", "L70.9"),
    ("Diabetes", "Diabetes", "have balanced diet", "exercise", "consult doctor", "follow up", "E14.9"),
    ("Impetigo", "Impetigo", "soak affected area in warm water", "use antibiotics", "remove scabs with wet compressed cloth", "consult doctor", "L01.0"),
    ("Hypertension", "Hypertension", "meditation", "salt baths", "reduce stress", "get proper sleep", "I10"),
    ("Peptic ulcer diseae", "Peptic ulcer disease", "avoid fatty spicy food", "consume probiotic food", "eliminate milk", "limit alcohol", "K27.9"),
    ("Dimorphic hemmorhoids(piles)", "Dimorphic hemorrhoids (piles)", "avoid fatty spicy food", "consume witch hazel", "warm bath with epsom salt", "consume alovera juice", "I84.9"),
    ("Common Cold", "Common cold", "drink vitamin c rich drinks", "take vapour", "avoid cold food", "keep fever in check", "J00"),
    ("Chicken pox", "Chickenpox", "use neem in bathing", "consume neem leaves", "take vaccine", "avoid public places", "B01.9"),
    ("Cervical spondylosis", "Cervical spondylosis", "use heating pad or cold pack", "exercise", "take otc pain reliver", "consult doctor", "M47.8"),
    ("Hyperthyroidism", "Hyperthyroidism", "eat healthy", "massage", "use lemon balm", "take radioactive iodine treatment", "E05.9"),
    ("Urinary tract infection", "Urinary tract infection", "drink plenty of water", "increase vitamin c intake", "drink cranberry juice", "take probiotics", "N39.0"),
    ("Varicose veins", "Varicose veins", "lie down flat and raise the leg high", "use oinments", "use vein compression", "dont stand still for long", "I83.9"),
    ("AIDS", "AIDS", "avoid open cuts", "wear ppe if possible", "consult doctor", "follow up", "B24"),
    ("Paralysis (brain hemorrhage)", "Paralysis (brain hemorrhage)", "massage", "eat healthy", "exercise", "consult doctor", "I61.9"),
    ("Typhoid", "Typhoid", "eat high calorie vegitables", "antiboitic therapy", "consult doctor", "medication", "A01.0"),
    ("Hepatitis B", "Hepatitis B", "consult nearest hospital", "vaccination", "eat healthy", "medication", "B16.9"),
    ("Fungal infection", "Fungal infection", "bath twice", "use detol or neem in bathing water", "keep infected area dry", "use clean cloths", "B49"),
    ("Hepatitis C", "Hepatitis C", "Consult nearest hospital", "vaccination", "eat healthy", "medication", "B17.1"),
    ("Migraine", "Migraine", "meditation", "reduce stress", "use poloroid glasses in sun", "consult doctor", "G43.9"),
    ("Bronchial Asthma", "Bronchial asthma", "switch to loose cloothing", "take deep breaths", "get away from trigger", "seek help", "J45.9"),
    ("Alcoholic hepatitis", "Alcoholic hepatitis", "stop alcohol consumption", "consult doctor", "medication", "follow up", "K70.1"),
    ("Jaundice", "Jaundice", "drink plenty of water", "consume milk thistle", "eat fruits and high fiberous food", "medication", "R17"),
    ("Hepatitis E", "Hepatitis E", "stop alcohol consumption", "rest", "consult doctor", "medication", "B17.2"),
    ("Dengue", "Dengue", "drink papaya leaf juice", "avoid fatty spicy food", "keep mosquitos away", "keep hydrated", "A90"),
    ("Hepatitis D", "Hepatitis D", "consult doctor", "medication", "eat healthy", "follow up", "B17.0"),
    ("Heart attack", "Heart attack", "call ambulance", "chew or swallow asprin", "keep calm", None, "I21.9"),
    ("Pneumonia", "Pneumonia", "consult doctor", "medication", "rest", "follow up", "J18.9"),
    ("Arthritis", "Arthritis", "exercise", "use hot and cold therapy", "try acupuncture", "massage", "M13.9"),
    ("Gastroenteritis", "Gastroenteritis", "stop eating solid food for while", "try taking small sips of water", "rest", "ease back into eating", "A09.9"),
    ("Tuberculosis", "Tuberculosis", "cover mouth", "consult doctor", "medication", "rest", "A16.9"),
]


# Header row of the symptom checker dataset. The last column (prognosis) is the disease label, not a symptom.
SYMPTOM_HEADER = """
itching,skin_rash,nodal_skin_eruptions,continuous_sneezing,shivering,chills,joint_pain,stomach_pain,acidity,ulcers_on_tongue,muscle_wasting,vomiting,burning_micturition,spotting_ urination,fatigue,weight_gain,anxiety,cold_hands_and_feets,mood_swings,weight_loss,restlessness,lethargy,patches_in_throat,irregular_sugar_level,cough,high_fever,sunken_eyes,breathlessness,sweating,dehydration,indigestion,headache,yellowish_skin,dark_urine,nausea,loss_of_appetite,pain_behind_the_eyes,back_pain,constipation,abdominal_pain,diarrhoea,mild_fever,yellow_urine,yellowing_of_eyes,acute_liver_failure,fluid_overload,swelling_of_stomach,swelled_lymph_nodes,malaise,blurred_and_distorted_vision,phlegm,throat_irritation,redness_of_eyes,sinus_pressure,runny_nose,congestion,chest_pain,weakness_in_limbs,fast_heart_rate,pain_during_bowel_movements,pain_in_anal_region,bloody_stool,irritation_in_anus,neck_pain,dizziness,cramps,bruising,obesity,swollen_legs,swollen_blood_vessels,puffy_face_and_eyes,enlarged_thyroid,brittle_nails,swollen_extremeties,excessive_hunger,extra_marital_contacts,drying_and_tingling_lips,slurred_speech,knee_pain,hip_joint_pain,muscle_weakness,stiff_neck,swelling_joints,movement_stiffness,spinning_movements,loss_of_balance,unsteadiness,weakness_of_one_body_side,loss_of_smell,bladder_discomfort,foul_smell_of urine,continuous_feel_of_urine,passage_of_gases,internal_itching,toxic_look_(typhos),depression,irritability,muscle_pain,altered_sensorium,red_spots_over_body,belly_pain,abnormal_menstruation,dischromic _patches,watering_from_eyes,increased_appetite,polyuria,family_history,mucoid_sputum,rusty_sputum,lack_of_concentration,visual_disturbances,receiving_blood_transfusion,receiving_unsterile_injections,coma,stomach_bleeding,distention_of_abdomen,history_of_alcohol_consumption,fluid_overload,blood_in_sputum,prominent_veins_on_calf,palpitations,painful_walking,pus_filled_pimples,blackheads,scurring,skin_peeling,silver_like_dusting,small_dents_in_nails,inflammatory_nails,blister,red_sore_around_nose,yellow_crust_ooze,prognosis
"""


def clean_symptom_display(original: str) -> str:
    """Display only: underscores to spaces, collapse spaces, capitalise the first letter."""
    text = original.replace("_", " ")
    text = " ".join(text.split())
    return text[:1].upper() + text[1:]


def symptom_original_names() -> List[str]:
    """Header names in order, outer spaces removed, 'prognosis' excluded, duplicates removed (first kept)."""
    raw = [part.strip() for part in SYMPTOM_HEADER.replace("\n", ",").split(",")]
    names = [name for name in raw if name and name.lower() != "prognosis"]
    return list(dict.fromkeys(names))


SYMPTOM_NAMES: List[str] = symptom_original_names()
SYMPTOM_NAME_SET = set(SYMPTOM_NAMES)


# ---------------------------------------------------------------------------
# Payment masters (billing reads these from the database)
# ---------------------------------------------------------------------------


# (code, label, requires_reference, reference_label, sort_order)
PAYMENT_METHOD_SEED: List[tuple] = [
    ("CASH", "Cash", False, None, 1),
    ("CHEQUE", "Cheque", True, "Cheque number", 2),
    ("CARD", "Card", True, "Card transaction ID", 3),
]


# (method code, type label, sort_order). Only Card has types.
PAYMENT_TYPE_SEED: List[tuple] = [
    ("CARD", "Axis Debit Card", 1),
    ("CARD", "Indian Debit Card", 2),
    ("CARD", "ICICI Credit Card", 3),
]


# ---------------------------------------------------------------------------
# Static demo data
# ---------------------------------------------------------------------------


PATIENTS: List[Dict[str, Any]] = [
    {
        "mrn": LIAM_MRN,
        "first": "liam",
        "full_name": "Liam Anderson",
        "phone": "5559021101",
        "dob": "1976-04-12",
        "gender": "Male",
        "blood_group": "O+",
        "allergies": ["Penicillin"],
        "attendant_name": "Anna Anderson",
        "attendant_relation": "Spouse",
        "attendant_phone": "5559031101",
    },
    {
        "mrn": MAYA_MRN,
        "first": "maya",
        "full_name": "Maya Patel",
        "phone": "5559021202",
        "dob": "1990-09-03",
        "gender": "Female",
        "blood_group": "A+",
        "allergies": [],
        "attendant_name": "Raj Patel",
        "attendant_relation": "Brother",
        "attendant_phone": "5559031202",
    },
    {
        "mrn": OMAR_MRN,
        "first": "omar",
        "full_name": "Omar Khan",
        "phone": "5559021303",
        "dob": "1978-01-22",
        "gender": "Male",
        "blood_group": "B+",
        "allergies": ["Dust", "Pollen"],
        "attendant_name": "Fatima Khan",
        "attendant_relation": "Wife",
        "attendant_phone": "5559031303",
    },
]


TOKENS: List[Dict[str, Any]] = [
    {
        "id": "tok-tk-101",
        "token_number": "TK-101",
        "mrn": LIAM_MRN,
        "status": "COMPLETED",
        "issued": "09:00 AM",
        "estimated": "09:10 AM",
        "minutes_ago": 180,
    },
    {
        "id": "tok-tk-102",
        "token_number": "TK-102",
        "mrn": OMAR_MRN,
        "status": "COMPLETED",
        "issued": "09:20 AM",
        "estimated": "09:30 AM",
        "minutes_ago": 120,
    },
    {
        "id": "tok-tk-103",
        "token_number": "TK-103",
        "mrn": MAYA_MRN,
        "status": "WAITING",
        "issued": "09:40 AM",
        "estimated": "10:00 AM",
        "minutes_ago": 60,
    },
]


# (ward name, bed number, bed type, daily rate)
BEDS: List[tuple] = [
    ("General Ward A", "GW-101", "General Bed", 1500.0),
    ("General Ward A", "GW-102", "General Bed", 1500.0),
    ("General Ward A", "GW-103", "General Bed", 1500.0),
    ("General Ward B", "GW-104", "General Bed", 1500.0),
    ("Intensive Care Unit", "ICU-201", "Critical Care Bed", 8500.0),
    ("Intensive Care Unit", "ICU-202", "Critical Care Bed", 8500.0),
    ("Intensive Care Unit", "ICU-203", "Critical Care Bed", 8500.0),
    ("Semi-Private Wing", "SP-301", "Semi-Private Bed", 3200.0),
    ("Semi-Private Wing", "SP-302", "Semi-Private Bed", 3200.0),
    ("Private Suite Ward", "PV-401", "Deluxe Electric", 5500.0),
    ("Private Suite Ward", "PV-402", "Deluxe Electric", 5500.0),
    ("Emergency Ward", "ER-001", "Emergency Stretcher", 4000.0),
]
OCCUPIED_BED_NUMBER = "GW-101"


# (item type, item name, unit, unit price). Test names match the approved master list exactly.
PRICE_LIST: List[tuple] = [
    ("MEDICINE", "Paracetamol 500 mg", "per tablet", 2.0),
    ("MEDICINE", "Aspirin 81 mg", "per tablet", 3.0),
    ("MEDICINE", "Amoxicillin 500 mg", "per capsule", 6.0),
    ("MEDICINE", "Amlodipine 5 mg", "per tablet", 8.0),
    ("MEDICINE", "Atorvastatin 40 mg", "per tablet", 12.0),
    ("IV_FLUID", "Normal Saline 0.9% 500 ml", "per bottle", 90.0),
    ("IV_FLUID", "Ringer Lactate 500 ml", "per bottle", 95.0),
    ("IV_FLUID", "Dextrose 5% 500 ml", "per bottle", 85.0),
    ("INJECTION", "Pantoprazole 40 mg IV", "per dose", 75.0),
    ("INJECTION", "Ceftriaxone 1 g IV/IM", "per dose", 120.0),
    ("TEST", "Urine Routine & Microscopy (R/M)", "per test", 120.0),
    ("TEST", "Fasting Blood Sugar", "per test", 80.0),
    ("TEST", "ECG", "per test", 250.0),
    ("TEST", "Complete Blood Count (CBC)", "per test", 350.0),
    ("TEST", "Chest X-ray", "per test", 400.0),
    ("TEST", "Kidney Function (Creatinine, Urea)", "per test", 500.0),
    ("TEST", "Liver Function Test (LFT)", "per test", 550.0),
    ("TEST", "Thyroid Profile (TSH)", "per test", 450.0),
    ("TEST", "Urine Culture & Sensitivity (C/S)", "per test", 450.0),
    ("TEST", "HbA1c", "per test", 600.0),
    ("TEST", "Lipid Profile", "per test", 700.0),
    ("TEST", "Dengue NS1 Antigen", "per test", 900.0),
    ("TEST", "Abdominal Ultrasound", "per test", 1200.0),
]


LIAM_MEDICINES: List[Dict[str, Any]] = [
    {
        "id": "rx-seed-0001",
        "name": "Amlodipine 5 mg",
        "dosage": "5 mg",
        "frequency": "Once Daily (OD)",
        "duration_days": 30,
    },
    {
        "id": "rx-seed-0002",
        "name": "Atorvastatin 20 mg",
        "dosage": "20 mg",
        "frequency": "Once Daily (OD)",
        "duration_days": 30,
    },
]


LIAM_SYMPTOMS: List[str] = ["headache", "swollen_legs"]
OMAR_SYMPTOMS: List[str] = ["breathlessness", "cough", "mucoid_sputum"]


# ---------------------------------------------------------------------------
# Builders
# ---------------------------------------------------------------------------


def build_staff() -> List[User]:
    return [
        User(
            staff_or_mrn_id="SEC-990184",
            role="super_admin",
            username="superadmin",
            password_hash=get_password_hash("super123"),
            full_name="Super Administrator",
            is_active=True,
            must_change_password=False,
        ),
        User(
            staff_or_mrn_id="ADM-001948",
            role="admin",
            username="admin",
            password_hash=get_password_hash("admin123"),
            full_name="Hospital Administrator",
            is_active=True,
            must_change_password=False,
        ),
        User(
            staff_or_mrn_id="DOC-482910",
            role="doctor",
            username="doctor",
            password_hash=get_password_hash("doctor123"),
            full_name=DOCTOR_NAME,
            email="sarah.jenkins@nobicare.local",
            phone="5550000003",
            department=DOCTOR_DEPARTMENT,
            chamber="Room 302",
            opd_fee=OPD_FEE,
            is_on_duty=True,
            is_active=True,
            must_change_password=False,
        ),
        User(
            staff_or_mrn_id="REC-104288",
            role="receptionist",
            username="receptionist",
            password_hash=get_password_hash("reception123"),
            full_name="Maria Chen",
            is_active=True,
            must_change_password=False,
        ),
    ]


def build_payment_methods() -> List[PaymentMethodMaster]:
    return [
        PaymentMethodMaster(
            code=code,
            label=label,
            requires_reference=requires_reference,
            reference_label=reference_label,
            is_active=True,
            sort_order=sort_order,
        )
        for code, label, requires_reference, reference_label, sort_order in PAYMENT_METHOD_SEED
    ]


def build_payment_types() -> List[PaymentTypeMaster]:
    return [
        PaymentTypeMaster(
            method_code=method_code,
            label=label,
            is_active=True,
            sort_order=sort_order,
        )
        for method_code, label, sort_order in PAYMENT_TYPE_SEED
    ]


def build_disease_master() -> List[DiseaseMaster]:
    return [
        DiseaseMaster(
            original_name=original,
            display_name=display,
            precaution_1=p1,
            precaution_2=p2,
            precaution_3=p3,
            precaution_4=p4,
            icd10_code=code,
            is_active=True,
        )
        for original, display, p1, p2, p3, p4, code in DISEASES
    ]


def build_symptom_master() -> List[SymptomMaster]:
    return [
        SymptomMaster(
            original_name=name,
            display_name=clean_symptom_display(name),
            is_active=True,
        )
        for name in SYMPTOM_NAMES
    ]


def patient_username(p: Dict[str, Any]) -> str:
    return f"{p['first']}{p['phone'][-4:]}"


def patient_password(p: Dict[str, Any]) -> str:
    return f"{p['first']}@123"


def build_vitals(
    mrn: str,
    systolic: int,
    diastolic: int,
    heart_rate: int,
    spo2: int,
    blood_sugar: float,
    temperature: float,
    admission_id: Optional[str] = None,
) -> List[PatientVital]:
    """
    Seven readings, oldest first. Small deterministic variation.
    - BP, pulse and temperature are recorded on every reading.
    - SpO2 is recorded on every reading.
    - Blood sugar is recorded on every other reading only (rows 1, 3 and 5).
      Other rows keep it empty. Unmeasured values are never filled with defaults.
    - The latest reading carries the note "Routine check". If admission_id is given,
      the latest reading is a ward reading linked to that admission.
    """
    rows: List[PatientVital] = []
    for i in range(7):
        is_latest = i == 6
        has_sugar = i % 2 == 1
        if is_latest and admission_id:
            recorded_at = hours_ago(1)
        else:
            recorded_at = days_ago(6 - i)
        rows.append(
            PatientVital(
                mrn=mrn,
                admission_id=admission_id if is_latest else None,
                systolic=systolic + (i % 3) - 1,
                diastolic=diastolic + (i % 2),
                heart_rate=heart_rate + (i % 4) - 1,
                spo2=spo2,
                blood_sugar=round(blood_sugar + i, 1) if has_sugar else None,
                blood_sugar_type=("FASTING" if i == 1 else "RANDOM") if has_sugar else None,
                temperature=temperature,
                recorded_by=DOCTOR_NAME,
                notes="Routine check" if is_latest else None,
                recorded_at=recorded_at,
            )
        )
    return rows


def encounter_medicine_json(item: Dict[str, Any]) -> Dict[str, Any]:
    """Same shape as ClinicalEncounter.prescriptions rows written by clinical.py."""
    return {
        "name": item["name"],
        "medication_name": item["name"],
        "dosage": item["dosage"],
        "frequency": item["frequency"],
        "meal": "After Food",
        "instructions": "Take orally for 30 days",
        "duration_days": item["duration_days"],
        "item_type": "MEDICINE",
        "route": None,
        "prescribed_by": DOCTOR_NAME,
    }


def check_symptoms_in_master(symptoms: List[str]) -> None:
    unknown = [s for s in symptoms if s not in SYMPTOM_NAME_SET]
    if unknown:
        raise RuntimeError(f"Seed symptoms not in the symptom master: {unknown}")


# ---------------------------------------------------------------------------
# Seed
# ---------------------------------------------------------------------------


async def reset_schema() -> None:
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
    print("Schema dropped and recreated.")


async def seed() -> None:
    await reset_schema()

    check_symptoms_in_master(LIAM_SYMPTOMS)
    check_symptoms_in_master(OMAR_SYMPTOMS)

    async with AsyncSessionLocal() as db:
        # 1. Staff and patient accounts -------------------------------------
        db.add_all(build_staff())

        patient_users: Dict[str, User] = {}
        for p in PATIENTS:
            user = User(
                staff_or_mrn_id=p["mrn"],
                role="patient",
                username=patient_username(p),
                password_hash=get_password_hash(patient_password(p)),
                full_name=p["full_name"],
                phone=p["phone"],
                is_active=True,
                must_change_password=False,
            )
            db.add(user)
            patient_users[p["mrn"]] = user
        await db.flush()

        for p in PATIENTS:
            db.add(
                PatientProfile(
                    mrn=p["mrn"],
                    user_id=patient_users[p["mrn"]].id,
                    full_name=p["full_name"],
                    phone=p["phone"],
                    dob=p["dob"],
                    gender=p["gender"],
                    blood_group=p["blood_group"],
                    allergies=p["allergies"],
                    emergency_contact=None,
                    attendant_name=p["attendant_name"],
                    attendant_relation=p["attendant_relation"],
                    attendant_phone=p["attendant_phone"],
                    no_prior_visits=False,
                )
            )

        # 1b. Symptom checker masters ---------------------------------------
        db.add_all(build_disease_master())
        db.add_all(build_symptom_master())

        # 1c. Payment masters (billing reads these from the database) -------
        db.add_all(build_payment_methods())
        await db.flush()
        db.add_all(build_payment_types())
        await db.flush()

        # 2. OPD tokens -----------------------------------------------------
        patient_names = {p["mrn"]: p["full_name"] for p in PATIENTS}
        for t in TOKENS:
            db.add(
                OpdQueue(
                    id=t["id"],
                    token_number=t["token_number"],
                    patient_name=patient_names[t["mrn"]],
                    mrn=t["mrn"],
                    doctor_name=DOCTOR_NAME,
                    department=DOCTOR_DEPARTMENT,
                    chamber="Room 302",
                    fee=OPD_FEE,
                    status=t["status"],
                    priority="Routine",
                    token_issued_at=t["issued"],
                    estimated_time=t["estimated"],
                    created_at=minutes_ago(t["minutes_ago"]),
                )
            )

        # 3. Beds -----------------------------------------------------------
        for ward, bed_number, bed_type, rate in BEDS:
            is_occupied = bed_number == OCCUPIED_BED_NUMBER
            db.add(
                HospitalBed(
                    id=f"bed-{bed_number.lower()}",
                    ward_name=ward,
                    bed_number=bed_number,
                    bed_type=bed_type,
                    status="OCCUPIED" if is_occupied else "VACANT",
                    current_patient_mrn=OMAR_MRN if is_occupied else None,
                    current_patient_name="Omar Khan" if is_occupied else None,
                    daily_rate=rate,
                )
            )
        await db.flush()

        # 4. Omar's admission (closes TK-102) -------------------------------
        admitted_at = hours_ago(2)
        db.add(
            InpatientAdmission(
                id=ADMISSION_ID,
                mrn=OMAR_MRN,
                bed_id="bed-gw-101",
                opd_token_id="tok-tk-102",
                ward="General Ward A",
                bed_number=OCCUPIED_BED_NUMBER,
                attending_physician=DOCTOR_NAME,
                admitted_at=admitted_at,
                discharged_at=None,
                recovery_status="Stable",
                diagnosis="Bronchial asthma (J45.9)",
                is_active=True,
                bed_daily_rate=1500.0,  # GW-101 daily rate, copied at admission
            )
        )
        await db.flush()

        # 5. Consultations and medicines -----------------------------------
        liam_encounter = ClinicalEncounter(
            mrn=LIAM_MRN,
            opd_token_id="tok-tk-101",
            admission_id=None,
            last_doctor_name=DOCTOR_NAME,
            specialty=DOCTOR_DEPARTMENT,
            visit_date=day_string(3),
            facility=MAIN_FACILITY,
            visit_source="HOSPITAL",
            vitals={"systolic": 138, "diastolic": 88, "heart_rate": 76, "spo2": 98, "temperature": 98.6},
            subjective="Intermittent mild headache. Occasional ankle swelling in the evening. Taking medicines most days.",
            objective="BP 138/88 mmHg, pulse 76 bpm regular, SpO2 98% on room air. Chest clear. No pedal edema.",
            assessment="Essential hypertension, reasonably controlled. Hyperlipidemia on statin therapy.",
            plan="Continue amlodipine and atorvastatin. Low-salt diet. Review in one month with lipid profile.",
            primary_diagnosis="Hypertension (I10)",
            secondary_diagnosis=None,
            clinical_remarks="Routine follow-up.",
            prescriptions=[encounter_medicine_json(item) for item in LIAM_MEDICINES],
            symptoms=list(LIAM_SYMPTOMS),
            created_at=days_ago(3),
        )
        omar_encounter = ClinicalEncounter(
            mrn=OMAR_MRN,
            opd_token_id="tok-tk-102",
            admission_id=ADMISSION_ID,
            last_doctor_name=DOCTOR_NAME,
            specialty=DOCTOR_DEPARTMENT,
            visit_date=date.today().isoformat(),
            facility=MAIN_FACILITY,
            visit_source="HOSPITAL",
            vitals={"systolic": 124, "diastolic": 82, "heart_rate": 92, "spo2": 93, "temperature": 99.1},
            subjective="Breathlessness and wheeze since last night. Cough with scant sputum.",
            objective="Bilateral wheeze on auscultation. SpO2 93% on room air. Respiratory rate 24/min.",
            assessment="Acute asthma exacerbation requiring inpatient monitoring.",
            plan="Admit to general ward. IV fluids, IV antibiotic, regular monitoring. Reassess after 24 hours.",
            primary_diagnosis="Bronchial asthma (J45.9)",
            secondary_diagnosis=None,
            clinical_remarks="Admitted from OPD.",
            prescriptions=[],
            symptoms=list(OMAR_SYMPTOMS),
            created_at=hours_ago(2),
        )
        db.add_all([liam_encounter, omar_encounter])
        await db.flush()

        for item in LIAM_MEDICINES:
            db.add(
                Prescription(
                    id=item["id"],
                    mrn=LIAM_MRN,
                    encounter_id=liam_encounter.id,
                    item_type="MEDICINE",
                    medication_name=item["name"],
                    dosage=item["dosage"],
                    route=None,
                    frequency=item["frequency"],
                    meal="After Food",
                    instructions="Take orally for 30 days",
                    prescribed_by=DOCTOR_NAME,
                    status="active",
                    taken_today=False,
                    adherence_score=100,
                )
            )

        # 6. Vitals (seven readings each, 21 rows) ---------------------------
        db.add_all(build_vitals(LIAM_MRN, 138, 88, 76, 98, 102.0, 98.6))
        db.add_all(build_vitals(MAYA_MRN, 118, 76, 82, 99, 142.0, 98.4))
        db.add_all(build_vitals(OMAR_MRN, 124, 82, 92, 93, 96.0, 99.1, admission_id=ADMISSION_ID))

        # 7. Lab reports ----------------------------------------------------
        db.add(
            LabReport(
                id="lab-seed-liam-ua",
                mrn=LIAM_MRN,
                admission_id=None,
                patient_name="Liam Anderson",
                test_name="Urine Routine & Microscopy (R/M)",
                collection_date=day_string(10),
                file_path="",
                status="COMPLETED",
                biomarkers=[
                    {"name": "Glucose", "value": "Negative", "unit": "", "reference": "Negative", "flag": "NORMAL"},
                    {"name": "Protein", "value": "Trace", "unit": "", "reference": "Negative", "flag": "LOW"},
                ],
                ai_summary=None,
                has_critical=False,
            )
        )
        db.add(
            LabReport(
                id="lab-seed-maya-hba1c",
                mrn=MAYA_MRN,
                admission_id=None,
                patient_name="Maya Patel",
                test_name="HbA1c",
                collection_date=day_string(5),
                file_path="",
                status="COMPLETED",
                biomarkers=[
                    {"name": "HbA1c", "value": 8.2, "unit": "%", "reference": "4.0 - 5.6", "flag": "HIGH"},
                ],
                ai_summary=None,
                has_critical=False,
            )
        )
        db.add(
            LabReport(
                id="lab-seed-omar-cbc",
                mrn=OMAR_MRN,
                admission_id=None,
                patient_name="Omar Khan",
                test_name="Complete Blood Count (CBC)",
                collection_date=day_string(2),
                file_path="",
                status="COMPLETED",
                biomarkers=[
                    {"name": "WBC", "value": 13.8, "unit": "x10^3/uL", "reference": "4.0 - 11.0", "flag": "HIGH"},
                    {"name": "Eosinophils", "value": 9, "unit": "%", "reference": "1 - 6", "flag": "HIGH"},
                ],
                ai_summary=None,
                has_critical=False,
            )
        )
        # Pending lab order created by Omar's Chest X-ray (admission order below links to it).
        db.add(
            LabReport(
                id="lab-seed-omar-cxr",
                mrn=OMAR_MRN,
                admission_id=ADMISSION_ID,
                patient_name="Omar Khan",
                test_name="Chest X-ray",
                collection_date=date.today().isoformat(),
                file_path="",
                status="ORDERED",
                biomarkers=[],
                ai_summary=None,
                has_critical=False,
            )
        )
        # Pending lab order created by Liam's OPD CBC (OPD order below links to it).
        db.add(
            LabReport(
                id="lab-seed-liam-cbc",
                mrn=LIAM_MRN,
                admission_id=None,
                patient_name="Liam Anderson",
                test_name="Complete Blood Count (CBC)",
                collection_date=date.today().isoformat(),
                file_path="",
                status="ORDERED",
                biomarkers=[],
                ai_summary=None,
                has_critical=False,
            )
        )
        await db.flush()

        # 8. Price list -----------------------------------------------------
        for item_type, item_name, unit, unit_price in PRICE_LIST:
            db.add(
                PriceItem(
                    item_type=item_type,
                    item_name=item_name,
                    unit=unit,
                    unit_price=unit_price,
                    is_active=True,
                    updated_at=utc_now_naive(),
                )
            )
        await db.flush()

        # 9. Orders -------------------------------------------------------
        # Omar's four admission orders (order lines total 840).
        ordered_at = hours_ago(2)
        db.add_all(
            [
                AdmissionOrder(
                    id="ord-seed-0001",
                    admission_id=ADMISSION_ID,
                    mrn=OMAR_MRN,
                    order_type="IV_FLUID",
                    item_name="Normal Saline 0.9% 500 ml",
                    dose="500 ml",
                    route=None,
                    frequency="As ordered",
                    duration_days=None,
                    instructions=None,
                    quantity=2,
                    unit_price=90.0,
                    total_amount=180.0,
                    status="ACTIVE",
                    ordered_by=DOCTOR_NAME,
                    ordered_at=ordered_at,
                ),
                AdmissionOrder(
                    id="ord-seed-0002",
                    admission_id=ADMISSION_ID,
                    mrn=OMAR_MRN,
                    order_type="INJECTION",
                    item_name="Ceftriaxone 1 g IV/IM",
                    dose="1 g",
                    route="IV",
                    frequency="Twice Daily (BD)",
                    duration_days=1,
                    instructions=None,
                    quantity=2,
                    unit_price=120.0,
                    total_amount=240.0,
                    status="ACTIVE",
                    ordered_by=DOCTOR_NAME,
                    ordered_at=ordered_at,
                ),
                AdmissionOrder(
                    id="ord-seed-0003",
                    admission_id=ADMISSION_ID,
                    mrn=OMAR_MRN,
                    order_type="MEDICINE",
                    item_name="Paracetamol 500 mg",
                    dose="1 tablet",
                    route=None,
                    frequency="Thrice Daily (TDS)",
                    duration_days=3,
                    instructions=None,
                    quantity=10,
                    unit_price=2.0,
                    total_amount=20.0,
                    status="ACTIVE",
                    ordered_by=DOCTOR_NAME,
                    ordered_at=ordered_at,
                ),
                AdmissionOrder(
                    id="ord-seed-0004",
                    admission_id=ADMISSION_ID,
                    mrn=OMAR_MRN,
                    order_type="TEST",
                    item_name="Chest X-ray",
                    dose=None,
                    route=None,
                    frequency=None,
                    duration_days=None,
                    instructions=None,
                    quantity=1,
                    unit_price=400.0,
                    total_amount=400.0,
                    status="ACTIVE",
                    ordered_by=DOCTOR_NAME,
                    ordered_at=ordered_at,
                    lab_report_id="lab-seed-omar-cxr",
                ),
            ]
        )

        # Liam's two OPD orders from his consultation on TK-101 (total 360).
        visit_at = hours_ago(3)
        db.add_all(
            [
                OpdOrder(
                    id="opo-seed-0001",
                    opd_token_id="tok-tk-101",
                    mrn=LIAM_MRN,
                    order_type="TEST",
                    item_name="Complete Blood Count (CBC)",
                    dose=None,
                    route=None,
                    frequency=None,
                    duration_days=None,
                    instructions=None,
                    quantity=1,
                    unit_price=350.0,
                    total_amount=350.0,
                    ordered_by=DOCTOR_NAME,
                    ordered_at=visit_at,
                    lab_report_id="lab-seed-liam-cbc",
                    billing_removed=False,
                ),
                OpdOrder(
                    id="opo-seed-0002",
                    opd_token_id="tok-tk-101",
                    mrn=LIAM_MRN,
                    order_type="MEDICINE",
                    item_name="Paracetamol 500 mg",
                    dose="1 tablet",
                    route=None,
                    frequency="Thrice Daily (TDS)",
                    duration_days=2,
                    instructions=None,
                    quantity=5,
                    unit_price=2.0,
                    total_amount=10.0,
                    ordered_by=DOCTOR_NAME,
                    ordered_at=visit_at,
                    lab_report_id=None,
                    billing_removed=False,
                ),
            ]
        )

        # 10. Ledger: Omar's admission deposit only. No consultation fee is recorded as paid. -----
        db.add(
            FinancialLedger(
                id="LED-SEED-0001",
                mrn=OMAR_MRN,
                admission_id=ADMISSION_ID,
                opd_token_id=None,
                patient_name="Omar Khan",
                transaction_type=ADMISSION_DEPOSIT_LABEL,
                amount=ADMISSION_DEPOSIT,
                payment_method="CARD",
                payment_type="Axis Debit Card",
                reference="CARD-SEED-0001",
                status="PAID",
                created_at=admitted_at,
            )
        )

        # 11. Audit ---------------------------------------------------------
        db.add(
            AuditLog(
                actor_id="SYSTEM",
                role="system",
                action="Demo database seeded",
                ip_address="127.0.0.1",
                timestamp=utc_now_naive(),
            )
        )

        await db.commit()

    await engine.dispose()

    coded = sum(1 for d in DISEASES if d[6])
    print("Seed complete.")
    print(
        f"Staff: 4 | Patients: {len(PATIENTS)} | Tokens: {len(TOKENS)} | Beds: {len(BEDS)} | "
        f"Price items: {len(PRICE_LIST)} | Orders: 4 | OPD orders: 2 | "
        f"Ledger rows: 1 (total {ADMISSION_DEPOSIT}) | "
        f"Payment methods: {len(PAYMENT_METHOD_SEED)} | Payment types: {len(PAYMENT_TYPE_SEED)} | "
        f"Diseases: {len(DISEASES)} | Symptoms: {len(SYMPTOM_NAMES)}"
    )
    print(f"ICD-10 codes: {coded} of {len(DISEASES)} (Chronic cholestasis has none)")


if __name__ == "__main__":
    asyncio.run(seed())