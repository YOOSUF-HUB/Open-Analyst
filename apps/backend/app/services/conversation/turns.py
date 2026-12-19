"""
The turn lifecycle: accept, progress, cancel, finalise, recover.

    pending -> running -> completed | failed | cancelled
    pending -> failed | cancelled

Terminal statuses never change and a turn never runs twice.  This module holds
the state changes only; the runner that calls the LLM and the tools is M5.
See docs/PHASE_03_M3_1_DESIGN.md §5 and §6.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.config import Settings
from app.models.conversation import (
    Conversation,
    ConversationStatus,
    ConversationTurn,
    MessageKind,
    MessageRole,
    TurnOutcome,
    TurnStatus,
)
from app.services.conversation.content import (
    MessageDraft,
    TurnInput,
    check_message,
    check_state,
)
from app.services.conversation.errors import (
    ContentTooLargeError,
    IdempotencyConflictError,
    InvalidContentError,
    InvalidTransitionError,
    TurnInProgressError,
    TurnNotActiveError,
    TurnNotFoundError,
)
from app.services.conversation.locking import (
    TurnRef,
    db_now,
    lock_conversation,
    lock_running_turn,
    lock_turn,
    require_conversation,
    transaction,
)
from app.services.conversation.messages import add_messages, turn_messages
from app.services.conversation.plans import close_open_work, completed_record_ids
from app.services.conversation.views import ACTIVE_TURN_STATUSES, MessageView, TurnView
from app.services.ownership import OwnerContext

logger = logging.getLogger(__name__)

TITLE_CHARS = 200
INTERRUPTED = "interrupted"
INTERRUPTED_MESSAGE = "This request was interrupted before it finished. Please send it again."
UNSTORABLE_MESSAGE = "The answer could not be saved. Please try a more specific question."

_ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    TurnStatus.PENDING: frozenset({TurnStatus.RUNNING, TurnStatus.FAILED, TurnStatus.CANCELLED}),
    TurnStatus.RUNNING: frozenset({TurnStatus.COMPLETED, TurnStatus.FAILED, TurnStatus.CANCELLED}),
    TurnStatus.COMPLETED: frozenset(),
    TurnStatus.FAILED: frozenset(),
    TurnStatus.CANCELLED: frozenset(),
}


def check_transition(current: str, new: str) -> None:
    if new not in _ALLOWED_TRANSITIONS.get(current, frozenset()):
        raise InvalidTransitionError(f"A {current} turn cannot become {new}.")


class TurnResult(BaseModel):
    """How a runner ends its turn.

    There is no "cancelled" result: an accepted cancel request decides that,
    whatever the runner reports.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    outcome: Literal["answer", "clarification", "direct_reply", "failure"]
    messages: list[MessageDraft] = Field(min_length=1)
    # Replaces the conversation's state; ``None`` leaves it unchanged.
    state: dict[str, JsonValue] | None = None
    error_code: str | None = Field(default=None, min_length=1, max_length=40)

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if (self.outcome == TurnOutcome.FAILURE) != (self.error_code is not None):
            raise ValueError("Exactly the failure outcome has an error code.")
        if any(m.role != MessageRole.ASSISTANT for m in self.messages):
            raise ValueError("A turn result contains assistant messages only.")
        return self


@dataclass(frozen=True)
class TurnSubmission:
    """An accepted turn, or the stored result of an earlier identical request."""

    turn: TurnView
    messages: list[MessageView]
    replayed: bool


# ---------------------------------------------------------------------------
# Accept
# ---------------------------------------------------------------------------


def find_replay(
    db: Session,
    owner: OwnerContext,
    conversation_id: uuid.UUID,
    turn_input: TurnInput,
    *,
    settings: Settings,
) -> TurnSubmission | None:
    """The stored result of an identical earlier request, if there is one.

    Call it before checking the provider: replays work without one.
    """
    with transaction(db):
        require_conversation(db, owner, conversation_id)
        earlier = _find_by_message_id(db, conversation_id, turn_input)
        if earlier is None:
            return None
        if not _is_stale(earlier, db_now(db)):
            return _replay(db, earlier, turn_input)
    recover_if_stale(db, conversation_id, settings=settings)
    with transaction(db):
        require_conversation(db, owner, conversation_id)
        earlier = _find_by_message_id(db, conversation_id, turn_input)
        return None if earlier is None else _replay(db, earlier, turn_input)


