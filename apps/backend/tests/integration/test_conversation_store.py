"""Conversations and messages through the services (SQLite)."""

import uuid

import pytest
from sqlalchemy import func, select

from app.models import AnalysisRecord, Conversation, ConversationMessage, Dataset, LlmUsageDaily
from app.services.analysis.exceptions import DatasetNotReadyError
from app.services.analysis.records import DatasetNotFoundError
from app.services.conversation import messages, store, turns
from app.services.conversation.content import MessageDraft
from app.services.conversation.errors import (
    ConversationNotFoundError,
    InvalidContentError,
    TurnInProgressError,
)
from app.services.conversation.locking import transaction
from app.services.ownership import LOCAL_GUEST_ID
from tests import conversation_factories as make
from tests.conversation_helpers import (
    OWNER,
    SETTINGS,
    STRANGER,
    accept,
    answer,
    cancel,
    conversation_row,
    expire_lease,
    finalise,
    new_conversation,
    recover,
    start,
    upload,
    user_input,
)


@pytest.fixture
def db(db_session):
    return db_session


@pytest.fixture
def dataset_id(client) -> uuid.UUID:
    return upload(client)


def test_create_needs_no_provider_and_belongs_to_the_owner(db, dataset_id) -> None:
    view = store.create_conversation(db, OWNER, dataset_id)
    assert (view.status, view.state, view.title, view.model) == ("idle", {}, None, None)
    assert not db.in_transaction()
    row = conversation_row(db, view.id)
    assert (row.owner_guest_id, row.owner_user_id) == (LOCAL_GUEST_ID, None)


def test_create_needs_a_profiled_dataset(db, dataset_id) -> None:
    with pytest.raises(DatasetNotFoundError):
        store.create_conversation(db, OWNER, uuid.uuid4())
    db.get(Dataset, dataset_id).status = "UPLOADED"
    db.commit()
    with pytest.raises(DatasetNotReadyError):
        store.create_conversation(db, OWNER, dataset_id)
    assert db.scalar(select(func.count()).select_from(Conversation)) == 0


def test_another_owner_never_sees_the_conversation(db, dataset_id) -> None:
    c = new_conversation(db, dataset_id)
    turn = start(db, c)
    attempts = [
        lambda: store.get_conversation(db, STRANGER, c, settings=SETTINGS),
        lambda: store.delete_conversation(db, STRANGER, c),
        lambda: messages.list_messages(db, STRANGER, c),
        lambda: turns.get_turn(db, STRANGER, c, turn.turn_id, settings=SETTINGS),
        lambda: turns.find_replay(db, STRANGER, c, user_input(), settings=SETTINGS),
        lambda: turns.accept_turn(
            db, STRANGER, c, user_input(), provider="p", model="m", settings=SETTINGS
        ),
        lambda: cancel(db, turn, STRANGER),
    ]
    for attempt in attempts:
        with pytest.raises(ConversationNotFoundError):
            attempt()
    assert store.list_conversations(db, STRANGER, dataset_id, limit=10, offset=0) == ([], 0)
    assert store.get_conversation(db, OWNER, c, settings=SETTINGS).active_turn.id == turn.turn_id


@pytest.mark.parametrize("allowed", [True, False])
def test_dataset_access_is_checked_separately(db, dataset_id, monkeypatch, allowed) -> None:
    """Owning the conversation is not enough once datasets have owners."""
    c = new_conversation(db, dataset_id)
    for module in ("locking", "store", "plans"):
        monkeypatch.setattr(
            f"app.services.conversation.{module}.can_access_dataset", lambda *_: allowed
        )
    calls = [
        lambda: store.get_conversation(db, OWNER, c, settings=SETTINGS),
        lambda: messages.list_messages(db, OWNER, c),
        lambda: store.delete_conversation(db, OWNER, c),
    ]
    for call in calls:
        if allowed:
            call()
        else:
            with pytest.raises(ConversationNotFoundError):
                call()
    if not allowed:
        with pytest.raises(DatasetNotFoundError):
            store.create_conversation(db, OWNER, dataset_id)
        with pytest.raises(DatasetNotFoundError):
            store.list_conversations(db, OWNER, dataset_id, limit=1, offset=0)


def test_list_is_newest_first_and_paged(db, dataset_id) -> None:
    ids = []
    for day in range(1, 4):
        ids.append(new_conversation(db, dataset_id))
        conversation_row(db, ids[-1]).created_at = make.NOW.replace(day=day)
        db.commit()
    page, total = store.list_conversations(db, OWNER, dataset_id, limit=2, offset=0)
    assert ([c.id for c in page], total) == (ids[:0:-1], 3)
    page, _ = store.list_conversations(db, OWNER, dataset_id, limit=2, offset=2)
    assert [c.id for c in page] == ids[:1]
    with pytest.raises(DatasetNotFoundError):
        store.list_conversations(db, OWNER, uuid.uuid4(), limit=1, offset=0)


