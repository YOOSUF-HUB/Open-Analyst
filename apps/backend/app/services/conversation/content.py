"""
What may be stored in messages, conversation state and plans.

Limits are checked here and refused, never shortened: choosing what to drop is
the job of the code that builds the content (M3.1 design §4.5).
"""

from __future__ import annotations

import hashlib
import json
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator

from app.config import Settings
from app.models.conversation import MessageKind, MessageRole, TurnInputKind
from app.services.conversation.errors import ContentTooLargeError, InvalidContentError

_KINDS_BY_ROLE = {
    MessageRole.USER: {MessageKind.TEXT, MessageKind.CLARIFICATION_ANSWER},
    MessageRole.ASSISTANT: {
        MessageKind.TEXT,
        MessageKind.CLARIFICATION_REQUEST,
        MessageKind.PLAN,
        MessageKind.FINDINGS,
        MessageKind.NOTICE,
        MessageKind.ERROR,
    },
}


class MessageDraft(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    role: Literal["user", "assistant"]
    kind: Literal[
        "text",
        "clarification_request",
        "clarification_answer",
        "plan",
        "findings",
        "notice",
        "error",
    ]
    content: str
    payload: dict[str, JsonValue] | None = None

    @model_validator(mode="after")
    def _kind_fits_role(self) -> Self:
        if self.kind not in _KINDS_BY_ROLE[self.role]:
            raise ValueError(f"A {self.role} message cannot be a {self.kind}.")
        return self


class TurnInput(BaseModel):
    """What the user sent: a message, or answers to clarification questions."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    client_message_id: str = Field(min_length=1, max_length=64)
    input_kind: Literal["message", "clarification_answer"] = TurnInputKind.MESSAGE
    content: str
    payload: dict[str, JsonValue] | None = None

    def to_message(self) -> MessageDraft:
        kind = (
            MessageKind.TEXT
            if self.input_kind == TurnInputKind.MESSAGE
            else MessageKind.CLARIFICATION_ANSWER
        )
        return MessageDraft(
            role=MessageRole.USER, kind=kind, content=self.content, payload=self.payload
        )

    def fingerprint(self) -> str:
        """SHA-256 of exactly what is stored, to detect a reused id."""
        stored = {"kind": self.input_kind, "content": self.content, "payload": self.payload}
        return hashlib.sha256(compact_json(stored, sort_keys=True)).hexdigest()


def compact_json(value: object, *, sort_keys: bool = False) -> bytes:
    """Compact UTF-8 JSON, refusing what PostgreSQL's JSONB cannot hold."""
    try:
        _check_strings(value)
        return json.dumps(
            value,
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
            sort_keys=sort_keys,
        ).encode()
    except (TypeError, ValueError, RecursionError) as exc:  # includes UnicodeEncodeError
        raise InvalidContentError("The content is not valid JSON.") from exc


def check_json(value: object, max_bytes: int, what: str) -> None:
    size = len(compact_json(value))
    if size > max_bytes:
        raise ContentTooLargeError(f"The {what} is too large ({size} of {max_bytes} bytes).")


def check_text(value: str) -> None:
    """PostgreSQL rejects NUL characters and unpaired surrogates."""
    if "\x00" in value:
        raise InvalidContentError("Text cannot contain NUL characters.")
    try:
        value.encode()
    except UnicodeEncodeError as exc:
        raise InvalidContentError("Text contains invalid characters.") from exc


def _check_strings(value: object) -> None:
    if isinstance(value, str):
        check_text(value)
    elif isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise TypeError("JSON object keys must be strings")
            check_text(key)
            _check_strings(item)
    elif isinstance(value, list | tuple):
        for item in value:
            _check_strings(item)


def check_message(draft: MessageDraft, settings: Settings) -> None:
    if not draft.content.strip():
        raise InvalidContentError("A message cannot be empty.")
    check_text(draft.content)
    limit = (
        settings.conversation_max_message_chars
        if draft.role == MessageRole.USER
        else settings.conversation_max_assistant_message_chars
    )
    if len(draft.content) > limit:
        raise ContentTooLargeError(f"A message can have at most {limit} characters.")
    if draft.payload is not None:
        check_json(draft.payload, settings.conversation_max_payload_bytes, "message payload")


def check_state(state: dict[str, JsonValue], settings: Settings) -> None:
    check_json(state, settings.conversation_max_payload_bytes, "conversation state")
