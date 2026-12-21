from fastapi import APIRouter

from app.api.v1.routes.analyses import router as analyses_router
from app.api.v1.routes.assistant import router as assistant_router
from app.api.v1.routes.conversations import router as conversations_router
from app.api.v1.routes.datasets import router as datasets_router
from app.api.v1.routes.health import router as health_router

api_router = APIRouter(prefix="/api/v1")
api_router.include_router(health_router)
api_router.include_router(datasets_router)
api_router.include_router(analyses_router)
api_router.include_router(assistant_router)
api_router.include_router(conversations_router)
