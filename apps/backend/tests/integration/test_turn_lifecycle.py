"""Accept, replay, cancel, finalise and recover (SQLite; races are tested on
PostgreSQL)."""

import uuid
from datetime import timedelta

import pytest

from app.models import ConversationTurn, ToolInvocation
from app.services.conversation import messages, store, turns
from app.services.conversation.content import MessageDraft
from app.services.conversation.errors import (
    IdempotencyConflictError,
    TurnInProgressError,
    TurnNotActiveError,
    TurnNotFoundError,
)
from app.services.conversation.locking import TurnRef
from tests import conversation_factories as make
from tests.conversation_helpers import (
    OWNER,
    SETTINGS,
    accept,
    answer,
    cancel,
    conversation_row,
    expire_lease,
    finalise,
    new_conversation,
    open_work,
    recover,
    rows,
    save_plan,
    start,
    upload,
    user_input,
)


@pytest.fixture
def db(db_session):
    return db_session


@pytest.fixture
def conversation(client, db) -> uuid.UUID:
    return new_conversation(db, upload(client))


def contents(db, conversation_id) -> list[tuple[str, str]]:
    page = messages.list_messages(db, OWNER, conversation_id, limit=200)
    return [(m.kind, m.content) for m in page.messages]


def test_accept_starts_a_claimed_turn(db, conversation) -> None:
    submitted = accept(db, conversation, user_input("  Why?\n Now  "))
    turn = submitted.turn
    assert (turn.status, turn.turn_no, submitted.replayed) == ("running", 1, False)
    assert turn.lease_expires_at - turn.started_at == timedelta(seconds=150)
    assert [m.content for m in submitted.messages] == ["  Why?\n Now  "]  # stored as sent
    row = conversation_row(db, conversation)
    assert (row.status, row.title) == ("processing", "Why? Now")
    assert (row.provider, row.model) == ("fake", "m")


def test_finished_request_is_replayed(db, conversation) -> None:
    sent = user_input("q")
    first = accept(db, conversation, sent)
    finalise(db, first.turn.ref)
    for again in (
        accept(db, conversation, sent),
        turns.find_replay(db, OWNER, conversation, sent, settings=SETTINGS),
    ):
        assert again.replayed and again.turn.id == first.turn.id
        assert [m.content for m in again.messages] == ["q", "Done."]
    assert len(rows(db, ConversationTurn, conversation)) == 1


def test_reused_id_and_busy_conversation(db, conversation) -> None:
    sent = user_input("q", "id-1")
    running = accept(db, conversation, sent).turn
    for attempt in (sent, user_input("other")):
        with pytest.raises(TurnInProgressError) as busy:
            accept(db, conversation, attempt)
        assert busy.value.turn_id == running.id
    changed = user_input("different", "id-1")
    with pytest.raises(IdempotencyConflictError):
        accept(db, conversation, changed)
    with pytest.raises(IdempotencyConflictError):
        turns.find_replay(db, OWNER, conversation, changed, settings=SETTINGS)
    assert turns.find_replay(db, OWNER, conversation, user_input(), settings=SETTINGS) is None
    assert len(contents(db, conversation)) == 1


@pytest.mark.parametrize("via", ["accept", "find_replay"])
def test_repeating_an_interrupted_request_returns_its_failure(db, conversation, via) -> None:
    """Recovery runs before the id lookup; otherwise this would be a 409."""
    sent = user_input()
    expire_lease(db, accept(db, conversation, sent).turn.ref)
    again = (
        accept(db, conversation, sent)
        if via == "accept"
        else turns.find_replay(db, OWNER, conversation, sent, settings=SETTINGS)
    )
    assert again.replayed
    assert (again.turn.status, again.turn.error_code) == ("failed", "interrupted")


def test_new_message_recovers_an_interrupted_turn(db, conversation) -> None:
    old = start(db, conversation)
    save_plan(db, old)
    expire_lease(db, old)
    new = accept(db, conversation, user_input("next")).turn
    assert (new.status, new.turn_no) == ("running", 2)
    assert {s.status for s in rows(db, ToolInvocation, conversation)} == {"failed"}
    with pytest.raises(TurnNotActiveError):
        finalise(db, old)  # the late runner is stopped
    assert [k for k, _ in contents(db, conversation)] == ["text", "notice", "text"]


def test_finalise_stores_everything_once(db, conversation) -> None:
    turn = start(db, conversation)
    state = {"objective": "o", "state_version": 1}
    view = finalise(db, turn, answer("A", state=state))
    assert (view.status, view.outcome, view.error_code) == ("completed", "answer", None)
    row = conversation_row(db, conversation)
    assert (row.status, row.state) == ("idle", state)
    with pytest.raises(TurnNotActiveError):
        finalise(db, turn, answer("B"))
    finalise(db, start(db, conversation), answer("C"))
    assert conversation_row(db, conversation).state == state  # None leaves it unchanged
    assert ("text", "B") not in contents(db, conversation)


def test_failed_turn(db, conversation) -> None:
    view = finalise(
        db, start(db, conversation), answer("Sorry", outcome="failure", error_code="llm_timeout")
    )
    assert (view.status, view.outcome, view.error_code) == ("failed", "failure", "llm_timeout")


