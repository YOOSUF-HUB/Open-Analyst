"""The llm_calls audit: exact usage, and nothing sensitive."""

import json
import logging
import uuid

import httpx2
import pytest
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

from app.models import LlmCall
from app.services.conversation import store
from app.services.conversation.llm_audit import (
    ContextItem,
    ContextManifest,
    LlmCallReport,
    record_llm_call,
)
from app.services.conversation.locking import TurnRef
from app.services.llm.errors import LLMError
from tests.conversation_helpers import OWNER, finalise, new_conversation, start, upload
from tests.unit.test_llm_provider import API_KEY, VALID, budgeted, chat_body, ok


@pytest.fixture
def db(db_session):
    return db_session


@pytest.fixture
def turn(client, db):
    return start(db, new_conversation(db, upload(client)))


@pytest.fixture
def audit(db_engine, turn):
    factory = sessionmaker(bind=db_engine)

    def run(responses: list, *, limit: int = 0, context=()) -> LlmCall:
        h, _ = budgeted(responses, limit=limit)
        try:
            outcome = h.run()
        except LLMError as exc:
            outcome = exc
        report = LlmCallReport.of(
            h.provider, outcome, purpose="plan_analysis", prompt_version="v1", context=context
        )
        call_id = record_llm_call(factory, turn, report)
        with factory() as fresh:
            return fresh.get(LlmCall, call_id)

    return run


TIMEOUT = httpx2.ReadTimeout("x")


@pytest.mark.parametrize(
    ("responses", "limit", "tokens", "reported", "unknown", "status", "error"),
    [
        ([ok()], 0, (11, 4), 1, 0, "completed", None),
        ([TIMEOUT, ok()], 0, (11, 4), 1, 1, "completed", None),
        ([httpx2.Response(200, json=chat_body(VALID))], 0, (0, 0), 0, 1, "completed", None),
        ([TIMEOUT] * 3, 0, (0, 0), 0, 3, "failed", "llm_timeout"),
        ([], 100, (0, 0), 0, 0, "failed", "llm_budget_exceeded"),
        ([ok(None, refusal="no")], 0, (11, 4), 1, 0, "failed", "llm_refused"),
    ],
    ids=["reported", "retried", "no-usage", "timeouts", "over-budget", "refused"],
)
def test_usage_is_recorded_exactly(
    audit, responses, limit, tokens, reported, unknown, status, error
) -> None:
    row = audit(responses, limit=limit)
    assert (row.input_tokens, row.output_tokens) == tokens
    assert row.usage_estimated is False  # unknown is not estimated
    assert (row.status, row.error_code, row.requests) == (status, error, reported + unknown)
    usage = row.context_manifest["usage"]
    assert (usage["reported_requests"], usage["unknown_requests"]) == (reported, unknown)
    assert bool(usage["retained_tokens"]) == bool(unknown)
    assert (row.provider, row.model, row.purpose) == ("groq", "test-model", "plan_analysis")


def test_manifest_is_versioned_with_separate_sections(audit) -> None:
    item = ContextItem(kind="column", ref="c0", reason="in_profile")
    manifest = audit([ok()], context=[item]).context_manifest
    assert manifest == {
        "version": 1,
        "context": {"items": [{"kind": "column", "ref": "c0", "reason": "in_profile"}]},
        "usage": {"reported_requests": 1, "unknown_requests": 0, "retained_tokens": 0},
    }
    ContextManifest.model_validate(manifest)
    for bad in ({"version": 2}, {"prompt": "x"}, {"usage": {}}, {"context": {"values": ["N"]}}):
        with pytest.raises(ValidationError):
            ContextManifest.model_validate(manifest | bad)


@pytest.mark.parametrize(
    "bad", [{"kind": "Free text"}, {"kind": "column", "ref": "north region"}, {"kind": "x" * 41}]
)
def test_manifest_cannot_hold_free_text(bad: dict) -> None:
    with pytest.raises(ValidationError):
        ContextItem(**bad)


def test_prompts_output_and_keys_are_never_stored_or_logged(audit, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    leak = httpx2.Response(
        400, json={"error": {"message": f"PROVIDER-TEXT {API_KEY}", "code": "x"}}
    )
    for responses in ([ok('{"label": "OUTPUT-CANARY"}'), ok()], [leak]):
        row = audit(responses)
        stored = json.dumps({c.name: str(getattr(row, c.name)) for c in LlmCall.__table__.columns})
        for secret in (API_KEY, "PROMPT-CANARY", "OUTPUT-CANARY", "PROVIDER-TEXT"):
            assert secret not in stored and secret not in caplog.text


def test_recorded_after_the_turn_ended_but_not_after_deletion(audit, db, turn) -> None:
    finalise(db, turn)
    assert audit([ok()]) is not None
    store.delete_conversation(db, OWNER, turn.conversation_id)
    h, _ = budgeted([ok()])
    report = LlmCallReport.of(h.provider, h.run(), purpose="p", prompt_version="v1")
    factory = sessionmaker(bind=db.get_bind())
    assert record_llm_call(factory, turn, report) is None
    assert db.scalars(select(LlmCall)).all() == []


def test_a_failing_audit_does_not_raise() -> None:
    def down():
        raise OperationalError("connect", {}, Exception("secret dsn"))

    h, _ = budgeted([ok()])
    report = LlmCallReport.of(h.provider, h.run(), purpose="p", prompt_version="v1")
    assert record_llm_call(down, TurnRef(uuid.uuid4(), uuid.uuid4()), report) is None
