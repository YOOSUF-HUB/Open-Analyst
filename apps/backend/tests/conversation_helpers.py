"""Shortcuts for driving the conversation services, shared by the SQLite
(tests/integration) and PostgreSQL (tests/postgres) suites."""

import io
import uuid
from datetime import timedelta

from fastapi.testclient import TestClient
from pydantic import TypeAdapter
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings
from app.models import AnalysisRecord, Conversation, ConversationTurn, ToolInvocation
from app.schemas.analysis import AnalysisRequest
from app.services.analysis import records
from app.services.conversation import plans, store, turns
from app.services.conversation.content import MessageDraft, TurnInput
from app.services.conversation.locking import TurnRef
from app.services.conversation.plans import AnalysisProvenance, PlanDraft
from app.services.conversation.turns import TurnResult, TurnSubmission
from app.services.conversation.views import PlanView
from app.services.ownership import OwnerContext, resolve_owner
from app.services.storage.base import StorageBackend

SETTINGS = Settings(_env_file=None)
OWNER = resolve_owner()
STRANGER = OwnerContext(kind="guest", guest_id=uuid.uuid4())

CSV = "region,revenue,units\nNorth,10.5,1\nSouth,20.0,2\nNorth,30.0,3\n"
DESCRIBE = {"operation": "describe", "columns": None}
SORT = {"operation": "sort", "columns": [{"column": "units", "direction": "desc"}]}


def upload(client: TestClient) -> uuid.UUID:
    response = client.post(
        "/api/v1/datasets/upload", files={"file": ("s.csv", io.BytesIO(CSV.encode()))}
    )
    assert response.status_code == 201, response.text
    return uuid.UUID(response.json()["dataset_id"])


def new_conversation(db: Session, dataset_id: uuid.UUID) -> uuid.UUID:
    return store.create_conversation(db, OWNER, dataset_id).id


def user_input(content: str = "What drives revenue?", message_id: str | None = None) -> TurnInput:
    return TurnInput(client_message_id=message_id or str(uuid.uuid4()), content=content)


def accept(
    db: Session, conversation_id: uuid.UUID, turn_input: TurnInput | None = None
) -> TurnSubmission:
    return turns.accept_turn(
        db,
        OWNER,
        conversation_id,
        turn_input or user_input(),
        provider="fake",
        model="m",
        settings=SETTINGS,
    )


def start(db: Session, conversation_id: uuid.UUID) -> TurnRef:
    return accept(db, conversation_id).turn.ref


def answer(text: str = "Done.", **kw) -> TurnResult:
    message = MessageDraft(role="assistant", kind="text", content=text)
    return TurnResult(**{"outcome": "answer", "messages": [message]} | kw)


def finalise(db: Session, turn: TurnRef, result: TurnResult | None = None):
    return turns.finalise_turn(db, turn, result or answer(), settings=SETTINGS)


def cancel(db: Session, turn: TurnRef, owner: OwnerContext = OWNER):
    return turns.request_cancel(db, owner, turn.conversation_id, turn.turn_id, settings=SETTINGS)


def recover(db: Session, conversation_id: uuid.UUID) -> bool:
    return turns.recover_if_stale(db, conversation_id, settings=SETTINGS)


def plan_draft(*requests: dict) -> PlanDraft:
    return PlanDraft(
        objective="Explain revenue",
        steps=[
            {"step_id": f"s{n}", "purpose": "p", "request": r}
            for n, r in enumerate(requests or (DESCRIBE, SORT), start=1)
        ],
    )


def save_plan(db: Session, turn: TurnRef, *requests: dict) -> PlanView:
    return plans.save_plan(db, turn, plan_draft(*requests), prompt_version="v1")


def provenance(turn: TurnRef, plan: PlanView, step: int = 1) -> AnalysisProvenance:
    return AnalysisProvenance(turn, plan.steps[step - 1].id)


def assistant_record(
    db: Session, dataset_id: uuid.UUID, conversation_id: uuid.UUID, storage: StorageBackend
) -> uuid.UUID:
    """Run one finished assistant turn with one completed step; return its record id."""
    turn = start(db, conversation_id)
    plan = save_plan(db, turn, DESCRIBE)
    record = records.submit_analysis(
        db,
        dataset_id,
        TypeAdapter(AnalysisRequest).validate_python(DESCRIBE),
        storage=storage,
        settings=SETTINGS,
        provenance=provenance(turn, plan),
    )
    finalise(db, turn)
    return record.record_id


def expire_lease(db: Session, turn: TurnRef) -> None:
    """Make the turn look abandoned: its lease ended long ago."""
    db.rollback()
    row = db.get(ConversationTurn, turn.turn_id)
    row.lease_expires_at = row.created_at - timedelta(days=1)
    db.commit()


def rows(db: Session, model, conversation_id: uuid.UUID) -> list:
    """Fresh rows of one conversation."""
    db.rollback()
    return list(db.scalars(select(model).where(model.conversation_id == conversation_id)))


def open_work(db: Session, conversation_id: uuid.UUID) -> int:
    """Records and steps that are not in a final status."""
    still_open = ("pending", "running")
    return sum(
        r.status in still_open
        for model in (AnalysisRecord, ToolInvocation)
        for r in rows(db, model, conversation_id)
    )


def conversation_row(db: Session, conversation_id: uuid.UUID) -> Conversation:
    db.rollback()
    return db.get(Conversation, conversation_id)
