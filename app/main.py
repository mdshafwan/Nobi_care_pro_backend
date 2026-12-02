import asyncio
import contextlib
import logging
from contextlib import asynccontextmanager



from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware



from app.core.config import settings
from app.core.database import AsyncSessionLocal, init_db
from app.core.websocket import ws_manager
from app.routers import (
    auth_router,
    queue_router,
    clinical_router,
    ops_router,
    ai_router,
)
from app.routers.patients import router as patients_router  # NEW
from app.routers.masters import router as masters_router    # NEW
from app.routers.care_messages import router as care_router  # NEW
from app.routers.billing import router as billing_router    # NEW
from app.routers.payment_masters import router as payment_masters_router  # NEW (admin payment masters)
from app.routers.ward_masters import router as ward_masters_router, backfill_wards_from_beds  # NEW (admin ward and bed masters)
from app.routers.price_masters import router as price_masters_router  # NEW (admin price list masters)
from app.routers.disease_symptom_masters import router as clinical_masters_router  # NEW (admin diseases and symptoms)
from app.routers.custom_billing import router as custom_billing_router  # NEW (admin custom billing list)
from app.routers.ledger_manual import router as ledger_manual_router  # NEW (admin manual ledger entries)
from app.routers.staff_users import router as staff_users_router  # NEW (admin staff and patient accounts)
from app.routers.ai_settings import router as ai_settings_router  # NEW (admin AI service address and role keys)
from app.services.care_cleanup import run_care_cleanup       # NEW



logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("nobicare.main")



CARE_CLEANUP_INTERVAL_SECONDS = 60 * 60  # once per hour




async def _care_cleanup_loop() -> None:
    """Runs the care message cleanup now, then once every hour. Errors never stop the loop."""
    while True:
        try:
            async with AsyncSessionLocal() as session:
                await run_care_cleanup(session)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Care cleanup failed. It will retry in one hour.")
        await asyncio.sleep(CARE_CLEANUP_INTERVAL_SECONDS)




@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup: Initialize DB schema & pgvector extension
    print(f"🚀 Initializing {settings.PROJECT_NAME} Database...")
    await init_db()
    print("✅ Database tables and extensions verified.")



    # NEW: create ward rows for any bed ward names that do not have one yet (safe to rerun)
    async with AsyncSessionLocal() as session:
        created_wards = await backfill_wards_from_beds(session)
    print(f"🏥 Ward backfill complete. New wards created: {created_wards}")



    cleanup_task = asyncio.create_task(_care_cleanup_loop())
    print("🧹 Care message cleanup scheduled (hourly).")



    yield



    # Shutdown logic
    cleanup_task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await cleanup_task
    print("🛑 Shutting down backend gracefully...")




app = FastAPI(
    title=settings.PROJECT_NAME,
    description="Enterprise Hospital Information System with Clinical AI CDSS & Real-time Live OPD Queue",
    version="1.0.0",
    lifespan=lifespan,
)




# ==========================================
# CORS Configuration (Allows React Vite client)
# ==========================================
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "http://localhost:3000",
        "http://127.0.0.1:3000",
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["*"],
)



# Lab report files are NOT served as public static files.
# They are only released through login-checked endpoints.



# ==========================================
# Register API Routers
# ==========================================
app.include_router(auth_router)
app.include_router(queue_router)
app.include_router(clinical_router)
app.include_router(ops_router)
app.include_router(ai_router)
app.include_router(patients_router)  # NEW
app.include_router(masters_router)   # NEW
app.include_router(care_router)      # NEW
app.include_router(billing_router)   # NEW
app.include_router(payment_masters_router)  # NEW (admin payment masters)
app.include_router(ward_masters_router)     # NEW (admin ward and bed masters)
app.include_router(price_masters_router)    # NEW (admin price list masters)
app.include_router(clinical_masters_router) # NEW (admin diseases and symptoms)
app.include_router(custom_billing_router)   # NEW (admin custom billing list)
app.include_router(ledger_manual_router)    # NEW (admin manual ledger entries)
app.include_router(staff_users_router)      # NEW (admin staff and patient accounts)
app.include_router(ai_settings_router)      # NEW (admin AI service address and role keys)




# ==========================================
# WebSocket Hubs for Live Frontend Sync
# ==========================================
@app.websocket("/ws/queue")
async def websocket_queue_endpoint(websocket: WebSocket):
    """Real-time live OPD queue updates for /patient-token and /receptionist-requests"""
    await ws_manager.connect(websocket, channel="queue")
    try:
        while True:
            # Keep connection alive & handle incoming pings
            await websocket.receive_text()
    except WebSocketDisconnect:
        ws_manager.disconnect(websocket, channel="queue")




@app.websocket("/ws/triage")
async def websocket_triage_endpoint(websocket: WebSocket):
    """High-acuity emergency alerts (ESI-1 / ESI-2) for doctor dashboards"""
    await ws_manager.connect(websocket, channel="triage")
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        ws_manager.disconnect(websocket, channel="triage")




# ==========================================
# Health Check / Root
# ==========================================
@app.get("/")
def home():
    return {
        "status": "online",
        "system": settings.PROJECT_NAME,
        "docsUrl": "/docs",
        "websocketQueue": "/ws/queue",
        "websocketTriage": "/ws/triage",
    }