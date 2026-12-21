"""
Conversation API (Phase 3, M3.4) against the in-memory SQLite fixture.

Turns and messages are created through the M3.3 services, because the API to
send messages arrives in M5.  Locking and concurrency are tested on PostgreSQL
(tests/postgres/test_conversations_api_postgres.py).
"""

from __future__ import annotations

import io
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import openai
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.api.v1.dependencies import get_owner
from app.config import Settings, get_settings
from app.main import app
from app.models import (
    AnalysisRecord,
    Conversation,
    ConversationMessage,
    ConversationTurn,
    LlmCall,
    LlmUsageDaily,
)
from app.services.llm.factory import assistant_status
from app.services.llm.fake import FakeProvider
from app.services.llm.ledger import PostgresUsageLedger
from app.services.llm.openai_compatible import OpenAICompatibleProvider
from app.services.llm.usage import InMemoryUsageLedger
from app.services.ownership import LOCAL_GUEST_ID, OwnerContext
from app.services.storage.local import LocalStorage
from tests.conversation_factories import dataset as dataset_row
from tests.conversation_helpers import (
    OWNER,
    STRANGER,
    assistant_record,
    conversation_row,
    expire_lease,
    finalise,
    new_conversation,
    start,
    upload,
)
from tests.integration.conftest import make_xlsx

API = "/api/v1"


@pytest.fixture
def db(db_session: Session) -> Session:
    return db_session


@pytest.fixture
def dataset_id(client: TestClient) -> uuid.UUID:
    return upload(client)


def create(client: TestClient, dataset_id: uuid.UUID):
    return client.post(f"{API}/datasets/{dataset_id}/conversations")


def created_id(client: TestClient, dataset_id: uuid.UUID) -> uuid.UUID:
    response = create(client, dataset_id)
    assert response.status_code == 201, response.text
    return uuid.UUID(response.json()["conversation_id"])


def set_created_at(db: Session, conversation_id: uuid.UUID, when: datetime) -> None:
    """SQLite timestamps have one-second resolution: make the order explicit."""
    db.rollback()
    db.execute(
        update(Conversation).where(Conversation.id == conversation_id).values(created_at=when)
    )
    db.commit()


# ---------------------------------------------------------------------------
# E1  POST /datasets/{dataset_id}/conversations
# ---------------------------------------------------------------------------


def test_create_returns_201_with_location(client: TestClient, dataset_id: uuid.UUID) -> None:
    response = create(client, dataset_id)
    assert response.status_code == 201
    body = response.json()
    conversation_id = body["conversation_id"]
    assert response.headers["location"] == f"/api/v1/conversations/{conversation_id}"
    assert body["dataset_id"] == str(dataset_id)
    assert body["status"] == "idle"
    assert body["title"] is None
    assert body["message_count"] == 0
    assert body["active_turn"] is None
    assert body["last_message_at"] is None
    assert body["created_at"].endswith("Z") and body["updated_at"].endswith("Z")
    # The Location resolves to the same conversation.
    fetched = client.get(response.headers["location"])
    assert fetched.status_code == 200 and fetched.json() == body


def test_create_ignores_a_request_body(client: TestClient, dataset_id: uuid.UUID) -> None:
    # There is nothing to set: the title comes from the first message (M3.3-9).
    response = client.post(
        f"{API}/datasets/{dataset_id}/conversations", json={"title": "mine", "state": {"x": 1}}
    )
    assert response.status_code == 201
    assert response.json()["title"] is None


def test_create_for_unknown_dataset_is_404(client: TestClient) -> None:
    missing = uuid.uuid4()
    response = create(client, missing)
    assert response.status_code == 404
    assert response.json() == {"detail": f"Dataset {missing} not found."}


def test_create_for_unprofiled_dataset_is_400(client: TestClient) -> None:
    response = client.post(
        f"{API}/datasets/upload",
        files={
            "file": ("book.xlsx", io.BytesIO(make_xlsx({"a": [["x"], [1]], "b": [["y"], [2]]})))
        },
    )
    assert response.json()["status"] == "NEEDS_SHEET_SELECTION"
    unprofiled = response.json()["dataset_id"]
    response = create(client, unprofiled)
    assert response.status_code == 400
    assert "must be successfully profiled" in response.json()["detail"]


