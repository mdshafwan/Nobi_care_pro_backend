from app.routers.auth import router as auth_router
from app.routers.queue import router as queue_router
from app.routers.clinical import router as clinical_router
from app.routers.ops import router as ops_router
from app.routers.ai import router as ai_router

__all__ = [
    "auth_router",
    "queue_router",
    "clinical_router",
    "ops_router",
    "ai_router",
]