def accept_turn(
    db: Session,
    owner: OwnerContext,
    conversation_id: uuid.UUID,
    turn_input: TurnInput,
    *,
    provider: str,
    model: str,
    settings: Settings,
) -> TurnSubmission:
    """Store the user's message as a new running turn, or return its replay.

    Raises ``TurnInProgressError`` or ``IdempotencyConflictError``.
    """
    message = turn_input.to_message()
    check_message(message, settings)
    with transaction(db):
        conversation = lock_conversation(db, conversation_id, owner)
        now = db_now(db)
        # Recovery first: the request may repeat the interrupted turn itself.
        active = _recover_active(db, conversation, now, settings)
        earlier = _find_by_message_id(db, conversation_id, turn_input)
        if earlier is not None:
            return _replay(db, earlier, turn_input)
        if active is not None:
            raise TurnInProgressError(active.id)

        lease = now + timedelta(
            seconds=settings.conversation_turn_timeout_seconds
            + settings.conversation_turn_lease_grace_seconds
        )
        conversation.last_turn_no += 1
        turn = ConversationTurn(
            id=uuid.uuid4(),
            conversation_id=conversation_id,
            turn_no=conversation.last_turn_no,
            input_kind=turn_input.input_kind,
            client_message_id=turn_input.client_message_id,
            request_fingerprint=turn_input.fingerprint(),
            status=TurnStatus.PENDING,
            lease_expires_at=lease,
        )
        db.add(turn)
        db.flush()
        add_messages(db, conversation, turn, [message], now=now, settings=settings)
        conversation.status = ConversationStatus.PROCESSING
        conversation.provider, conversation.model = provider, model
        if conversation.title is None:
            conversation.title = " ".join(message.content.split())[:TITLE_CHARS]
        # Synchronous turns (Q3) are claimed at once; a queue would claim later.
        if not _claim(db, turn, now, lease):
            raise InvalidTransitionError("A new turn could not be claimed.")
        db.flush()
        return TurnSubmission(TurnView.of(turn), turn_messages(db, turn.id), replayed=False)


def _claim(db: Session, turn: ConversationTurn, now: datetime, lease: datetime) -> bool:
    """pending -> running, for exactly one caller."""
    claimed = db.execute(
        update(ConversationTurn)
        .where(
            ConversationTurn.id == turn.id,
            ConversationTurn.status == TurnStatus.PENDING,
            ConversationTurn.lease_expires_at > now,
        )
        .values(status=TurnStatus.RUNNING, started_at=now, lease_expires_at=lease)
        .execution_options(synchronize_session=False)
    )
    db.refresh(turn)
    return claimed.rowcount == 1


def _find_by_message_id(
    db: Session, conversation_id: uuid.UUID, turn_input: TurnInput
) -> ConversationTurn | None:
    return db.scalar(
        select(ConversationTurn).where(
            ConversationTurn.conversation_id == conversation_id,
            ConversationTurn.client_message_id == turn_input.client_message_id,
        )
    )


def _replay(db: Session, earlier: ConversationTurn, turn_input: TurnInput) -> TurnSubmission:
    if earlier.request_fingerprint != turn_input.fingerprint():
        raise IdempotencyConflictError()
    if earlier.status in ACTIVE_TURN_STATUSES:
        raise TurnInProgressError(earlier.id)
    return TurnSubmission(TurnView.of(earlier), turn_messages(db, earlier.id), replayed=True)


# ---------------------------------------------------------------------------
# Progress and cancellation
# ---------------------------------------------------------------------------


def update_progress(db: Session, turn: TurnRef, *, node: str) -> None:
    """Show the current node to a polling client.  A single-row update."""
    with transaction(db):
        updated = db.execute(
            update(ConversationTurn)
            .where(
                ConversationTurn.id == turn.turn_id,
                ConversationTurn.conversation_id == turn.conversation_id,
                ConversationTurn.status == TurnStatus.RUNNING,
            )
            .values(current_node=node)
            .execution_options(synchronize_session=False)
        )
        if updated.rowcount == 0:
            raise TurnNotActiveError(turn.turn_id)