def test_list_shows_an_interrupted_turn_without_writing(db, dataset_id) -> None:
    c = new_conversation(db, dataset_id)
    turn = start(db, c)
    status = lambda: store.list_conversations(db, OWNER, dataset_id, limit=1, offset=0)[0][0].status  # noqa: E731
    assert status() == "processing"
    expire_lease(db, turn)
    assert status() == "idle"
    assert conversation_row(db, c).status == "processing"  # unchanged in the table
    view = store.get_conversation(db, OWNER, c, settings=SETTINGS)  # this recovers
    assert (view.status, view.active_turn) == ("idle", None)


def test_messages_are_ordered_paged_and_counted(db, dataset_id) -> None:
    c = new_conversation(db, dataset_id)
    for n in range(3):
        finalise(db, accept(db, c, user_input(f"q{n}")).turn.ref, answer(f"a{n}"))
    page = messages.list_messages(db, OWNER, c, limit=4)
    assert [(m.seq, m.content) for m in page.messages] == [
        (1, "q0"),
        (2, "a0"),
        (3, "q1"),
        (4, "a1"),
    ]
    assert page.has_more
    rest = messages.list_messages(db, OWNER, c, after_seq=4, limit=4)
    assert ([m.seq for m in rest.messages], rest.has_more) == ([5, 6], False)
    view = store.get_conversation(db, OWNER, c, settings=SETTINGS)
    assert (view.last_seq, view.last_turn_no, view.title) == (6, 3, "q0")
    assert view.last_message_at >= view.created_at


def test_clarification_payload_round_trips(db, dataset_id) -> None:
    c = new_conversation(db, dataset_id)
    payload = {"clarification": {"id": "q", "options": ["café", "日本", "🙂"]}}
    ask = MessageDraft(
        role="assistant", kind="clarification_request", content="Which?", payload=payload
    )
    state = {"pending_clarification": payload["clarification"]}
    finalise(db, start(db, c), answer(outcome="clarification", messages=[ask], state=state))
    assert messages.list_messages(db, OWNER, c).messages[-1].payload == payload
    view = store.get_conversation(db, OWNER, c, settings=SETTINGS)
    assert (view.status, view.state) == ("awaiting_clarification", state)


def test_a_message_cannot_join_another_conversations_turn(db, dataset_id) -> None:
    a, b = new_conversation(db, dataset_id), new_conversation(db, dataset_id)
    turn = turns.active_turn(db, start(db, a).conversation_id)
    draft = MessageDraft(role="assistant", kind="text", content="x")
    with pytest.raises(ValueError, match="another conversation"):
        messages.add_messages(
            db, conversation_row(db, b), turn, [draft], now=make.NOW, settings=SETTINGS
        )


def test_a_failed_write_leaves_nothing_behind(db, dataset_id, monkeypatch) -> None:
    c = new_conversation(db, dataset_id)
    with pytest.raises(InvalidContentError):
        accept(db, c, user_input("x" * 4_001))

    def broken(*_args, **_kw):
        raise RuntimeError("boom")

    monkeypatch.setattr(turns, "_claim", broken)
    with pytest.raises(RuntimeError, match="boom"):
        accept(db, c)
    row = conversation_row(db, c)
    assert (row.status, row.last_seq, row.last_turn_no, row.title) == ("idle", 0, 0, None)
    assert db.scalar(select(func.count()).select_from(ConversationMessage)) == 0


def test_transaction_refuses_to_discard_unsaved_changes(db, dataset_id) -> None:
    db.get(Dataset, dataset_id).original_filename = "changed.csv"
    with pytest.raises(RuntimeError, match="unsaved"), transaction(db):
        pass


def test_delete_is_refused_while_a_turn_runs(db, dataset_id) -> None:
    c = new_conversation(db, dataset_id)
    turn = start(db, c)
    with pytest.raises(TurnInProgressError) as busy:
        store.delete_conversation(db, OWNER, c)
    assert busy.value.turn_id == turn.turn_id
    expire_lease(db, turn)  # an interrupted turn is no obstacle
    store.delete_conversation(db, OWNER, c)
    with pytest.raises(ConversationNotFoundError):
        store.get_conversation(db, OWNER, c, settings=SETTINGS)
    with pytest.raises(ConversationNotFoundError):
        recover(db, c)


def test_delete_keeps_manual_analyses_and_recorded_usage(client, db, dataset_id) -> None:
    body = {"operation": "describe"}
    manual = client.post(f"/api/v1/datasets/{dataset_id}/analyses", json=body).json()["record_id"]
    db.add(make.usage(input_tokens=5))
    db.commit()
    c = new_conversation(db, dataset_id)
    finalise(db, start(db, c))
    store.delete_conversation(db, OWNER, c)
    assert [str(i) for i in db.scalars(select(AnalysisRecord.id))] == [manual]
    assert db.scalars(select(LlmUsageDaily)).one().input_tokens == 5
    assert db.scalar(select(func.count()).select_from(ConversationMessage)) == 0
