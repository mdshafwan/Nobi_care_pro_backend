import json
import logging
import os
from datetime import datetime
from typing import List, Optional


from fastapi import APIRouter, Depends, UploadFile, File, BackgroundTasks, HTTPException
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import func, select



from app.core.config import settings
from app.core.database import get_db
from app.core.security import get_current_user, require_roles
from app.models.domain import User, LabReport, utc_now_naive
from app.models.symptom_check import SymptomCheck
from app.schemas.api_schemas import (
    LegacyPredictionRequest,
    LegacyPredictionResponse,
    DifferentialPredictionResponse,
    AgentChatRequest,
    AgentChatResponse,
    LabReportOut,
    BiomarkerItem,
)
from app.services.ml_service import ml_service
from app.services.ocr_service import (
    ocr_service,
    parse_biomarkers,
    OcrReadError,
    READ_FAILED_MESSAGE,
)
from app.services.agent_service import agent_service
from app.routers.ai_settings import load_role_api_key, load_ai_base_url



logger = logging.getLogger(__name__)



router = APIRouter(tags=["AI Engine, OCR & Agentic Copilot"])



# Roles that have their own chat key on the admin page.
CHAT_ROLES = ("receptionist", "doctor", "patient")
ADMIN_NO_CHAT_MESSAGE = "AI chat is not set up for this role."


# Lab upload rules
ALLOWED_LAB_EXTENSIONS = (".pdf", ".png", ".jpg", ".jpeg")
MAX_LAB_FILE_BYTES = 10 * 1024 * 1024  # 10 MB
NOT_STATED = "Not stated in report"
UPLOAD_PENDING_NAME = "Processing Document..."
UPLOAD_PENDING_DATE = "Processing"
NO_VALUES_MESSAGE = "No lab values could be read from this file. Nothing was saved as a result."



def _text_or(value, default: str) -> str:
    """Returns the cleaned text, or the default when the value is missing or blank."""
    if isinstance(value, str) and value.strip():
        return value.strip()
    return default



def _file_matches_type(ext: str, head: bytes) -> bool:
    """Checks the file's first bytes, so a renamed file of another type is refused."""
    if ext == ".pdf":
        return head.startswith(b"%PDF")
    if ext == ".png":
        return head.startswith(b"\x89PNG\r\n\x1a\n")
    if ext in (".jpg", ".jpeg"):
        return head.startswith(b"\xff\xd8\xff")
    return False



def _write_bytes(path: str, data: bytes) -> None:
    with open(path, "wb") as buffer:
        buffer.write(data)



def _biomarker_out(item: dict) -> dict:
    """Makes one stored biomarker match the response shape. Older rows may hold numbers or gaps."""
    value = item.get("value")
    value_text = str(value).strip() if value is not None else ""
    return {
        "analyte": _text_or(item.get("analyte"), NOT_STATED),
        "value": _text_or(value_text, NOT_STATED),
        "unit": _text_or(item.get("unit"), NOT_STATED),
        "ref_range": _text_or(item.get("ref_range"), NOT_STATED),
        "status": _text_or(item.get("status"), NOT_STATED),
    }



def _lab_report_out(report: LabReport) -> LabReportOut:
    """Builds the lab response by name. The database column ai_summary is returned as message."""
    stored = report.biomarkers if isinstance(report.biomarkers, list) else []
    return LabReportOut(
        id=report.id,
        mrn=report.mrn,
        patient_name=report.patient_name,
        test_name=report.test_name,
        collection_date=report.collection_date,
        status=report.status,
        biomarkers=[BiomarkerItem(**_biomarker_out(b)) for b in stored if isinstance(b, dict)],
        message=report.ai_summary,
        raw_text=report.raw_text,
    )



# ==========================================
# 1. LEGACY ENDPOINT (Unauthenticated Test Compatibility)
# ==========================================
@router.post("/predict", response_model=LegacyPredictionResponse)
def legacy_predict(data: LegacyPredictionRequest):
    """Preserves 100% backward compatibility with your original trained model test script"""
    return ml_service.predict_legacy(data.symptoms)