def is_cancel_requested(db: Session, turn: TurnRef) -> bool:
    """A runner's checkpoint.  Raises if the turn has already ended."""
    with transaction(db):
        row = db.execute(
            select(ConversationTurn.status, ConversationTurn.cancel_requested_at).where(
                ConversationTurn.id == turn.turn_id,
                ConversationTurn.conversation_id == turn.conversation_id,
            )
        ).first()
        if row is None or row.status != TurnStatus.RUNNING:
            raise TurnNotActiveError(turn.turn_id)
        return row.cancel_requested_at is not None


def request_cancel(
    db: Session,
    owner: OwnerContext,
    conversation_id: uuid.UUID,
    turn_id: uuid.UUID,
    *,
    settings: Settings,
) -> TurnView:
    """Ask a running turn to stop.  Repeating it, or cancelling a finished turn,
    changes nothing.  The runner ends the turn when it next checks."""
    with transaction(db):
        conversation = lock_conversation(db, conversation_id, owner)
        turn = lock_turn(db, TurnRef(conversation_id, turn_id))
        now = db_now(db)
        if turn.status in ACTIVE_TURN_STATUSES:
            turn.cancel_requested_at = turn.cancel_requested_at or now
            if turn.status == TurnStatus.PENDING or _is_stale(turn, now):
                _end_cancelled(db, conversation, turn, now, settings)
            db.flush()
        return TurnView.of(turn)


def get_turn(
    db: Session,
    owner: OwnerContext,
    conversation_id: uuid.UUID,
    turn_id: uuid.UUID,
    *,
    settings: Settings,
) -> TurnView:
    ref = TurnRef(conversation_id, turn_id)
    view, stale = _read_turn(db, owner, ref)
    if stale:
        recover_if_stale(db, conversation_id, settings=settings)
        view, _ = _read_turn(db, owner, ref)
    return view


def _read_turn(db: Session, owner: OwnerContext, ref: TurnRef) -> tuple[TurnView, bool]:
    with transaction(db):
        require_conversation(db, owner, ref.conversation_id)
        # A plain read: polling must not wait for the runner's locks.
        row = db.scalar(
            select(ConversationTurn).where(
                ConversationTurn.id == ref.turn_id,
                ConversationTurn.conversation_id == ref.conversation_id,
            )
        )
        if row is None:
            raise TurnNotFoundError(ref.turn_id)
        return TurnView.of(row), _is_stale(row, db_now(db))


# ---------------------------------------------------------------------------
# Finalise
# ---------------------------------------------------------------------------


def finalise_turn(
    db: Session, turn: TurnRef, result: TurnResult, *, settings: Settings
) -> TurnView:
    """End a running turn with its messages, in one transaction.

    An accepted cancel request wins over the result.  Raises
    ``TurnNotActiveError`` if the turn has already ended.
    """
    result = _storable(turn, result, settings)
    with transaction(db):
        conversation, row = lock_running_turn(db, turn)
        now = db_now(db)
        if row.cancel_requested_at is not None:
            _end_cancelled(db, conversation, row, now, settings)
        else:
            failed = result.outcome == TurnOutcome.FAILURE
            _end_turn(
                db,
                conversation,
                row,
                now=now,
                status=TurnStatus.FAILED if failed else TurnStatus.COMPLETED,
                outcome=result.outcome,
                error_code=result.error_code,
                messages=result.messages,
                state=result.state,
                settings=settings,
            )
        return TurnView.of(row)


def _storable(turn: TurnRef, result: TurnResult, settings: Settings) -> TurnResult:
    """Replace a result that cannot be stored, so the turn still ends."""
    try:
        for message in result.messages:
            check_message(message, settings)
        if result.state is not None:
            check_state(result.state, settings)
        return result
    except InvalidContentError as exc:
        # A bug in the code that built the content.
        logger.error("Turn %s produced content that cannot be stored", turn.turn_id)
        too_large = isinstance(exc, ContentTooLargeError)
        return TurnResult(
            outcome=TurnOutcome.FAILURE,
            error_code="output_too_large" if too_large else "output_invalid",
            messages=[_assistant(MessageKind.ERROR, UNSTORABLE_MESSAGE)],
        )