def test_create_with_invalid_stored_profile_is_422(client: TestClient, db: Session) -> None:
    row = dataset_row(profile_summary={"not": "a profile"})
    db.add(row)
    db.commit()
    response = create(client, row.id)
    assert response.status_code == 422
    assert response.json() == {"detail": "The dataset's stored profile is invalid."}


def test_create_is_not_idempotent(client: TestClient, dataset_id: uuid.UUID) -> None:
    first, second = created_id(client, dataset_id), created_id(client, dataset_id)
    assert first != second


@pytest.mark.parametrize("bad", ["not-a-uuid", "123"])
def test_malformed_dataset_id_is_422(client: TestClient, bad: str) -> None:
    assert client.post(f"{API}/datasets/{bad}/conversations").status_code == 422
    assert client.get(f"{API}/datasets/{bad}/conversations").status_code == 422


# ---------------------------------------------------------------------------
# E2  GET /datasets/{dataset_id}/conversations
# ---------------------------------------------------------------------------


def test_list_newest_first_with_paging(
    client: TestClient, db: Session, dataset_id: uuid.UUID
) -> None:
    ids = [created_id(client, dataset_id) for _ in range(3)]
    base = datetime(2026, 12, 21, 9, 0, tzinfo=UTC)
    for minutes, conversation_id in enumerate(ids):
        set_created_at(db, conversation_id, base + timedelta(minutes=minutes))

    body = client.get(f"{API}/datasets/{dataset_id}/conversations").json()
    assert (body["dataset_id"], body["total"], body["limit"], body["offset"]) == (
        str(dataset_id),
        3,
        50,
        0,
    )
    assert [c["conversation_id"] for c in body["conversations"]] == [str(i) for i in reversed(ids)]
    assert set(body["conversations"][0]) == {
        "conversation_id",
        "dataset_id",
        "title",
        "status",
        "created_at",
        "updated_at",
        "last_message_at",
    }
    assert body["conversations"][0]["created_at"] == "2026-12-21T09:02:00Z"

    page = client.get(f"{API}/datasets/{dataset_id}/conversations?limit=2&offset=1").json()
    assert (page["total"], page["limit"], page["offset"]) == (3, 2, 1)
    assert [c["conversation_id"] for c in page["conversations"]] == [str(ids[1]), str(ids[0])]
    beyond = client.get(f"{API}/datasets/{dataset_id}/conversations?offset=10").json()
    assert beyond["conversations"] == [] and beyond["total"] == 3


def test_list_is_per_dataset(client: TestClient, dataset_id: uuid.UUID) -> None:
    other_dataset = upload(client)
    mine = created_id(client, dataset_id)
    created_id(client, other_dataset)
    body = client.get(f"{API}/datasets/{dataset_id}/conversations").json()
    assert [c["conversation_id"] for c in body["conversations"]] == [str(mine)]
    assert body["total"] == 1


def test_list_for_unknown_dataset_is_404(client: TestClient) -> None:
    missing = uuid.uuid4()
    response = client.get(f"{API}/datasets/{missing}/conversations")
    assert response.status_code == 404
    assert response.json() == {"detail": f"Dataset {missing} not found."}


def test_list_for_dataset_without_conversations(client: TestClient, dataset_id) -> None:
    body = client.get(f"{API}/datasets/{dataset_id}/conversations").json()
    assert body["conversations"] == [] and body["total"] == 0


@pytest.mark.parametrize(
    "query", ["limit=0", "limit=201", "limit=-1", "offset=-1", "limit=abc", "offset=x"]
)
def test_list_rejects_invalid_paging(client: TestClient, dataset_id, query: str) -> None:
    response = client.get(f"{API}/datasets/{dataset_id}/conversations?{query}")
    assert response.status_code == 422


def test_list_accepts_the_maximum_page(client: TestClient, dataset_id) -> None:
    response = client.get(f"{API}/datasets/{dataset_id}/conversations?limit=200")
    assert response.status_code == 200 and response.json()["limit"] == 200


