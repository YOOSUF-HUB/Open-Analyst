"""
One adapter on the ``openai`` SDK for OpenAI-compatible chat-completions
endpoints (decisions Q2, Q15, Q18).  Phase 3 uses it for Groq; OpenAI and
Ollama reuse it once validated.

Logging rule: only purpose, provider, model, mode, attempt numbers, HTTP
status, error class, token counts and latency are logged.  Never prompts,
model output, provider error text or keys.
"""

from __future__ import annotations

import logging
import random
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Literal, TypeVar

import httpx2
import openai
from pydantic import BaseModel, ValidationError

from app.services.llm.base import (
    LLMCapabilities,
    LLMMessage,
    LLMUsage,
    StructuredMode,
    StructuredResult,
)
from app.services.llm.credentials import ProviderCredentials
from app.services.llm.errors import (
    LLMAuthenticationError,
    LLMConfigurationError,
    LLMContextLengthError,
    LLMError,
    LLMOutputValidationError,
    LLMRateLimitError,
    LLMRefusalError,
    LLMTimeoutError,
    LLMUnavailableError,
)
from app.services.llm.resilience import (
    CONNECT_TIMEOUT_SECONDS,
    RETRYABLE_STATUS_CODES,
    Deadline,
    parse_retry_after,
    retry_delay,
)
from app.services.llm.structured import (
    format_problems,
    repair_messages,
    response_format_for,
    schema_instruction,
    validate_output,
)
from app.services.llm.usage import DailyTokenBudget, estimate_tokens

logger = logging.getLogger(__name__)

T = TypeVar("T", bound=BaseModel)

StructuredModeSetting = Literal["auto", "json_schema", "json_object"]

# Per-process memory of models whose endpoint rejected ``json_schema``
# (``auto`` mode only), keyed by (provider, base_url, model).
_json_object_fallbacks: set[tuple[str, str, str]] = set()
_fallback_lock = threading.Lock()

_CONTEXT_LENGTH_MARKERS = (
    "context_length",
    "context length",
    "maximum context",
    "context window",
    "too many tokens",
    "reduce the length",
)
_SCHEMA_FAILURE_MARKERS = (
    "json_validate_failed",
    "does not match the expected schema",
    "failed to generate json",
    "failed to validate json",
)
_RESPONSE_FORMAT_MARKERS = ("response_format", "json_schema", "structured output")


def known_structured_mode(provider: str, base_url: str, model: str) -> StructuredMode | None:
    """The mode this process has fallen back to, if any (for status reporting)."""
    with _fallback_lock:
        if (provider, base_url, model) in _json_object_fallbacks:
            return "json_object"
    return None


def reset_structured_mode_cache() -> None:
    with _fallback_lock:
        _json_object_fallbacks.clear()


@dataclass
class _Completion:
    content: str | None
    usage: LLMUsage
    finish_reason: str | None
    mode: StructuredMode


class _InvalidGeneration(Exception):
    """The provider (or our parser) rejected the generated output; repairable."""

    def __init__(self, problems: list[str], previous_output: str | None) -> None:
        super().__init__("invalid generation")
        self.problems = problems
        self.previous_output = previous_output
        self.requests = 0


class _ResponseFormatUnsupported(Exception):
    pass


class _Transient(Exception):
    def __init__(self, error: LLMError, retry_after: float | None = None) -> None:
        super().__init__(type(error).__name__)
        self.error = error
        self.retry_after = retry_after


def _error_details(exc: openai.APIStatusError) -> tuple[str, str, str | None]:
    """(code, lowercase message, failed_generation) from a provider error body."""
    body = exc.body
    error: object = body.get("error", body) if isinstance(body, Mapping) else None
    code = ""
    message = ""
    failed_generation: str | None = None
    if isinstance(error, Mapping):
        code = str(error.get("code") or "")
        message = str(error.get("message") or "")
        generated = error.get("failed_generation")
        if isinstance(generated, str):
            failed_generation = generated
    if not message:
        message = str(exc.message or "")
    return code.lower(), message.lower(), failed_generation