def _assistant(kind: str, content: str, payload: dict | None = None) -> MessageDraft:
    return MessageDraft(role=MessageRole.ASSISTANT, kind=kind, content=content, payload=payload)


def _end_turn(
    db: Session,
    conversation: Conversation,
    turn: ConversationTurn,
    *,
    now: datetime,
    status: str,
    outcome: str,
    error_code: str | None,
    messages: list[MessageDraft],
    state: dict | None,
    settings: Settings,
) -> None:
    """The only way a turn ends.  The caller holds levels 1-3."""
    check_transition(turn.status, status)
    close_open_work(db, turn, turn_status=status, error_code=error_code or INTERRUPTED, now=now)
    turn.status = status
    turn.outcome = outcome
    turn.error_code = error_code
    turn.finished_at = now
    add_messages(db, conversation, turn, messages, now=now, settings=settings)
    if state is not None:
        conversation.state = state
    conversation.status = resting_status(conversation.state)
    db.flush()


def _end_cancelled(
    db: Session,
    conversation: Conversation,
    turn: ConversationTurn,
    now: datetime,
    settings: Settings,
) -> None:
    done, total = turn.steps_completed, turn.steps_total
    records = completed_record_ids(db, turn.id) if done else []
    text = f"Cancelled — {done} of {total} steps had completed." if total else "Cancelled."
    payload = {
        "code": "cancelled",
        "steps_completed": done,
        "steps_total": total,
        "analysis_record_ids": [str(r) for r in records],
    }
    _end_turn(
        db,
        conversation,
        turn,
        now=now,
        status=TurnStatus.CANCELLED,
        outcome=TurnOutcome.CANCELLED,
        error_code=None,
        messages=[_assistant(MessageKind.NOTICE, text, payload)],
        state=None,
        settings=settings,
    )


def resting_status(state: dict) -> str:
    """A conversation's status while no turn is active."""
    if state.get("pending_clarification"):
        return ConversationStatus.AWAITING_CLARIFICATION
    return ConversationStatus.IDLE


# ---------------------------------------------------------------------------
# Recovery
# ---------------------------------------------------------------------------


def _is_stale(turn: ConversationTurn, now: datetime) -> bool:
    return turn.status in ACTIVE_TURN_STATUSES and turn.lease_expires_at <= now


def active_turn(db: Session, conversation_id: uuid.UUID) -> ConversationTurn | None:
    return db.scalar(
        select(ConversationTurn).where(
            ConversationTurn.conversation_id == conversation_id,
            ConversationTurn.status.in_(ACTIVE_TURN_STATUSES),
        )
    )


def recover_if_stale(db: Session, conversation_id: uuid.UUID, *, settings: Settings) -> bool:
    """End the active turn if its lease has expired (its process died or hung)."""
    with transaction(db):
        conversation = lock_conversation(db, conversation_id)
        before = active_turn(db, conversation_id)
        return (
            before is not None and _recover_active(db, conversation, db_now(db), settings) is None
        )


def _recover_active(
    db: Session, conversation: Conversation, now: datetime, settings: Settings
) -> ConversationTurn | None:
    """Recover a stale active turn; return the active turn that remains, if any."""
    found = active_turn(db, conversation.id)
    if found is None:
        return None
    turn = lock_turn(db, TurnRef(conversation.id, found.id))
    if not _is_stale(turn, now):
        return turn
    logger.warning("Recovering interrupted turn %s", turn.id)
    if turn.cancel_requested_at is not None:
        _end_cancelled(db, conversation, turn, now, settings)
    else:
        _end_turn(
            db,
            conversation,
            turn,
            now=now,
            status=TurnStatus.FAILED,
            outcome=TurnOutcome.FAILURE,
            error_code=INTERRUPTED,
            messages=[_assistant(MessageKind.NOTICE, INTERRUPTED_MESSAGE, {"code": INTERRUPTED})],
            state=None,
            settings=settings,
        )
    return None
