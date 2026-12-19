"""What may be stored: size limits and characters PostgreSQL cannot hold."""

import json

import pytest
from pydantic import ValidationError

from app.config import Settings
from app.services.conversation.content import (
    MessageDraft,
    TurnInput,
    check_message,
    check_state,
    compact_json,
)
from app.services.conversation.errors import ContentTooLargeError, InvalidContentError

SETTINGS = Settings(_env_file=None)


def draft(role: str = "user", kind: str = "text", content: str = "hi", payload=None):
    return MessageDraft(role=role, kind=kind, content=content, payload=payload)


@pytest.mark.parametrize(("role", "limit"), [("user", 4_000), ("assistant", 12_000)])
def test_message_length_limit(role: str, limit: int) -> None:
    check_message(draft(role, content="é" * limit), SETTINGS)
    with pytest.raises(ContentTooLargeError):
        check_message(draft(role, content="é" * (limit + 1)), SETTINGS)


def test_payload_and_state_limit_is_in_bytes() -> None:
    room = 131_072 - len(b'{"t":""}')
    fits, too_big = {"t": "é" * (room // 2)}, {"t": "é" * (room // 2) + "a"}
    check_message(draft("assistant", "findings", payload=fits), SETTINGS)
    check_state(fits, SETTINGS)
    with pytest.raises(ContentTooLargeError):
        check_message(draft("assistant", "findings", payload=too_big), SETTINGS)
    with pytest.raises(ContentTooLargeError):
        check_state(too_big, SETTINGS)


@pytest.mark.parametrize("content", ["", "  \n", "a\x00b", "bad \ud800"])
def test_unstorable_text_is_rejected(content: str) -> None:
    with pytest.raises(InvalidContentError):
        check_message(
            MessageDraft.model_construct(role="user", kind="text", content=content, payload=None),
            SETTINGS,
        )


@pytest.mark.parametrize(
    "value",
    [
        {"a": ["x\x00"]},
        {"a\x00": 1},
        {"a": float("nan")},
        {"a": float("inf")},
        {1: "a"},
        {"a": {1}},
    ],
)
def test_unstorable_json_is_rejected(value: object) -> None:
    with pytest.raises(InvalidContentError):
        compact_json(value)


def test_an_escaped_nul_written_by_the_user_is_fine() -> None:
    assert json.loads(compact_json({"a": "\\u0000"})) == {"a": "\\u0000"}


@pytest.mark.parametrize(
    ("role", "kind"),
    [("user", "findings"), ("user", "notice"), ("assistant", "clarification_answer")],
)
def test_kind_must_fit_the_role(role: str, kind: str) -> None:
    with pytest.raises(ValidationError):
        draft(role, kind)


def test_fingerprint_identifies_the_stored_content() -> None:
    def fingerprint(**kw) -> str:
        return TurnInput(**{"client_message_id": "a", "content": "x"} | kw).fingerprint()

    same = {"payload": {"a": 1, "b": 2}}
    assert fingerprint(**same) == fingerprint(payload={"b": 2, "a": 1}, client_message_id="z")
    assert len(fingerprint()) == 64
    variants = [{}, same, {"content": "x "}, {"input_kind": "clarification_answer"}]
    assert len({fingerprint(**v) for v in variants}) == 4


@pytest.mark.parametrize("client_message_id", ["", "x" * 65])
def test_client_message_id_length(client_message_id: str) -> None:
    with pytest.raises(ValidationError):
        TurnInput(client_message_id=client_message_id, content="x")


@pytest.mark.parametrize(
    "bad",
    [
        {"conversation_max_message_chars": 10_001},
        {"conversation_max_assistant_message_chars": 20_001},
        {"conversation_max_payload_bytes": 131_073},
        {"conversation_turn_timeout_seconds": 0},
    ],
)
def test_settings_can_only_tighten_the_limits(bad: dict) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, **bad)
