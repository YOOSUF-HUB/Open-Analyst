"""Messages: the only code that writes ``conversation_messages``."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings
from app.models.conversation import Conversation, ConversationMessage, ConversationTurn
from app.services.conversation.content import MessageDraft, check_message
from app.services.conversation.locking import require_conversation, transaction
from app.services.conversation.views import MessagePage, MessageView
from app.services.ownership import OwnerContext

MAX_PAGE_SIZE = 200


def add_messages(
    db: Session,
    conversation: Conversation,
    turn: ConversationTurn,
    drafts: Sequence[MessageDraft],
    *,
    now: datetime,
    settings: Settings,
) -> None:
    """Append messages inside the caller's transaction.

    ``conversation`` must be locked: its row lock is what makes ``seq``
    gapless and unique.
    """
    if turn.conversation_id != conversation.id:
        raise ValueError("The turn belongs to another conversation.")
    for draft in drafts:
        check_message(draft, settings)
        conversation.last_seq += 1
        conversation.last_message_at = now
        db.add(
            ConversationMessage(
                id=uuid.uuid4(),
                conversation_id=conversation.id,
                turn_id=turn.id,
                seq=conversation.last_seq,
                created_at=now,
                **draft.model_dump(),
            )
        )


def turn_messages(db: Session, turn_id: uuid.UUID) -> list[MessageView]:
    rows = db.scalars(
        select(ConversationMessage)
        .where(ConversationMessage.turn_id == turn_id)
        .order_by(ConversationMessage.seq)
    )
    return [MessageView.of(row) for row in rows]


def list_messages(
    db: Session,
    owner: OwnerContext,
    conversation_id: uuid.UUID,
    *,
    after_seq: int = 0,
    limit: int = 50,
) -> MessagePage:
    """Messages in order, starting after ``after_seq``."""
    limit = max(1, min(limit, MAX_PAGE_SIZE))
    with transaction(db):
        require_conversation(db, owner, conversation_id)
        rows = db.scalars(
            select(ConversationMessage)
            .where(
                ConversationMessage.conversation_id == conversation_id,
                ConversationMessage.seq > after_seq,
            )
            .order_by(ConversationMessage.seq)
            .limit(limit + 1)
        ).all()
        return MessagePage([MessageView.of(r) for r in rows[:limit]], has_more=len(rows) > limit)