# ---------------------------------------------------------------------------
# E3  GET /conversations/{conversation_id}
# ---------------------------------------------------------------------------


def test_get_shows_title_count_and_active_turn(
    client: TestClient, db: Session, dataset_id: uuid.UUID
) -> None:
    conversation_id = created_id(client, dataset_id)
    turn = start(db, conversation_id)
    body = client.get(f"{API}/conversations/{conversation_id}").json()
    assert body["status"] == "processing"
    assert body["title"] == "What drives revenue?"
    assert body["message_count"] == 1
    assert body["last_message_at"].endswith("Z")
    active = body["active_turn"]
    assert active["turn_id"] == str(turn.turn_id)
    assert (active["turn_no"], active["status"], active["cancel_requested"]) == (
        1,
        "running",
        False,
    )
    assert active["started_at"].endswith("Z")

    finalise(db, turn)
    body = client.get(f"{API}/conversations/{conversation_id}").json()
    assert (body["status"], body["active_turn"], body["message_count"]) == ("idle", None, 2)


def test_get_unknown_conversation_is_404(client: TestClient) -> None:
    missing = uuid.uuid4()
    response = client.get(f"{API}/conversations/{missing}")
    assert response.status_code == 404
    assert response.json() == {"detail": f"Conversation {missing} not found."}


def test_malformed_conversation_id_is_422(client: TestClient) -> None:
    assert client.get(f"{API}/conversations/nope").status_code == 422
    assert client.delete(f"{API}/conversations/nope").status_code == 422
    assert client.get(f"{API}/conversations/nope/messages").status_code == 422


# ---------------------------------------------------------------------------
# E4  DELETE /conversations/{conversation_id}
# ---------------------------------------------------------------------------


def test_delete_then_404(client: TestClient, dataset_id: uuid.UUID) -> None:
    conversation_id = created_id(client, dataset_id)
    response = client.delete(f"{API}/conversations/{conversation_id}")
    assert response.status_code == 200
    assert response.json() == {
        "message": "Conversation deleted.",
        "conversation_id": str(conversation_id),
    }
    assert client.get(f"{API}/conversations/{conversation_id}").status_code == 404
    again = client.delete(f"{API}/conversations/{conversation_id}")
    assert again.status_code == 404
    assert again.json() == {"detail": f"Conversation {conversation_id} not found."}
    listed = client.get(f"{API}/datasets/{dataset_id}/conversations").json()
    assert listed["total"] == 0


def test_delete_during_running_turn_is_409_with_turn_id(
    client: TestClient, db: Session, dataset_id: uuid.UUID
) -> None:
    conversation_id = created_id(client, dataset_id)
    turn = start(db, conversation_id)
    response = client.delete(f"{API}/conversations/{conversation_id}")
    assert response.status_code == 409
    assert response.json() == {
        "detail": "Another request is still being processed in this conversation.",
        "turn_id": str(turn.turn_id),
    }
    # Nothing was deleted, and the turn still runs.
    body = client.get(f"{API}/conversations/{conversation_id}").json()
    assert body["active_turn"]["turn_id"] == str(turn.turn_id)

    finalise(db, turn)
    assert client.delete(f"{API}/conversations/{conversation_id}").status_code == 200


def test_delete_with_interrupted_turn_succeeds(
    client: TestClient, db: Session, dataset_id: uuid.UUID
) -> None:
    conversation_id = created_id(client, dataset_id)
    expire_lease(db, start(db, conversation_id))
    assert client.delete(f"{API}/conversations/{conversation_id}").status_code == 200
    assert client.get(f"{API}/conversations/{conversation_id}").status_code == 404


def test_deleting_the_dataset_removes_its_conversations(
    client: TestClient, db: Session, dataset_id: uuid.UUID
) -> None:
    conversation_id = new_conversation(db, dataset_id)
    assert client.delete(f"{API}/datasets/{dataset_id}").status_code == 200
    assert client.get(f"{API}/conversations/{conversation_id}").status_code == 404
    assert client.get(f"{API}/datasets/{dataset_id}/conversations").status_code == 404


