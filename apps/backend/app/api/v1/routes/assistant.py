"""
Assistant routes (Phase 3, M2).

GET /assistant/status   whether the LLM provider is configured.  Never
                        contacts the provider and never returns secrets.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends

from app.config import Settings, get_settings
from app.services.llm.factory import AssistantStatus, assistant_status

router = APIRouter(prefix="/assistant", tags=["assistant"])


@router.get("/status", response_model=AssistantStatus)
def get_assistant_status(settings: Settings = Depends(get_settings)) -> AssistantStatus:
    return assistant_status(settings)
