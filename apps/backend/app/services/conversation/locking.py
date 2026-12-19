"""
Transactions and the one lock order of the conversation tables.

Every transaction that changes more than one conversation table (including
deleting an assistant analysis record, whose cascade changes its invocation)
starts with :func:`lock_conversation` and then locks only downwards:

    1 dataset           FOR KEY SHARE
    2 conversation      FOR NO KEY UPDATE
    3 turn
    4 analysis records  (by id)
    5 plan
    6 tool invocations  (by step_no)

Deleting a dataset locks level 1 exclusively, so its cascade never meets a
conversation transaction half way.  Single-row writes (turn progress, the LLM
audit) and manual analyses need no helper.  Never use plain ``FOR UPDATE`` on
a conversation: it conflicts with foreign-key checks.

Sessions are short: no transaction may stay open during an LLM call or a
DuckDB run.  Services therefore return plain views, because reading an ORM row
after the commit would silently open a new transaction.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.conversation import Conversation, ConversationTurn, TurnStatus
from app.models.dataset import Dataset
from app.services.conversation.errors import (
    ConversationNotFoundError,
    TurnNotActiveError,
    TurnNotFoundError,
)
from app.services.ownership import OwnerContext, can_access_dataset, owned_by


@dataclass(frozen=True)
class TurnRef:
    """Identifies a turn for its runner.  Ownership was checked on acceptance."""

    conversation_id: uuid.UUID
    turn_id: uuid.UUID


@contextmanager
def transaction(db: Session) -> Iterator[None]:
    """One short transaction: ends any earlier one, then commits or rolls back.

    Ending the earlier one also expires loaded rows, so decisions are never
    based on values read before the locks were taken.
    """
    if db.new or db.dirty or db.deleted:
        raise RuntimeError("The session has unsaved changes.")
    db.rollback()
    try:
        yield
        db.commit()
    except BaseException:
        db.rollback()
        raise


def db_now(db: Session) -> datetime:
    """The database's current time.

    Not ``now()``: that is when the transaction started, which can be long ago
    after waiting for a lock.
    """
    if db.get_bind().dialect.name == "postgresql":
        return db.scalar(select(func.clock_timestamp()))
    return datetime.now(UTC)


def require_conversation(
    db: Session, owner: OwnerContext, conversation_id: uuid.UUID
) -> Conversation:
    """Read a conversation, checking conversation and dataset access separately."""
    conversation = db.scalar(
        select(Conversation).where(Conversation.id == conversation_id, owned_by(owner))
    )
    if conversation is None or not can_access_dataset(owner, conversation.dataset_id):
        raise ConversationNotFoundError(conversation_id)
    return conversation


def lock_dataset(db: Session, dataset_id: uuid.UUID) -> Dataset | None:
    """Level 1.  Blocks deletion of the dataset, not updates or other readers."""
    return db.scalar(
        select(Dataset)
        .where(Dataset.id == dataset_id)
        .with_for_update(read=True, key_share=True)
        .execution_options(populate_existing=True)
    )


def lock_conversation(
    db: Session, conversation_id: uuid.UUID, owner: OwnerContext | None = None
) -> Conversation:
    """Levels 1 and 2.  ``owner`` is checked for requests; runners omit it."""
    # dataset_id never changes, so it can be read before locking.
    query = select(Conversation.dataset_id).where(Conversation.id == conversation_id)
    if owner is not None:
        query = query.where(owned_by(owner))
    dataset_id = db.scalar(query)
    if dataset_id is None or (owner is not None and not can_access_dataset(owner, dataset_id)):
        raise ConversationNotFoundError(conversation_id)
    locked_dataset = db.scalar(
        select(Dataset.id)
        .where(Dataset.id == dataset_id)
        .with_for_update(read=True, key_share=True)
    )
    conversation = locked_dataset and db.scalar(
        select(Conversation)
        .where(Conversation.id == conversation_id)
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    )
    if not conversation:
        raise ConversationNotFoundError(conversation_id)
    return conversation


def lock_turn(db: Session, turn: TurnRef) -> ConversationTurn:
    """Level 3."""
    row = db.scalar(
        select(ConversationTurn)
        .where(
            ConversationTurn.id == turn.turn_id,
            ConversationTurn.conversation_id == turn.conversation_id,
        )
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    )
    if row is None:
        raise TurnNotFoundError(turn.turn_id)
    return row


def lock_running_turn(db: Session, turn: TurnRef) -> tuple[Conversation, ConversationTurn]:
    """Levels 1-3 for a runner's write.  The status check is the fence that stops
    a runner whose turn was recovered or cancelled meanwhile."""
    conversation = lock_conversation(db, turn.conversation_id)
    row = lock_turn(db, turn)
    if row.status != TurnStatus.RUNNING:
        raise TurnNotActiveError(turn.turn_id)
    return conversation, row