# ---------------------------------------------------------------------------
# E5  GET /conversations/{conversation_id}/messages
# ---------------------------------------------------------------------------


def run_turns(db: Session, conversation_id: uuid.UUID, count: int) -> list[uuid.UUID]:
    """Finished turns of two messages each (user, assistant); return the turn ids."""
    turn_ids = []
    for _ in range(count):
        turn = start(db, conversation_id)
        finalise(db, turn)
        turn_ids.append(turn.turn_id)
    return turn_ids


def messages_url(conversation_id: uuid.UUID, **query: object) -> str:
    params = "&".join(f"{k}={v}" for k, v in query.items())
    return f"{API}/conversations/{conversation_id}/messages" + (f"?{params}" if params else "")


def test_messages_in_order_with_turn_associations(
    client: TestClient, db: Session, dataset_id: uuid.UUID
) -> None:
    conversation_id = created_id(client, dataset_id)
    turn_ids = run_turns(db, conversation_id, 2)
    body = client.get(messages_url(conversation_id)).json()
    assert body["conversation_id"] == str(conversation_id)
    assert (body["has_more"], body["next_after_seq"]) == (False, 4)
    assert [(m["seq"], m["role"], m["kind"], m["turn_id"]) for m in body["messages"]] == [
        (1, "user", "text", str(turn_ids[0])),
        (2, "assistant", "text", str(turn_ids[0])),
        (3, "user", "text", str(turn_ids[1])),
        (4, "assistant", "text", str(turn_ids[1])),
    ]
    first = body["messages"][0]
    assert set(first) == {
        "message_id",
        "turn_id",
        "seq",
        "role",
        "kind",
        "content",
        "payload",
        "created_at",
    }
    assert (first["content"], first["payload"]) == ("What drives revenue?", None)
    assert first["created_at"].endswith("Z")
    assert len({m["message_id"] for m in body["messages"]}) == 4


def test_message_pages_have_no_duplicates_or_gaps(
    client: TestClient, db: Session, dataset_id: uuid.UUID
) -> None:
    conversation_id = created_id(client, dataset_id)
    run_turns(db, conversation_id, 5)  # ten messages
    seen: list[int] = []
    after, pages = 0, 0
    while True:
        body = client.get(messages_url(conversation_id, after_seq=after, limit=3)).json()
        pages += 1
        seqs = [m["seq"] for m in body["messages"]]
        seen += seqs
        assert body["next_after_seq"] == seqs[-1]
        if not body["has_more"]:
            break
        assert len(seqs) == 3
        after = body["next_after_seq"]
    assert seen == list(range(1, 11))
    assert pages == 4  # 3 + 3 + 3 + 1

    # A page that ends exactly at the last message says there is no more.
    exact = client.get(messages_url(conversation_id, after_seq=5, limit=5)).json()
    assert [m["seq"] for m in exact["messages"]] == [6, 7, 8, 9, 10]
    assert exact["has_more"] is False


def test_messages_after_the_end_and_when_empty(
    client: TestClient, db: Session, dataset_id: uuid.UUID
) -> None:
    conversation_id = created_id(client, dataset_id)
    empty = client.get(messages_url(conversation_id)).json()
    assert empty == {
        "conversation_id": str(conversation_id),
        "messages": [],
        "has_more": False,
        "next_after_seq": None,
    }
    run_turns(db, conversation_id, 1)
    beyond = client.get(messages_url(conversation_id, after_seq=2)).json()
    assert (beyond["messages"], beyond["has_more"], beyond["next_after_seq"]) == ([], False, None)


def test_new_messages_appear_after_the_cursor(
    client: TestClient, db: Session, dataset_id: uuid.UUID
) -> None:
    conversation_id = created_id(client, dataset_id)
    run_turns(db, conversation_id, 1)
    cursor = client.get(messages_url(conversation_id)).json()["next_after_seq"]
    run_turns(db, conversation_id, 1)
    later = client.get(messages_url(conversation_id, after_seq=cursor)).json()
    assert [m["seq"] for m in later["messages"]] == [3, 4]