# ==========================================
# 2. ENHANCED DIFFERENTIAL DIAGNOSIS (STRICTLY PATIENT ONLY)
# ==========================================
@router.post(
    "/api/ai/predict-differential",
    response_model=DifferentialPredictionResponse,
    dependencies=[Depends(require_roles(["patient"]))],
)
async def predict_differential(
    data: LegacyPredictionRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    STRICT PATIENT SELF-TRIAGE:
    Only logged-in patients can run the 132-indicator symptom differential
    to calculate their ESI Acuity level before requesting an OPD token.
    Each real result is counted in symptom_checks (result only, no symptom list).
    """
    # Copy the user's values into plain variables before any database work.
    # A failed commit expires the ORM user object, so it must not be read later.
    saved_mrn = current_user.staff_or_mrn_id
    saved_user_id = str(current_user.id)


    # The model call is CPU work, so it runs off the event loop.
    result = await run_in_threadpool(ml_service.predict_differential, data.symptoms)


    # Save only a real result. The "System Initializing" reply has no differentials.
    if result.get("topDifferentials"):
        try:
            db.add(
                SymptomCheck(
                    mrn=saved_mrn,
                    patient_user_id=saved_user_id,
                    top_disease=str(result.get("disease", ""))[:150],
                    esi_level=str(result.get("esiLevel", ""))[:20],
                )
            )
            await db.commit()
        except Exception:
            await db.rollback()
            logger.exception("Could not save symptom check for %s", saved_mrn)


    return result



# ==========================================
# 3. LAB DIAGNOSTICS OCR EXTRACTION
# ==========================================
async def process_lab_ocr_background(report_id: str, file_path: str):
    """
    Background pipeline: read the PDF's own text (or OCR the image or scanned page),
    then turn printed lines into biomarkers with plain rules. No AI service and no key.
    """
    from app.core.database import AsyncSessionLocal


    async with AsyncSessionLocal() as db:
        res = await db.execute(select(LabReport).where(LabReport.id == report_id))
        report = res.scalar_one_or_none()
        if not report:
            return


        try:
            raw_text = await run_in_threadpool(ocr_service.extract_text_from_file, file_path)
            # Save the text first, so the page can show what was read even when no values are found.
            report.raw_text = raw_text


            biomarkers = parse_biomarkers(raw_text)
            if not biomarkers:
                raise OcrReadError(NO_VALUES_MESSAGE)


            # The plain parser does not read the test name or collection date yet.
            # Show "Not stated in report" rather than a guess.
            report.test_name = NOT_STATED
            report.collection_date = NOT_STATED
            report.biomarkers = biomarkers
            report.ai_summary = None
            report.status = "COMPLETED"
        except OcrReadError as e:
            report.test_name = NOT_STATED
            report.collection_date = NOT_STATED
            report.status = "FAILED"
            report.ai_summary = str(e)
        except Exception:
            logger.exception("Lab report %s could not be processed", report_id)
            report.test_name = NOT_STATED
            report.collection_date = NOT_STATED
            report.status = "FAILED"
            report.ai_summary = READ_FAILED_MESSAGE


        await db.commit()



@router.post("/api/ai/lab-upload", response_model=LabReportOut)
async def upload_lab_report(
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Patient uploads their own lab report (PDF/PNG/JPG/JPEG, max 10 MB) for text reading and biomarker extraction"""
    if current_user.role != "patient":
        raise HTTPException(
            status_code=403,
            detail="Only patients can upload lab reports. Nothing was saved.",
        )


    own_mrn = (current_user.staff_or_mrn_id or "").strip()
    if not own_mrn:
        raise HTTPException(
            status_code=403,
            detail="No patient record is linked to this login. Nothing was saved.",
        )


    file_ext = os.path.splitext(file.filename or "")[1].lower()
    if file_ext not in ALLOWED_LAB_EXTENSIONS:
        raise HTTPException(
            status_code=422,
            detail="Choose a PDF, PNG, JPG or JPEG file. Nothing was saved.",
        )


    # Read one byte past the limit, so a too-large file is detected without loading it all.
    data = await file.read(MAX_LAB_FILE_BYTES + 1)
    if len(data) > MAX_LAB_FILE_BYTES:
        raise HTTPException(
            status_code=413,
            detail="The file is larger than 10 MB. Nothing was saved.",
        )
    if not data:
        raise HTTPException(status_code=422, detail="The file is empty. Nothing was saved.")
    if not _file_matches_type(file_ext, data[:8]):
        raise HTTPException(
            status_code=422,
            detail="The file does not match its type. Nothing was saved.",
        )


    os.makedirs(settings.UPLOAD_DIR, exist_ok=True)
    report_id = f"LAB-{os.urandom(4).hex().upper()}"
    saved_path = os.path.join(settings.UPLOAD_DIR, f"{report_id}{file_ext}")
    await run_in_threadpool(_write_bytes, saved_path, data)


    patient_name = (current_user.full_name or "").strip() or own_mrn


    new_report = LabReport(
        id=report_id,
        mrn=own_mrn,
        patient_name=patient_name,
        test_name=UPLOAD_PENDING_NAME,
        collection_date=UPLOAD_PENDING_DATE,
        file_path=saved_path,
        status="PROCESSING",
        biomarkers=[],
        has_critical=False,
    )
    db.add(new_report)
    await db.commit()
    await db.refresh(new_report)


    # Schedule background reading without blocking the API
    background_tasks.add_task(process_lab_ocr_background, report_id, saved_path)


    return _lab_report_out(new_report)



@router.get("/api/ai/lab-reports/{mrn}", response_model=List[LabReportOut])
async def get_patient_lab_reports(
    mrn: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Lists lab reports for one MRN. Patients see only their own. Doctors see any patient."""
    if current_user.role == "patient":
        own_mrn = (current_user.staff_or_mrn_id or "").strip()
        if mrn != own_mrn:
            raise HTTPException(status_code=403, detail="You can only see your own lab reports.")
    elif current_user.role != "doctor":
        raise HTTPException(
            status_code=403,
            detail="Only the patient or their doctor can see lab reports.",
        )


    result = await db.execute(
        select(LabReport)
        .where(LabReport.mrn == mrn)
        .order_by(LabReport.created_at.desc())
    )
    return [_lab_report_out(report) for report in result.scalars().all()]



# ==========================================
# 3b. AI USAGE SUMMARY FOR ADMIN ANALYTICS
# ==========================================
def _last_six_months(now: datetime):
    """Returns (year, month) pairs for the last six months, oldest first."""
    months = []
    year, month = now.year, now.month
    for back in range(5, -1, -1):
        m = month - back
        y = year
        while m <= 0:
            m += 12
            y -= 1
        months.append((y, m))
    return months



@router.get("/api/ai/admin-summary", dependencies=[Depends(require_roles(["admin"]))])
async def get_ai_admin_summary(
    db: AsyncSession = Depends(get_db),
):
    """
    Real AI usage counts for the admin analytics page.
    - symptomChecksTotal: differential checks saved for logged-in patients.
    - ocrReportsTotal: uploaded lab reports whose reading finished (status COMPLETED).
    - monthly: the last 6 months, oldest first. Anonymous /predict checks are not counted.
    """
    months = _last_six_months(utc_now_naive())
    start_year, start_month = months[0]
    window_start = datetime(start_year, start_month, 1)


    total_checks_res = await db.execute(select(func.count(SymptomCheck.id)))
    symptom_total = total_checks_res.scalar() or 0


    # Only real uploads count. Seed rows have an empty file_path and are excluded.
    ocr_filter = (
        LabReport.file_path.isnot(None),
        LabReport.file_path != "",
        func.upper(LabReport.status) == "COMPLETED",
    )


    total_ocr_res = await db.execute(select(func.count(LabReport.id)).where(*ocr_filter))
    ocr_total = total_ocr_res.scalar() or 0


    recent_checks_res = await db.execute(
        select(SymptomCheck.created_at).where(SymptomCheck.created_at >= window_start)
    )
    recent_ocr_res = await db.execute(
        select(LabReport.created_at).where(*ocr_filter, LabReport.created_at >= window_start)
    )


    check_counts = {}
    for (created,) in recent_checks_res.all():
        if created is None:
            continue
        key = (created.year, created.month)
        check_counts[key] = check_counts.get(key, 0) + 1


    ocr_counts = {}
    for (created,) in recent_ocr_res.all():
        if created is None:
            continue
        key = (created.year, created.month)
        ocr_counts[key] = ocr_counts.get(key, 0) + 1


    monthly = [
        {
            "month": datetime(y, m, 1).strftime("%b %Y"),
            "monthKey": f"{y:04d}-{m:02d}",
            "symptomChecks": check_counts.get((y, m), 0),
            "ocrReports": ocr_counts.get((y, m), 0),
        }
        for (y, m) in months
    ]


    return {
        "symptomChecksTotal": symptom_total,
        "ocrReportsTotal": ocr_total,
        "hasData": symptom_total > 0 or ocr_total > 0,
        "monthly": monthly,
    }



# ==========================================
# 4. AGENTIC AI COPILOT (Groq / LLM)
# ==========================================
@router.post("/api/ai/chat", response_model=AgentChatResponse)
async def agent_chat(
    req: AgentChatRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Role-scoped non-streaming Agentic Assistant query, using the key saved for the user's role"""
    if current_user.role not in CHAT_ROLES:
        return AgentChatResponse(reply=ADMIN_NO_CHAT_MESSAGE, role_scope=current_user.role)


    context = {"userId": current_user.id, "userRole": current_user.role}
    if req.patient_mrn:
        context["patientMrn"] = req.patient_mrn


    api_key = await load_role_api_key(db, current_user.role)
    base_url = await load_ai_base_url(db)


    reply = await agent_service.generate_response(
        message=req.message,
        role=current_user.role,
        context=context,
        api_key=api_key,
        base_url=base_url,
    )
    return AgentChatResponse(reply=reply, role_scope=current_user.role)



async def _single_message_stream(text: str):
    """SSE stream that sends one message and ends. Used when the role has no chat key."""
    yield f"data: {json.dumps({'error': text})}\n\n"
    yield "data: [DONE]\n\n"



@router.get("/api/ai/chat/stream")
async def agent_chat_stream(
    message: str,
    mrn: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Real-time Server-Sent Events (SSE) AI Copilot token streaming, using the key saved for the user's role"""
    if current_user.role not in CHAT_ROLES:
        return StreamingResponse(
            _single_message_stream(ADMIN_NO_CHAT_MESSAGE),
            media_type="text/event-stream",
        )


    context = {"userRole": current_user.role}
    if mrn:
        context["patientMrn"] = mrn


    # Read the key before streaming starts, while the database session is still open.
    api_key = await load_role_api_key(db, current_user.role)
    base_url = await load_ai_base_url(db)


    return StreamingResponse(
        agent_service.stream_response(
            message=message,
            role=current_user.role,
            context=context,
            api_key=api_key,
            base_url=base_url,
        ),
        media_type="text/event-stream",
    )