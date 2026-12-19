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
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Literal, TypeVar

import httpx2
import openai
from pydantic import BaseModel, ValidationError

from app.services.llm.base import (
    CallAccounting,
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
from app.services.llm.usage import (
    DailyTokenBudget,
    Reservation,
    estimate_tokens,
    reservation_tokens,
)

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


# The only failures that prove a request was not sent.  Everything else, HTTP
# error statuses included, may have been charged (M3.1-D4).
_NEVER_SENT = (httpx2.ConnectError, httpx2.ConnectTimeout, httpx2.PoolTimeout)


def _reported_usage(reported: object) -> LLMUsage | None:
    """The provider's own token counts, from an SDK object or an error body."""

    def count(name: str) -> int | None:
        value = reported.get(name) if isinstance(reported, Mapping) else None
        if value is None:
            value = getattr(reported, name, None)
        valid = isinstance(value, int) and not isinstance(value, bool) and value >= 0
        return value if valid else None

    prompt, completion = count("prompt_tokens"), count("completion_tokens")
    if prompt is None or completion is None:
        return None
    return LLMUsage(prompt_tokens=prompt, completion_tokens=completion)


def _error_usage(exc: openai.APIStatusError) -> LLMUsage | None:
    """Usage in an error response.  ``exc.body`` holds only its ``error`` part."""
    try:
        body = exc.response.json()
    except ValueError:
        return None
    return _reported_usage(body.get("usage")) if isinstance(body, Mapping) else None


class _RequestAccount:
    """The usage of one HTTP request; closed at most once."""

    def __init__(self, tally: _Tally, reservation: Reservation | None, tokens: int) -> None:
        self._tally, self._reservation, self._tokens = tally, reservation, tokens
        self.open = True

    def settle(self, usage: LLMUsage) -> None:
        self.open = False
        self._tally.reported_requests += 1
        self._tally.reported += usage
        if self._reservation is not None:
            self._tally.budget.settle(self._reservation, usage)

    def release(self) -> None:
        self.open = False
        if self._reservation is not None:
            self._tally.budget.release(self._reservation)

    def retain(self) -> None:
        self.open = False
        self._tally.unknown_requests += 1
        self._tally.retained_tokens += self._tokens
        if self._reservation is not None:
            self._tally.budget.retain(self._reservation)


class _Tally:
    """Usage of one ``generate_structured`` call, over all its requests."""

    def __init__(self, budget: DailyTokenBudget | None) -> None:
        self.budget = budget
        self.attempts = 0
        self.reported_requests = 0
        self.unknown_requests = 0
        self.reported = LLMUsage()
        self.retained_tokens = 0
        self._first_request = True

    @contextmanager
    def request(self, tokens: int) -> Iterator[_RequestAccount]:
        """Reserve before the body runs.  If the body ends without closing the
        request, whatever the reason, its usage is unknown: retain it."""
        reservation = None
        if self.budget is not None:
            reservation = self.budget.reserve(tokens, first_request=self._first_request)
        self._first_request = False
        account = _RequestAccount(self, reservation, tokens)
        try:
            yield account
        finally:
            if account.open:
                account.retain()

    def report(self, mode: StructuredMode, latency_ms: int) -> CallAccounting:
        return CallAccounting(
            attempts=self.attempts,
            requests=self.reported_requests + self.unknown_requests,
            reported_requests=self.reported_requests,
            unknown_requests=self.unknown_requests,
            input_tokens=self.reported.prompt_tokens,
            output_tokens=self.reported.completion_tokens,
            retained_tokens=self.retained_tokens,
            structured_mode=mode,
            latency_ms=latency_ms,
        )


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
        started = self._clock()
        tally = _Tally(self._budget)

        def accounting() -> CallAccounting:
            return tally.report(
                self._effective_mode(), max(int((self._clock() - started) * 1000), 0)
            )

        try:
            result = self._generate(
                messages,
                schema,
                purpose,
                Deadline(timeout_s, self._clock),
                max_output_tokens,
                tally,
            )
        except LLMError as exc:
            exc.accounting = accounting()
            raise
        return result.model_copy(update={"accounting": accounting()})

    # -- internals ---------------------------------------------------------

    def _generate(
        self,
        messages: Sequence[LLMMessage],
        schema: type[T],
        purpose: str,
        deadline: Deadline,
        max_output_tokens: int | None,
        tally: _Tally,
    ) -> StructuredResult[T]:
        started = self._clock()
        conversation = list(messages)
        total_usage = LLMUsage()
        requests = 0
        mode = self._effective_mode()

        for attempt in (1, 2):
            tally.attempts = attempt
            try:
                completion, sent = self._complete(
                    conversation, schema, mode, deadline, purpose, max_output_tokens, tally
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
        tally: _Tally,
    ) -> tuple[_Completion, int]:
        """One generation with transient retries and a one-time mode fallback.

        Returns the completion and the number of HTTP requests sent.  Raises
        ``_InvalidGeneration`` (carrying the request count) or ``LLMError``.
        """
        requests = 0
        retry_index = 0
        while True:
            remaining = deadline.remaining()
            if remaining <= 0:
                raise LLMTimeoutError()
            requests += 1
            try:
                completion = self._request(
                    messages, schema, mode, remaining, max_output_tokens, tally
                )
                return completion, requests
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
        tally: _Tally,
    ) -> _Completion:
        payload = list(messages)
        if mode == "json_object":
            payload = [schema_instruction(schema), *payload]
        response_format = response_format_for(schema, mode)
        output_limit = max_output_tokens or self._max_output_tokens
        read_timeout = min(self._request_timeout_s, remaining_s)
        with tally.request(reservation_tokens(payload, response_format, output_limit)) as account:
            try:
                response = self._client.chat.completions.create(
                    model=self.model,
                    messages=[{"role": m.role, "content": m.content} for m in payload],
                    response_format=response_format,  # type: ignore[arg-type]
                    temperature=self._temperature,
                    max_completion_tokens=output_limit,
                    timeout=httpx2.Timeout(
                        read_timeout, connect=min(CONNECT_TIMEOUT_SECONDS, read_timeout)
                    ),
                )
            except openai.APIConnectionError as exc:  # includes APITimeoutError
                # The SDK keeps the transport error as the cause.
                if isinstance(exc.__cause__, _NEVER_SENT):
                    account.release()
                timed_out = isinstance(exc, openai.APITimeoutError)
                raise _Transient(
                    LLMTimeoutError() if timed_out else LLMUnavailableError()
                ) from None
            except openai.APIStatusError as exc:
                usage = _error_usage(exc)
                if usage is not None:
                    account.settle(usage)
                raise self._map_status_error(exc) from None
            except (openai.APIError, ValueError):
                # A success status with a body that is not valid JSON.
                raise LLMUnavailableError() from None

            usage = _reported_usage(getattr(response, "usage", None))
            if usage is not None:
                account.settle(usage)

        try:
            if not response.choices:
                raise _InvalidGeneration(["the response contained no choices"], None)
            choice = response.choices[0]
            content, finish_reason = choice.message.content, choice.finish_reason
            refused = getattr(choice.message, "refusal", None) or finish_reason == "content_filter"
        except (AttributeError, TypeError, LookupError):
            raise LLMUnavailableError() from None  # not a chat completion
        if refused:
            raise LLMRefusalError()
        return _Completion(
            content=content,
            usage=usage or self._estimated_usage(payload, content),
            finish_reason=finish_reason,
            mode=mode,
        )

    @staticmethod
    def _estimated_usage(payload: Sequence[LLMMessage], content: str | None) -> LLMUsage:
        """For ``StructuredResult.usage`` only.  The budget never uses estimates."""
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