def test_messages_of_unknown_conversation_is_404(client: TestClient) -> None:
    missing = uuid.uuid4()
    response = client.get(messages_url(missing))
    assert response.status_code == 404
    assert response.json() == {"detail": f"Conversation {missing} not found."}


@pytest.mark.parametrize(
    "query",
    [
        {"after_seq": -1},
        {"after_seq": 2_147_483_648},
        {"after_seq": "x"},
        {"limit": 0},
        {"limit": 201},
        {"limit": "x"},
    ],
)
def test_messages_reject_invalid_paging(
    client: TestClient, dataset_id: uuid.UUID, query: dict
) -> None:
    conversation_id = created_id(client, dataset_id)
    assert client.get(messages_url(conversation_id, **query)).status_code == 422


def test_messages_accept_the_bounds(client: TestClient, dataset_id: uuid.UUID) -> None:
    conversation_id = created_id(client, dataset_id)
    response = client.get(messages_url(conversation_id, after_seq=2_147_483_647, limit=200))
    assert response.status_code == 200 and response.json()["messages"] == []


# ---------------------------------------------------------------------------
# Authorization: owner and dataset checks
# ---------------------------------------------------------------------------


@pytest.fixture
def act_as():
    """Make the API act for another owner (``get_owner`` override)."""

    def apply(owner: OwnerContext) -> None:
        app.dependency_overrides[get_owner] = lambda: owner

    yield apply
    app.dependency_overrides.pop(get_owner, None)


def test_stranger_gets_the_same_404_as_for_a_missing_conversation(
    client: TestClient, db: Session, dataset_id: uuid.UUID, act_as
) -> None:
    conversation_id = created_id(client, dataset_id)
    run_turns(db, conversation_id, 1)
    missing = uuid.uuid4()

    act_as(STRANGER)
    for method, suffix in (("get", ""), ("delete", ""), ("get", "/messages")):
        theirs = client.request(method, f"{API}/conversations/{conversation_id}{suffix}")
        absent = client.request(method, f"{API}/conversations/{missing}{suffix}")
        assert theirs.status_code == absent.status_code == 404
        assert theirs.json() == {"detail": f"Conversation {conversation_id} not found."}
        assert absent.json() == {"detail": f"Conversation {missing} not found."}
        assert set(theirs.headers) == set(absent.headers)
    listed = client.get(f"{API}/datasets/{dataset_id}/conversations").json()
    assert (listed["conversations"], listed["total"]) == ([], 0)

    # The stranger's delete removed nothing.
    app.dependency_overrides.pop(get_owner)
    body = client.get(f"{API}/conversations/{conversation_id}").json()
    assert body["message_count"] == 2


def test_stranger_deleting_during_a_running_turn_gets_404_not_409(
    client: TestClient, db: Session, dataset_id: uuid.UUID, act_as
) -> None:
    conversation_id = created_id(client, dataset_id)
    turn = start(db, conversation_id)
    missing = uuid.uuid4()

    def snapshot() -> tuple:
        db.rollback()
        conversation = db.get(Conversation, conversation_id)
        row = db.get(ConversationTurn, turn.turn_id)
        return (
            conversation.status,
            conversation.last_seq,
            conversation.updated_at,
            row.status,
            row.lease_expires_at,
            row.cancel_requested_at,
            row.finished_at,
        )

    before = snapshot()
    act_as(STRANGER)
    theirs = client.delete(f"{API}/conversations/{conversation_id}")
    absent = client.delete(f"{API}/conversations/{missing}")

    # Ownership is checked before the running turn, so nothing leaks.
    assert theirs.status_code == absent.status_code == 404
    assert theirs.json() == {"detail": f"Conversation {conversation_id} not found."}
    assert absent.json() == {"detail": f"Conversation {missing} not found."}
    assert set(theirs.headers) == set(absent.headers)
    assert str(turn.turn_id) not in theirs.text
    assert snapshot() == before

    app.dependency_overrides.pop(get_owner)
    body = client.get(f"{API}/conversations/{conversation_id}").json()
    assert body["active_turn"]["turn_id"] == str(turn.turn_id)
    assert body["active_turn"]["status"] == "running"
    assert client.delete(f"{API}/conversations/{conversation_id}").status_code == 409


