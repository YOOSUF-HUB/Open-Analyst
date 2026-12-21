"""
Conversation API routes (Phase 3, M3.4).

POST   /datasets/{dataset_id}/conversations       create a conversation
GET    /datasets/{dataset_id}/conversations       list a dataset's conversations
GET    /conversations/{conversation_id}           one conversation
DELETE /conversations/{conversation_id}           delete it and its assistant analyses
GET    /conversations/{conversation_id}/messages  message history, in order

None of these needs the LLM provider: they work while it is disabled or
misconfigured (M3.1-D11).  Sending messages, turn status, cancellation and
plans arrive with the turn runner in M5.

Handlers are plain ``def``: they wait for pooled database connections.  Every
handler acts for the owner from ``get_owner``; a conversation that is missing
and one owned by someone else give the same 404.  A running turn that blocks a
deletion raises ``TurnInProgressError``, which the application turns into a
409 naming the turn (``app.exceptions``).
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy.orm import Session

from app.api.v1.dependencies import get_owner
from app.config import Settings, get_settings
from app.database import get_db
from app.schemas.conversation import (
    ConversationDeleteResponse,
    ConversationListResponse,
    ConversationResponse,
    ConversationSummaryResponse,
    ErrorResponse,
    MessageListResponse,
    TurnConflictResponse,
)
from app.services.analysis.exceptions import (
    DatasetLoadError,
    DatasetNotReadyError,
    UnsupportedDatasetFormatError,
)
from app.services.analysis.records import DatasetNotFoundError
from app.services.conversation import messages, store
from app.services.conversation.errors import ConversationNotFoundError
from app.services.ownership import OwnerContext

router = APIRouter(tags=["conversations"])

MAX_PAGE_SIZE = 200
MAX_SEQ = 2_147_483_647  # conversation_messages.seq is a 32-bit integer

_NOT_FOUND = {404: {"model": ErrorResponse, "description": "Not found, or not yours"}}


@router.post(
    "/datasets/{dataset_id}/conversations",
    status_code=201,
    response_model=ConversationResponse,
    responses={
        400: {"model": ErrorResponse, "description": "The dataset is not profiled"},
        404: {"model": ErrorResponse, "description": "Dataset not found"},
    },
)
def create_conversation(
    dataset_id: uuid.UUID,
    response: Response,
    db: Session = Depends(get_db),
    owner: OwnerContext = Depends(get_owner),
) -> ConversationResponse:
    """Start an empty conversation about a profiled dataset."""
    try:
        view = store.create_conversation(db, owner, dataset_id)
    except DatasetNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except DatasetNotReadyError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except (DatasetLoadError, UnsupportedDatasetFormatError) as exc:
        # Same statuses as submitting an analysis on such a dataset.
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    response.headers["Location"] = f"/api/v1/conversations/{view.id}"
    return ConversationResponse.from_view(view)


@router.get(
    "/datasets/{dataset_id}/conversations",
    response_model=ConversationListResponse,
    responses={404: {"model": ErrorResponse, "description": "Dataset not found"}},
)
def list_conversations(
    dataset_id: uuid.UUID,
    limit: int = Query(default=50, ge=1, le=MAX_PAGE_SIZE),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
    owner: OwnerContext = Depends(get_owner),
) -> ConversationListResponse:
    """The caller's conversations about a dataset, newest first."""
    try:
        summaries, total = store.list_conversations(
            db, owner, dataset_id, limit=limit, offset=offset
        )
    except DatasetNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return ConversationListResponse(
        dataset_id=dataset_id,
        conversations=[ConversationSummaryResponse.from_summary(s) for s in summaries],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get(
    "/conversations/{conversation_id}",
    response_model=ConversationResponse,
    responses=_NOT_FOUND,
)
def get_conversation(
    conversation_id: uuid.UUID,
    db: Session = Depends(get_db),
    owner: OwnerContext = Depends(get_owner),
    settings: Settings = Depends(get_settings),
) -> ConversationResponse:
    """One conversation.  A turn whose process died is ended first (recovery)."""
    try:
        view = store.get_conversation(db, owner, conversation_id, settings=settings)
    except ConversationNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return ConversationResponse.from_view(view)


@router.delete(
    "/conversations/{conversation_id}",
    response_model=ConversationDeleteResponse,
    responses={
        **_NOT_FOUND,
        409: {"model": TurnConflictResponse, "description": "A turn is still running"},
    },
)
def delete_conversation(
    conversation_id: uuid.UUID,
    db: Session = Depends(get_db),
    owner: OwnerContext = Depends(get_owner),
) -> ConversationDeleteResponse:
    """Delete a conversation with its turns, messages, plans, audit rows and
    assistant analyses.  Manual analyses and token usage are kept."""
    try:
        store.delete_conversation(db, owner, conversation_id)
    except ConversationNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return ConversationDeleteResponse(
        message="Conversation deleted.", conversation_id=conversation_id
    )


@router.get(
    "/conversations/{conversation_id}/messages",
    response_model=MessageListResponse,
    responses=_NOT_FOUND,
)
def list_messages(
    conversation_id: uuid.UUID,
    after_seq: int = Query(
        default=0, ge=0, le=MAX_SEQ, description="Return messages with a higher `seq`."
    ),
    limit: int = Query(default=50, ge=1, le=MAX_PAGE_SIZE),
    db: Session = Depends(get_db),
    owner: OwnerContext = Depends(get_owner),
) -> MessageListResponse:
    """Messages in ascending ``seq`` order.  Page with ``next_after_seq``."""
    try:
        page = messages.list_messages(db, owner, conversation_id, after_seq=after_seq, limit=limit)
    except ConversationNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return MessageListResponse.from_page(conversation_id, page)
