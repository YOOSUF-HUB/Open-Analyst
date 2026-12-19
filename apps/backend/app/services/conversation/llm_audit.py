"""
The audit of LLM calls: ``llm_calls``, one row per logical call.

Metadata only.  There is no field for prompts, responses, credentials or
provider error text, and the manifest accepts only short codes and references.

The audit is not the budget: ``llm_usage_daily`` is authoritative, and audit
rows disappear with their conversation.  Never correct one from the other.

Manifest, version 1::

    {"version": 1,
     "context": {"items": [{"kind": "column", "ref": "c0", "reason": "in_profile"}]},
     "usage": {"reported_requests": 1, "unknown_requests": 0, "retained_tokens": 0}}

``context`` says what was sent to the model (filled in from M4 on).  ``usage``
says how many requests reported their usage.  With ``unknown_requests`` above
zero, the token columns are a lower bound.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable, Sequence
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from app.models.llm_usage import LlmCall, LlmCallStatus
from app.services.conversation.locking import TurnRef
from app.services.llm.base import CallAccounting, LLMProvider, StructuredResult
from app.services.llm.errors import LLMError

logger = logging.getLogger(__name__)

# Codes and references cannot hold free text: no spaces, and short.
_CODE = r"^[a-z][a-z0-9_]{0,39}$"
_REF = r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,79}$"


class _Strict(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class ContextItem(_Strict):
    """One thing included in, or left out of, a prompt.

    ``ref`` is an internal reference such as ``c0``, never a name or a value.
    """

    kind: str = Field(pattern=_CODE)
    ref: str | None = Field(default=None, pattern=_REF)
    reason: str | None = Field(default=None, pattern=_CODE)


class ContextSection(_Strict):
    items: list[ContextItem] = Field(default_factory=list, max_length=500)


class UsageSection(_Strict):
    reported_requests: int = Field(ge=0)
    unknown_requests: int = Field(ge=0)
    retained_tokens: int = Field(ge=0)


class ContextManifest(_Strict):
    version: Literal[1] = 1
    context: ContextSection = Field(default_factory=ContextSection)
    usage: UsageSection


class LlmCallReport(_Strict):
    purpose: str = Field(min_length=1, max_length=40)
    provider: str = Field(min_length=1, max_length=30)
    model: str = Field(min_length=1, max_length=100)
    prompt_version: str = Field(min_length=1, max_length=20)
    accounting: CallAccounting
    error_code: str | None = Field(default=None, pattern=_CODE)
    context: ContextSection = Field(default_factory=ContextSection)

    @classmethod
    def of(
        cls,
        provider: LLMProvider,
        outcome: StructuredResult | LLMError,
        *,
        purpose: str,
        prompt_version: str,
        context: Sequence[ContextItem] = (),
    ) -> Self:
        """Describe a finished call, successful or failed."""
        if outcome.accounting is None:
            raise ValueError("The outcome has no accounting data.")
        return cls(
            purpose=purpose,
            provider=provider.name,
            model=provider.model,
            prompt_version=prompt_version,
            accounting=outcome.accounting,
            error_code=outcome.code if isinstance(outcome, LLMError) else None,
            context=ContextSection(items=list(context)),
        )

    def manifest(self) -> ContextManifest:
        used = self.accounting
        return ContextManifest(
            context=self.context,
            usage=UsageSection(
                reported_requests=used.reported_requests,
                unknown_requests=used.unknown_requests,
                retained_tokens=used.retained_tokens,
            ),
        )


def record_llm_call(
    session_factory: Callable[[], Session] | sessionmaker[Session],
    turn: TurnRef,
    report: LlmCallReport,
) -> uuid.UUID | None:
    """Store the audit row in its own transaction and return its id.

    Also after the turn has ended, because the call did happen.  Returns
    ``None`` if it could not be stored: the budget is already settled, and a
    missing audit row must not fail the turn.
    """
    used = report.accounting
    call_id = uuid.uuid4()
    row = LlmCall(
        id=call_id,
        conversation_id=turn.conversation_id,
        turn_id=turn.turn_id,
        purpose=report.purpose,
        provider=report.provider,
        model=report.model,
        prompt_version=report.prompt_version,
        structured_mode=used.structured_mode,
        context_manifest=report.manifest().model_dump(mode="json"),
        # Reported by the provider; unknown usage is in the manifest instead.
        input_tokens=used.input_tokens,
        output_tokens=used.output_tokens,
        usage_estimated=False,
        latency_ms=used.latency_ms,
        attempts=used.attempts,
        requests=used.requests,
        status=LlmCallStatus.FAILED if report.error_code else LlmCallStatus.COMPLETED,
        error_code=report.error_code,
    )
    try:
        with session_factory() as db:
            db.add(row)
            db.commit()
    except IntegrityError:
        logger.info("LLM call of turn %s not recorded: the turn was deleted", turn.turn_id)
        return None
    except SQLAlchemyError as exc:
        logger.error("LLM call of turn %s not recorded: %s", turn.turn_id, type(exc).__name__)
        return None
    return call_id