def test_each_owner_sees_only_their_own_conversations(
    client: TestClient, dataset_id: uuid.UUID, act_as
) -> None:
    mine = created_id(client, dataset_id)
    act_as(STRANGER)
    theirs = created_id(client, dataset_id)
    listed = client.get(f"{API}/datasets/{dataset_id}/conversations").json()
    assert [c["conversation_id"] for c in listed["conversations"]] == [str(theirs)]
    assert client.get(f"{API}/conversations/{mine}").status_code == 404

    app.dependency_overrides.pop(get_owner)
    listed = client.get(f"{API}/datasets/{dataset_id}/conversations").json()
    assert [c["conversation_id"] for c in listed["conversations"]] == [str(mine)]
    assert listed["total"] == 1
    assert client.get(f"{API}/conversations/{theirs}").status_code == 404


def test_messages_never_cross_conversations(
    client: TestClient, db: Session, dataset_id: uuid.UUID
) -> None:
    first, second = created_id(client, dataset_id), created_id(client, dataset_id)
    turn_ids = run_turns(db, first, 1)
    assert client.get(messages_url(second)).json()["messages"] == []
    assert {m["turn_id"] for m in client.get(messages_url(first)).json()["messages"]} == {
        str(turn_ids[0])
    }


def test_dataset_access_is_checked_separately(
    client: TestClient, db: Session, dataset_id: uuid.UUID
) -> None:
    """Datasets have no owners until Phase 7, but a refusal of the dataset check
    alone must hide the dataset and its conversations."""
    conversation_id = created_id(client, dataset_id)
    deny = patch.multiple(
        "app.services.conversation.store", can_access_dataset=lambda owner, dataset: False
    )
    deny_lock = patch.multiple(
        "app.services.conversation.locking", can_access_dataset=lambda owner, dataset: False
    )
    with deny, deny_lock:
        assert create(client, dataset_id).status_code == 404
        assert client.get(f"{API}/datasets/{dataset_id}/conversations").status_code == 404
        for method, suffix in (("get", ""), ("delete", ""), ("get", "/messages")):
            response = client.request(method, f"{API}/conversations/{conversation_id}{suffix}")
            assert response.status_code == 404
            assert response.json() == {"detail": f"Conversation {conversation_id} not found."}
    assert client.get(f"{API}/conversations/{conversation_id}").status_code == 200


def test_get_owner_is_the_local_guest() -> None:
    assert get_owner() == OWNER
    assert get_owner().guest_id == LOCAL_GUEST_ID


# ---------------------------------------------------------------------------
# Lifecycle: recovery of an interrupted turn; M3.4 creates no turns
# ---------------------------------------------------------------------------


def test_get_recovers_an_interrupted_turn_once(
    client: TestClient, db: Session, dataset_id: uuid.UUID
) -> None:
    conversation_id = created_id(client, dataset_id)
    turn = start(db, conversation_id)
    expire_lease(db, turn)

    body = client.get(f"{API}/conversations/{conversation_id}").json()
    assert (body["status"], body["active_turn"], body["message_count"]) == ("idle", None, 2)
    row = db.get(ConversationTurn, turn.turn_id)
    assert (row.status, row.outcome, row.error_code) == ("failed", "failure", "interrupted")
    assert row.finished_at is not None

    notice = client.get(messages_url(conversation_id)).json()["messages"][-1]
    assert (notice["seq"], notice["role"], notice["kind"]) == (2, "assistant", "notice")
    assert notice["payload"] == {"code": "interrupted"}
    assert notice["turn_id"] == str(turn.turn_id)
    assert "interrupted" in notice["content"]

    # Reading again changes nothing: there is one notice.
    again = client.get(f"{API}/conversations/{conversation_id}").json()
    assert again["message_count"] == 2 and again["updated_at"] == body["updated_at"]