@pytest.mark.parametrize(
    ("bad", "code"),
    [
        ({"text": "x" * 12_001}, "output_too_large"),
        ({"state": {"a": "x" * 140_000}}, "output_too_large"),
        ({"text": "a\x00"}, "output_invalid"),
    ],
)
def test_unstorable_result_still_ends_the_turn(db, conversation, bad, code) -> None:
    view = finalise(db, start(db, conversation), answer(**bad))
    assert (view.status, view.error_code) == ("failed", code)
    assert contents(db, conversation)[-1][0] == "error"
    assert conversation_row(db, conversation).state == {}


def test_accepted_cancel_wins_over_a_late_answer(db, conversation) -> None:
    turn = start(db, conversation)
    assert not turns.is_cancel_requested(db, turn)
    view = cancel(db, turn)
    assert (view.status, view.cancel_requested) == ("running", True)
    first = rows(db, ConversationTurn, conversation)[0].cancel_requested_at
    cancel(db, turn)
    assert rows(db, ConversationTurn, conversation)[0].cancel_requested_at == first
    assert turns.is_cancel_requested(db, turn)

    ended = finalise(db, turn, answer("LATE", state={"x": 1}))
    assert (ended.status, ended.outcome) == ("cancelled", "cancelled")
    assert contents(db, conversation)[-1] == ("notice", "Cancelled.")
    assert "LATE" not in str(contents(db, conversation))
    assert conversation_row(db, conversation).state == {}


def test_cancelling_a_finished_turn_changes_nothing(db, conversation) -> None:
    turn = start(db, conversation)
    before = finalise(db, turn)
    assert cancel(db, turn) == before
    with pytest.raises(TurnNotFoundError):
        cancel(db, TurnRef(conversation, uuid.uuid4()))


def test_cancelling_a_pending_or_interrupted_turn_ends_it(db, conversation) -> None:
    db.add(make.turn(conversation, lease_expires_at=make.NOW + timedelta(days=9999)))
    db.commit()
    pending = turns.active_turn(db, conversation)
    assert cancel(db, TurnRef(conversation, pending.id)).status == "cancelled"
    row = conversation_row(db, conversation)
    row.last_turn_no = 1
    db.commit()
    turn = start(db, conversation)
    expire_lease(db, turn)
    assert cancel(db, turn).status == "cancelled"


def test_recovery(db, conversation) -> None:
    assert not recover(db, conversation)  # no turn
    turn = start(db, conversation)
    save_plan(db, turn)
    assert not recover(db, conversation)  # lease still valid
    expire_lease(db, turn)
    assert recover(db, conversation)
    assert not recover(db, conversation)  # safe to repeat
    view = turns.get_turn(db, OWNER, conversation, turn.turn_id, settings=SETTINGS)
    assert (view.status, view.outcome, view.error_code) == ("failed", "failure", "interrupted")
    assert open_work(db, conversation) == 0
    assert contents(db, conversation)[-1] == ("notice", turns.INTERRUPTED_MESSAGE)


def test_recovery_honours_an_accepted_cancel(db, conversation) -> None:
    turn = start(db, conversation)
    save_plan(db, turn)
    cancel(db, turn)
    expire_lease(db, turn)
    view = turns.get_turn(db, OWNER, conversation, turn.turn_id, settings=SETTINGS)  # recovers
    assert (view.status, view.error_code) == ("cancelled", None)
    assert {s.status for s in rows(db, ToolInvocation, conversation)} == {"cancelled"}


def test_pending_clarification_survives_an_interrupted_turn(db, conversation) -> None:
    state = {"pending_clarification": {"id": "c1"}}
    ask = MessageDraft(role="assistant", kind="clarification_request", content="?")
    finalise(
        db, start(db, conversation), answer(outcome="clarification", messages=[ask], state=state)
    )
    expire_lease(db, start(db, conversation))
    view = store.get_conversation(db, OWNER, conversation, settings=SETTINGS)
    assert (view.status, view.state) == ("awaiting_clarification", state)


def test_progress_is_for_running_turns_only(db, conversation) -> None:
    turn = start(db, conversation)
    turns.update_progress(db, turn, node="plan_analysis")
    view = turns.get_turn(db, OWNER, conversation, turn.turn_id, settings=SETTINGS)
    assert view.current_node == "plan_analysis"
    finalise(db, turn)
    with pytest.raises(TurnNotActiveError):
        turns.update_progress(db, turn, node="x")
    with pytest.raises(TurnNotActiveError):
        turns.is_cancel_requested(db, turn)


def test_no_service_leaves_a_transaction_open(db, conversation) -> None:
    turn = start(db, conversation)
    for call in (
        lambda: turns.update_progress(db, turn, node="n"),
        lambda: turns.is_cancel_requested(db, turn),
        lambda: save_plan(db, turn),
        lambda: cancel(db, turn),
        lambda: turns.get_turn(db, OWNER, conversation, turn.turn_id, settings=SETTINGS),
        lambda: store.get_conversation(db, OWNER, conversation, settings=SETTINGS),
        lambda: messages.list_messages(db, OWNER, conversation),
        lambda: finalise(db, turn),
    ):
        call()
        assert not db.in_transaction()