class OpenAICompatibleProvider:
    def __init__(
        self,
        *,
        name: str,
        model: str,
        base_url: str,
        credentials: ProviderCredentials,
        structured_mode: StructuredModeSetting = "auto",
        temperature: float = 0.0,
        max_output_tokens: int = 2000,
        request_timeout_s: float = 60.0,
        max_retries: int = 2,
        context_window_tokens: int | None = None,
        budget: DailyTokenBudget | None = None,
        http_client: httpx2.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        rng: Callable[[], float] = random.random,
    ) -> None:
        if not model.strip():
            raise LLMConfigurationError("No model is configured.")
        self.name = name
        self.model = model
        self._base_url = base_url
        self._mode_setting = structured_mode
        self._temperature = temperature
        self._max_output_tokens = max_output_tokens
        self._request_timeout_s = request_timeout_s
        self._max_retries = max(max_retries, 0)
        self._context_window_tokens = context_window_tokens
        self._budget = budget
        self._sleep = sleep
        self._clock = clock
        self._rng = rng
        self._client = openai.OpenAI(
            api_key=credentials.api_key.get_secret_value(),
            base_url=base_url,
            max_retries=0,
            http_client=http_client,
        )

    # -- capabilities ------------------------------------------------------

    def _cache_key(self) -> tuple[str, str, str]:
        return (self.name, self._base_url, self.model)

    def _effective_mode(self) -> StructuredMode:
        if self._mode_setting == "json_object":
            return "json_object"
        if self._mode_setting == "auto" and known_structured_mode(*self._cache_key()):
            return "json_object"
        return "json_schema"

    @property
    def capabilities(self) -> LLMCapabilities:
        return LLMCapabilities(
            structured_output=self._effective_mode(),
            tool_calling=False,
            streaming=False,
            context_window_tokens=self._context_window_tokens,
        )

    # -- public API --------------------------------------------------------

    def generate_structured(
        self,
        messages: Sequence[LLMMessage],
        schema: type[T],
        *,
        purpose: str,
        timeout_s: float,
        max_output_tokens: int | None = None,
    ) -> StructuredResult[T]:
        deadline = Deadline(timeout_s, self._clock)
        started = self._clock()
        conversation = list(messages)
        total_usage = LLMUsage()
        requests = 0
        mode = self._effective_mode()

        for attempt in (1, 2):
            try:
                completion, sent = self._complete(
                    conversation, schema, mode, deadline, purpose, max_output_tokens
                )
                requests += sent
                total_usage = total_usage + completion.usage
                mode = completion.mode
                value = self._parse(completion, schema)
            except _InvalidGeneration as invalid:
                requests += invalid.requests
                logger.warning(
                    "llm output invalid purpose=%s provider=%s model=%s attempt=%d problems=%d",
                    purpose,
                    self.name,
                    self.model,
                    attempt,
                    len(invalid.problems),
                )
                if attempt == 2:
                    raise LLMOutputValidationError() from None
                conversation = conversation + repair_messages(
                    invalid.previous_output, invalid.problems
                )
                continue

            latency_ms = int((self._clock() - started) * 1000)
            logger.info(
                "llm call ok purpose=%s provider=%s model=%s mode=%s attempts=%d requests=%d "
                "prompt_tokens=%d completion_tokens=%d estimated=%s latency_ms=%d",
                purpose,
                self.name,
                self.model,
                mode,
                attempt,
                requests,
                total_usage.prompt_tokens,
                total_usage.completion_tokens,
                total_usage.estimated,
                latency_ms,
            )
            return StructuredResult[schema](  # type: ignore[valid-type]
                value=value,
                usage=total_usage,
                model=self.model,
                structured_mode=mode,
                latency_ms=latency_ms,
                attempts=attempt,
                requests=max(requests, 1),
            )
        raise LLMOutputValidationError()  # pragma: no cover - loop always returns or raises

    # -- internals ---------------------------------------------------------

    def _parse(self, completion: _Completion, schema: type[T]) -> T:
        if completion.finish_reason == "length":
            raise _InvalidGeneration(
                ["the response was cut off; respond with a shorter JSON object"],
                None,
            )
        if not completion.content:
            raise _InvalidGeneration(["the response was empty"], None)
        try:
            return validate_output(completion.content, schema)
        except ValidationError as exc:
            raise _InvalidGeneration(format_problems(exc), completion.content) from None

    def _complete(
        self,
        messages: list[LLMMessage],
        schema: type[BaseModel],
        mode: StructuredMode,
        deadline: Deadline,
        purpose: str,
        max_output_tokens: int | None,
    ) -> tuple[_Completion, int]:
        """One generation with transient retries and a one-time mode fallback.

        Returns the completion and the number of HTTP requests sent.  Raises
        ``_InvalidGeneration`` (carrying the request count) or ``LLMError``.
        """
        requests = 0
        retry_index = 0
        while True:
            if self._budget is not None:
                self._budget.check()
            remaining = deadline.remaining()
            if remaining <= 0:
                raise LLMTimeoutError()
            requests += 1
            try:
                return self._request(messages, schema, mode, remaining, max_output_tokens), requests
            except _ResponseFormatUnsupported:
                if mode == "json_schema" and self._mode_setting == "auto":
                    with _fallback_lock:
                        _json_object_fallbacks.add(self._cache_key())
                    logger.warning(
                        "llm json_schema unsupported; falling back to json_object "
                        "provider=%s model=%s",
                        self.name,
                        self.model,
                    )
                    mode = "json_object"
                    continue
                raise LLMConfigurationError(
                    "The configured model does not support the required structured-output mode."
                ) from None
            except _InvalidGeneration as invalid:
                invalid.requests = requests
                raise
            except _Transient as transient:
                logger.warning(
                    "llm transient error purpose=%s provider=%s model=%s error=%s retry=%d",
                    purpose,
                    self.name,
                    self.model,
                    type(transient.error).__name__,
                    retry_index,
                )
                if retry_index >= self._max_retries:
                    raise transient.error from None
                delay = retry_delay(retry_index, transient.retry_after, self._rng)
                if delay >= deadline.remaining():
                    raise transient.error from None
                self._sleep(delay)
                retry_index += 1

    def _request(
        self,
        messages: list[LLMMessage],
        schema: type[BaseModel],
        mode: StructuredMode,
        remaining_s: float,
        max_output_tokens: int | None,
    ) -> _Completion:
        payload = list(messages)
        if mode == "json_object":
            payload = [schema_instruction(schema), *payload]
        read_timeout = min(self._request_timeout_s, remaining_s)
        try:
            response = self._client.chat.completions.create(
                model=self.model,
                messages=[{"role": m.role, "content": m.content} for m in payload],
                response_format=response_format_for(schema, mode),  # type: ignore[arg-type]
                temperature=self._temperature,
                max_completion_tokens=max_output_tokens or self._max_output_tokens,
                timeout=httpx2.Timeout(
                    read_timeout, connect=min(CONNECT_TIMEOUT_SECONDS, read_timeout)
                ),
            )
        except openai.APITimeoutError:
            raise _Transient(LLMTimeoutError()) from None
        except openai.APIConnectionError:
            raise _Transient(LLMUnavailableError()) from None
        except openai.APIStatusError as exc:
            raise self._map_status_error(exc) from None

        if not response.choices:
            raise _InvalidGeneration(["the response contained no choices"], None)
        choice = response.choices[0]
        content = choice.message.content
        usage = self._usage(response.usage, payload, content)
        if self._budget is not None:
            self._budget.record(usage)
        if getattr(choice.message, "refusal", None) or choice.finish_reason == "content_filter":
            raise LLMRefusalError()
        return _Completion(
            content=content,
            usage=usage,
            finish_reason=choice.finish_reason,
            mode=mode,
        )

    @staticmethod
    def _usage(reported: object, payload: Sequence[LLMMessage], content: str | None) -> LLMUsage:
        prompt = getattr(reported, "prompt_tokens", None)
        completion = getattr(reported, "completion_tokens", None)
        if isinstance(prompt, int) and isinstance(completion, int):
            return LLMUsage(prompt_tokens=prompt, completion_tokens=completion)
        return LLMUsage(
            prompt_tokens=sum(estimate_tokens(m.content) for m in payload),
            completion_tokens=estimate_tokens(content or ""),
            estimated=True,
        )

    @staticmethod
    def _map_status_error(exc: openai.APIStatusError) -> Exception:
        status = exc.status_code
        code, message, failed_generation = _error_details(exc)
        if status in RETRYABLE_STATUS_CODES:
            retry_after = parse_retry_after(exc.response.headers.get("retry-after"))
            if status == 429:
                return _Transient(LLMRateLimitError(retry_after=retry_after), retry_after)
            return _Transient(LLMUnavailableError(), retry_after)
        if status in (401, 403):
            return LLMAuthenticationError()
        if status == 404:
            return LLMConfigurationError("The configured model or provider endpoint was not found.")
        if status == 413 or any(
            marker in f"{code} {message}" for marker in _CONTEXT_LENGTH_MARKERS
        ):
            return LLMContextLengthError()
        if status in (400, 422):
            if any(marker in f"{code} {message}" for marker in _SCHEMA_FAILURE_MARKERS):
                return _InvalidGeneration(
                    ["the response did not match the JSON schema"], failed_generation
                )
            if any(marker in message for marker in _RESPONSE_FORMAT_MARKERS):
                return _ResponseFormatUnsupported()
        return LLMError("The assistant's provider rejected the request.")