def test_get_cancels_an_interrupted_turn_whose_cancel_was_requested(
    client: TestClient, db: Session, dataset_id: uuid.UUID
) -> None:
    conversation_id = created_id(client, dataset_id)
    turn = start(db, conversation_id)
    db.rollback()
    db.get(ConversationTurn, turn.turn_id).cancel_requested_at = datetime.now(UTC)
    db.commit()
    expire_lease(db, turn)

    body = client.get(f"{API}/conversations/{conversation_id}").json()
    assert body["active_turn"] is None and body["status"] == "idle"
    assert db.get(ConversationTurn, turn.turn_id).status == "cancelled"


def test_list_shows_an_interrupted_turn_as_idle_without_writing(
    client: TestClient, db: Session, dataset_id: uuid.UUID
) -> None:
    conversation_id = created_id(client, dataset_id)
    turn = start(db, conversation_id)
    expire_lease(db, turn)

    listed = client.get(f"{API}/datasets/{dataset_id}/conversations").json()
    assert listed["conversations"][0]["status"] == "idle"
    db.rollback()
    assert db.get(ConversationTurn, turn.turn_id).status == "running"  # not recovered
    assert conversation_row(db, conversation_id).status == "processing"


def test_m34_cannot_create_turns_or_messages(
    client: TestClient, db: Session, dataset_id: uuid.UUID
) -> None:
    conversation_id = created_id(client, dataset_id)
    client.get(f"{API}/conversations/{conversation_id}")
    client.get(f"{API}/datasets/{dataset_id}/conversations")
    client.get(messages_url(conversation_id))
    body = {"content": "hello", "client_message_id": "m1"}
    assert client.post(messages_url(conversation_id), json=body).status_code == 405
    turn_id = uuid.uuid4()
    for path in (
        f"/conversations/{conversation_id}/turns/{turn_id}",
        f"/conversations/{conversation_id}/turns/{turn_id}/cancel",
        f"/conversations/{conversation_id}/plans",
        f"/plans/{uuid.uuid4()}",
        f"/conversations/{conversation_id}/clarifications/{uuid.uuid4()}/answers",
    ):
        assert client.get(f"{API}{path}").status_code in (404, 405)
        assert client.post(f"{API}{path}", json={}).status_code in (404, 405)
    db.rollback()
    assert db.scalar(select(func.count()).select_from(ConversationTurn)) == 0
    assert db.scalar(select(func.count()).select_from(ConversationMessage)) == 0


# ---------------------------------------------------------------------------
# Provider independence: no provider, no inference, no budget writes
# ---------------------------------------------------------------------------


def _forbidden(*args: object, **kwargs: object) -> None:
    raise AssertionError("The conversation API must not touch the LLM layer.")


@pytest.mark.parametrize(
    "llm_settings",
    [
        {"llm_provider": "disabled"},
        {"llm_provider": "groq"},  # misconfigured: no key, no model
        {"llm_provider": "groq", "groq_api_key": "gsk_m34_never_used", "groq_model": ""},
        {"llm_provider": "unsupported-provider"},
    ],
)
def test_all_five_operations_work_without_a_usable_provider(
    client: TestClient,
    db: Session,
    dataset_id: uuid.UUID,
    tmp_upload_dir,
    llm_settings: dict,
) -> None:
    configured = Settings(_env_file=None, **llm_settings)  # type: ignore[call-arg]
    status = assistant_status(configured)
    assert status.enabled is False and status.status in ("disabled", "misconfigured")

    # A finished assistant turn with an assistant analysis, made through the services
    # before the guards go up, so that deletion has real rows to remove.
    full = created_id(client, dataset_id)
    record_id = assistant_record(db, dataset_id, full, LocalStorage(tmp_upload_dir))

    app.dependency_overrides[get_settings] = lambda: configured
    guards = [
        patch("app.services.llm.factory.create_provider", _forbidden),
        patch("app.services.llm.factory._http_client", _forbidden),
        patch.object(OpenAICompatibleProvider, "__init__", _forbidden),
        patch.object(FakeProvider, "__init__", _forbidden),
        patch.object(PostgresUsageLedger, "__init__", _forbidden),
        patch.object(InMemoryUsageLedger, "__init__", _forbidden),
        patch.object(openai.OpenAI, "__init__", _forbidden),
    ]
    try:
        for guard in guards:
            guard.start()
        created = create(client, dataset_id)
        assert created.status_code == 201
        conversation_id = created.json()["conversation_id"]
        assert client.get(f"{API}/datasets/{dataset_id}/conversations").status_code == 200
        assert client.get(f"{API}/conversations/{conversation_id}").status_code == 200
        assert client.get(f"{API}/conversations/{full}").json()["message_count"] == 2
        assert client.get(messages_url(full)).status_code == 200
        assert client.delete(f"{API}/conversations/{conversation_id}").status_code == 200
        assert client.delete(f"{API}/conversations/{full}").status_code == 200
    finally:
        for guard in guards:
            guard.stop()
        app.dependency_overrides.pop(get_settings, None)

    db.rollback()
    assert db.scalar(select(func.count()).select_from(LlmUsageDaily)) == 0
    assert db.scalar(select(func.count()).select_from(LlmCall)) == 0
    assert db.get(AnalysisRecord, record_id) is None
    assert "gsk_m34_never_used" not in client.get(f"{API}/assistant/status").text


