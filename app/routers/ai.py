import logging
import os
import shutil
from datetime import datetime
from typing import List, Optional


from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Form, BackgroundTasks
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
)
from app.services.ml_service import ml_service
from app.services.ocr_service import ocr_service
from app.services.agent_service import agent_service
from app.utils.helpers import get_current_date_str



logger = logging.getLogger(__name__)


router = APIRouter(tags=["AI Engine, OCR & Agentic Copilot"])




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
    """Background pipeline: EasyOCR text extraction -> Structured LLM Biomarker extraction"""
    from app.core.database import AsyncSessionLocal
    async with AsyncSessionLocal() as db:
        res = await db.execute(select(LabReport).where(LabReport.id == report_id))
        report = res.scalar_one_or_none()
        if not report:
            return



        try:
            raw_text = ocr_service.extract_text_from_file(file_path)
            structured = await ocr_service.parse_biomarkers_with_llm(raw_text)



            report.test_name = structured.get("testName", "Diagnostic Panel")
            report.collection_date = structured.get("collectionDate", get_current_date_str())
            report.biomarkers = structured.get("biomarkers", [])
            report.has_critical = structured.get("hasCritical", False)
            report.ai_summary = structured.get("aiSummary", "OCR extraction completed.")
            report.status = "COMPLETED"
        except Exception as e:
            report.status = "FAILED"
            report.ai_summary = f"Extraction failed: {str(e)}"



        await db.commit()




@router.post("/api/ai/lab-upload", response_model=LabReportOut)
async def upload_lab_report(
    background_tasks: BackgroundTasks,
    mrn: str = Form(...),
    patient_name: str = Form(...),
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Uploads lab report (PDF/Image) for asynchronous EasyOCR & AI biomarker extraction"""
    report_id = f"LAB-{os.urandom(4).hex().upper()}"
    file_ext = os.path.splitext(file.filename)[1]
    saved_filename = f"{report_id}{file_ext}"
    saved_path = os.path.join(settings.UPLOAD_DIR, saved_filename)



    with open(saved_path, "wb") as buffer:
        shutil.copyfileobj(file.file, buffer)



    new_report = LabReport(
        id=report_id,
        mrn=mrn,
        patient_name=patient_name,
        test_name="Processing Document...",
        collection_date=get_current_date_str(),
        file_path=saved_path,
        status="PROCESSING",
        biomarkers=[],
        has_critical=False,
    )
    db.add(new_report)
    await db.commit()
    await db.refresh(new_report)



    # Schedule background OCR & LLM processing without blocking the API
    background_tasks.add_task(process_lab_ocr_background, report_id, saved_path)



    return new_report




@router.get("/api/ai/lab-reports/{mrn}", response_model=List[LabReportOut])
async def get_patient_lab_reports(
    mrn: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Lists all parsed lab diagnostics for a specific patient MRN"""
    result = await db.execute(
        select(LabReport)
        .where(LabReport.mrn == mrn)
        .order_by(LabReport.created_at.desc())
    )
    return result.scalars().all()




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
    - ocrReportsTotal: uploaded lab reports whose OCR finished (status COMPLETED).
    - monthly: the last 6 months, oldest first. Anonymous /predict checks are not counted.
    """
    months = _last_six_months(utc_now_naive())
    start_year, start_month = months[0]
    window_start = datetime(start_year, start_month, 1)


    total_checks_res = await db.execute(select(func.count(SymptomCheck.id)))
    symptom_total = total_checks_res.scalar() or 0


    ocr_filter = (
        LabReport.file_path.isnot(None),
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
):
    """Role-scoped non-streaming Agentic Assistant query"""
    context = {"userId": current_user.id, "userRole": current_user.role}
    if req.patient_mrn:
        context["patientMrn"] = req.patient_mrn



    reply = await agent_service.generate_response(
        message=req.message,
        role=current_user.role,
        context=context,
    )
    return AgentChatResponse(reply=reply, role_scope=current_user.role)




@router.get("/api/ai/chat/stream")
async def agent_chat_stream(
    message: str,
    mrn: Optional[str] = None,
    current_user: User = Depends(get_current_user),
):
    """Real-time Server-Sent Events (SSE) AI Copilot token streaming"""
    context = {"userRole": current_user.role}
    if mrn:
        context["patientMrn"] = mrn



    return StreamingResponse(
        agent_service.stream_response(
            message=message,
            role=current_user.role,
            context=context,
        ),
        media_type="text/event-stream",
    )