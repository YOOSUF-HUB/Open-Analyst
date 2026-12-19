"""Conversations: create, read, list, delete."""

from __future__ import annotations

import uuid

from sqlalchemy import and_, func, select
from sqlalchemy.orm import Session

from app.config import Settings
from app.models.conversation import Conversation, ConversationTurn
from app.models.dataset import Dataset
from app.services.analysis.dataset_loader import require_analysable
from app.services.analysis.records import DatasetNotFoundError
from app.services.conversation.errors import TurnInProgressError
from app.services.conversation.locking import (
    db_now,
    lock_conversation,
    lock_dataset,
    require_conversation,
    transaction,
)
from app.services.conversation.turns import active_turn, recover_if_stale, resting_status
from app.services.conversation.views import (
    ACTIVE_TURN_STATUSES,
    ConversationSummary,
    ConversationView,
)
from app.services.ownership import OwnerContext, can_access_dataset, owned_by

MAX_PAGE_SIZE = 200


def create_conversation(
    db: Session, owner: OwnerContext, dataset_id: uuid.UUID
) -> ConversationView:
    """Start an empty conversation.  The dataset must be profiled, or the typed
    errors of ``require_analysable`` are raised.  No LLM provider is needed."""
    with transaction(db):
        dataset = lock_dataset(db, dataset_id)
        if dataset is None or not can_access_dataset(owner, dataset_id):
            raise DatasetNotFoundError(dataset_id)
        require_analysable(dataset)
        conversation = Conversation(
            id=uuid.uuid4(),
            dataset_id=dataset_id,
            owner_guest_id=owner.guest_id,
            owner_user_id=owner.user_id,
        )
        db.add(conversation)
        db.flush()
        return ConversationView.of(conversation, None)


def get_conversation(
    db: Session, owner: OwnerContext, conversation_id: uuid.UUID, *, settings: Settings
) -> ConversationView:
    """Read a conversation; first ends its active turn if that was interrupted."""
    view, stale = _read(db, owner, conversation_id)
    if stale:
        recover_if_stale(db, conversation_id, settings=settings)
        view, _ = _read(db, owner, conversation_id)
    return view


def _read(
    db: Session, owner: OwnerContext, conversation_id: uuid.UUID
) -> tuple[ConversationView, bool]:
    with transaction(db):
        conversation = require_conversation(db, owner, conversation_id)
        turn = active_turn(db, conversation_id)
        stale = turn is not None and turn.lease_expires_at <= db_now(db)
        return ConversationView.of(conversation, turn), stale


def list_conversations(
    db: Session, owner: OwnerContext, dataset_id: uuid.UUID, *, limit: int, offset: int
) -> tuple[list[ConversationSummary], int]:
    """Newest first, with the total.  Never writes: an interrupted turn is only
    shown as no longer processing."""
    limit = max(1, min(limit, MAX_PAGE_SIZE))
    with transaction(db):
        exists = db.scalar(select(Dataset.id).where(Dataset.id == dataset_id))
        if exists is None or not can_access_dataset(owner, dataset_id):
            raise DatasetNotFoundError(dataset_id)
        mine = (Conversation.dataset_id == dataset_id, owned_by(owner))
        total = db.scalar(select(func.count()).select_from(Conversation).where(*mine))
        now = db_now(db)
        rows = db.execute(
            select(Conversation, ConversationTurn.lease_expires_at)
            .outerjoin(
                ConversationTurn,
                and_(
                    ConversationTurn.conversation_id == Conversation.id,
                    ConversationTurn.status.in_(ACTIVE_TURN_STATUSES),
                ),
            )
            .where(*mine)
            .order_by(Conversation.created_at.desc(), Conversation.id.desc())
            .limit(limit)
            .offset(offset)
        )
        summaries = [
            ConversationSummary(
                id=c.id,
                dataset_id=c.dataset_id,
                title=c.title,
                status=resting_status(c.state) if lease and lease <= now else c.status,
                created_at=c.created_at,
                updated_at=c.updated_at,
                last_message_at=c.last_message_at,
            )
            for c, lease in rows
        ]
        return summaries, int(total or 0)


def delete_conversation(db: Session, owner: OwnerContext, conversation_id: uuid.UUID) -> None:
    """Delete a conversation and everything in it, including its assistant
    analyses.  Refused while a turn is running; an interrupted one is no obstacle."""
    with transaction(db):
        conversation = lock_conversation(db, conversation_id, owner)
        turn = active_turn(db, conversation_id)
        if turn is not None and turn.lease_expires_at > db_now(db):
            raise TurnInProgressError(turn.id)
        db.delete(conversation)
