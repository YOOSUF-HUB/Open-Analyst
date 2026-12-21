"""Conversation API response schemas (M3.4): conversion from service views."""

import json
import uuid
from datetime import UTC, datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from app.schemas.conversation import (
    ActiveTurnResponse,
    ConversationResponse,
    ConversationSummaryResponse,
    MessageListResponse,
    MessageResponse,
    TurnConflictResponse,
)
from app.services.conversation.views import (
    ConversationSummary,
    ConversationView,
    MessagePage,
    MessageView,
    TurnView,
)

COLOMBO = timezone(timedelta(hours=5, minutes=30))
INSTANT = datetime(2026, 12, 21, 4, 30, tzinfo=UTC)

# Never part of an API response (M3.4 decision 4).
INTERNAL_FIELDS = {
    "state",
    "provider",
    "model",
    "last_seq",
    "last_turn_no",
    "lease_expires_at",
    "owner_guest_id",
    "owner_user_id",
    "request_fingerprint",
    "client_message_id",
    "pending_clarification",
    "last_plan",
    "error_code",
    "current_node",
}


def turn_view(**kw) -> TurnView:
    values = {
        "id": uuid.uuid4(),
        "conversation_id": uuid.uuid4(),
        "turn_no": 1,
        "input_kind": "message",
        "status": "running",
        "outcome": None,
        "current_node": "plan",
        "steps_total": 2,
        "steps_completed": 1,
        "cancel_requested": False,
        "error_code": None,
        "lease_expires_at": INSTANT,
        "created_at": INSTANT.astimezone(COLOMBO),
        "started_at": INSTANT,
        "finished_at": None,
    }
    return TurnView(**values | kw)


def conversation_view(active_turn: TurnView | None = None) -> ConversationView:
    return ConversationView(
        id=uuid.uuid4(),
        dataset_id=uuid.uuid4(),
        title="What drives revenue?",
        status="processing" if active_turn else "idle",
        created_at=INSTANT.astimezone(COLOMBO),
        updated_at=INSTANT,
        last_message_at=None,
        state={"pending_clarification": {"secret": "internal"}},
        provider="groq",
        model="org/model",
        last_seq=7,
        last_turn_no=3,
        active_turn=active_turn,
    )


def message_view(seq: int, **kw) -> MessageView:
    values = {
        "id": uuid.uuid4(),
        "turn_id": uuid.uuid4(),
        "seq": seq,
        "role": "user",
        "kind": "text",
        "content": f"message {seq}",
        "payload": None,
        "created_at": INSTANT,
    }
    return MessageView(**values | kw)


def all_keys(value: object) -> set[str]:
    if isinstance(value, dict):
        return set(value) | {k for v in value.values() for k in all_keys(v)}
    if isinstance(value, list):
        return {k for v in value for k in all_keys(v)}
    return set()


def test_conversation_response_hides_internal_fields() -> None:
    view = conversation_view(turn_view())
    body = json.loads(ConversationResponse.from_view(view).model_dump_json())
    assert set(body) == {
        "conversation_id",
        "dataset_id",
        "title",
        "status",
        "created_at",
        "updated_at",
        "last_message_at",
        "message_count",
        "active_turn",
    }
    assert set(body["active_turn"]) == {
        "turn_id",
        "turn_no",
        "status",
        "cancel_requested",
        "steps_total",
        "steps_completed",
        "created_at",
        "started_at",
    }
    assert not all_keys(body) & INTERNAL_FIELDS
    for hidden in ("internal", "groq", "org/model"):
        assert hidden not in json.dumps(body)
    assert body["conversation_id"] == str(view.id)
    assert body["message_count"] == 7
    assert body["active_turn"]["turn_id"] == str(view.active_turn.id)


def test_timestamps_are_utc_with_z() -> None:
    body = json.loads(
        ConversationResponse.from_view(conversation_view(turn_view())).model_dump_json()
    )
    assert body["created_at"] == "2026-12-21T04:30:00Z"  # converted from +05:30
    assert body["updated_at"] == "2026-12-21T04:30:00Z"
    assert body["last_message_at"] is None
    assert body["active_turn"]["created_at"] == "2026-12-21T04:30:00Z"
    message = json.loads(MessageResponse.from_view(message_view(1)).model_dump_json())
    assert message["created_at"] == "2026-12-21T04:30:00Z"


def test_idle_conversation_has_no_active_turn() -> None:
    response = ConversationResponse.from_view(conversation_view())
    assert response.active_turn is None and response.status == "idle"


def test_summary_from_summary_view() -> None:
    summary = ConversationSummary(
        id=uuid.uuid4(),
        dataset_id=uuid.uuid4(),
        title=None,
        status="awaiting_clarification",
        created_at=INSTANT,
        updated_at=INSTANT,
        last_message_at=INSTANT,
    )
    body = json.loads(ConversationSummaryResponse.from_summary(summary).model_dump_json())
    assert body["conversation_id"] == str(summary.id)
    assert body["status"] == "awaiting_clarification"
    assert body["last_message_at"] == "2026-12-21T04:30:00Z"


def test_only_active_turn_statuses_are_accepted() -> None:
    with pytest.raises(ValidationError):
        ActiveTurnResponse.from_view(turn_view(status="completed"))


def test_message_page_cursor() -> None:
    conversation_id = uuid.uuid4()
    payload = {"code": "interrupted"}
    page = MessagePage(
        [message_view(4), message_view(5, role="assistant", kind="notice", payload=payload)],
        has_more=True,
    )
    response = MessageListResponse.from_page(conversation_id, page)
    assert [m.seq for m in response.messages] == [4, 5]
    assert response.next_after_seq == 5 and response.has_more is True
    assert response.messages[1].payload == payload
    assert response.messages[0].message_id == page.messages[0].id

    empty = MessageListResponse.from_page(conversation_id, MessagePage([], has_more=False))
    assert empty.messages == [] and empty.next_after_seq is None and empty.has_more is False


def test_turn_conflict_body() -> None:
    turn_id = uuid.uuid4()
    body = TurnConflictResponse(detail="busy", turn_id=turn_id).model_dump(mode="json")
    assert body == {"detail": "busy", "turn_id": str(turn_id)}