# ---------------------------------------------------------------------------
# OpenAPI contract
# ---------------------------------------------------------------------------

NEW_OPERATIONS = {
    ("/api/v1/datasets/{dataset_id}/conversations", "post"),
    ("/api/v1/datasets/{dataset_id}/conversations", "get"),
    ("/api/v1/conversations/{conversation_id}", "get"),
    ("/api/v1/conversations/{conversation_id}", "delete"),
    ("/api/v1/conversations/{conversation_id}/messages", "get"),
}


def test_openapi_documents_exactly_the_five_operations(client: TestClient) -> None:
    spec = client.get("/api/openapi.json").json()
    operations = {
        (path, method)
        for path, item in spec["paths"].items()
        for method in item
        if "conversation" in path or "/turns" in path or "/plans" in path
    }
    assert operations == NEW_OPERATIONS
    for path, method in NEW_OPERATIONS:
        assert spec["paths"][path][method]["tags"] == ["conversations"]


def test_openapi_responses_and_schemas(client: TestClient) -> None:
    spec = client.get("/api/openapi.json").json()
    paths, schemas = spec["paths"], spec["components"]["schemas"]

    def responses(path: str, method: str) -> dict:
        return paths[f"/api/v1{path}"][method]["responses"]

    create_responses = responses("/datasets/{dataset_id}/conversations", "post")
    assert {"201", "400", "404", "422"} <= set(create_responses)
    assert "200" not in create_responses
    assert {"200", "404", "422"} <= set(responses("/datasets/{dataset_id}/conversations", "get"))
    assert {"200", "404", "422"} <= set(responses("/conversations/{conversation_id}", "get"))
    delete_responses = responses("/conversations/{conversation_id}", "delete")
    assert {"200", "404", "409", "422"} <= set(delete_responses)
    conflict = delete_responses["409"]["content"]["application/json"]["schema"]["$ref"]
    assert conflict.endswith("/TurnConflictResponse")
    assert set(schemas["TurnConflictResponse"]["required"]) == {"detail", "turn_id"}

    params = {
        p["name"]: p["schema"]
        for p in paths["/api/v1/conversations/{conversation_id}/messages"]["get"]["parameters"]
        if p["in"] == "query"
    }
    assert params["after_seq"]["minimum"] == 0
    assert params["limit"]["minimum"] == 1 and params["limit"]["maximum"] == 200

    conversation = set(schemas["ConversationResponse"]["properties"])
    assert conversation == {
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
    assert set(schemas["MessageListResponse"]["properties"]) == {
        "conversation_id",
        "messages",
        "has_more",
        "next_after_seq",
    }
    for name in ("AnalysisRecordResponse", "AnalysisRecordSummary"):
        assert {"origin", "conversation_id"} <= set(schemas[name]["required"])
        origin = schemas[name]["properties"]["origin"]
        assert origin["enum"] == ["manual", "assistant"]
