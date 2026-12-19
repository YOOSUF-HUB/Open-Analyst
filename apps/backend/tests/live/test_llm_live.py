"""
Opt-in live compatibility check against the configured provider (Q12, Q18).

Never runs in CI or by default.  Run it explicitly with real credentials:

    LLM_PROVIDER=groq GROQ_API_KEY=... GROQ_MODEL=<model id> \
        pytest -m llm_live tests/live -s

It sends synthetic prompts only (no dataset content) using schemas shaped
like the Phase 3 ones (enums, optional fields, nested lists, ``$defs``) and
prints the structured-output mode used, the validation pass rate and
latency.  It is the evidence used to choose ``GROQ_MODEL`` (decisions U2).
"""

from __future__ import annotations

import os
import statistics
from typing import Literal

import pytest
from pydantic import BaseModel, Field

from app.config import Settings
from app.services.llm.base import LLMMessage
from app.services.llm.errors import LLMError
from app.services.llm.factory import assistant_status, create_provider
from app.services.llm.usage import InMemoryUsageLedger

pytestmark = pytest.mark.llm_live

RUNS_PER_SCHEMA = int(os.environ.get("LLM_LIVE_RUNS", "3"))


class Question(BaseModel):
    id: str = Field(max_length=40)
    text: str = Field(max_length=300)
    options: list[str] = Field(default_factory=list, max_length=6)


class IntentProbe(BaseModel):
    objective: str = Field(max_length=500)
    clarity: Literal["clear", "ambiguous", "out_of_scope"]
    questions: list[Question] = Field(default_factory=list, max_length=3)
    assumption: str | None = Field(default=None, max_length=300)


class StepProbe(BaseModel):
    operation: Literal["aggregate", "describe", "correlate", "filter", "sort"]
    columns: list[str] = Field(max_length=10)
    group_by: list[str] = Field(default_factory=list, max_length=5)
    rationale: str = Field(max_length=300)


class PlanProbe(BaseModel):
    goal_type: Literal["summary", "comparison", "trend", "relationship"]
    steps: list[StepProbe] = Field(min_length=1, max_length=5)


CASES: list[tuple[type[BaseModel], str]] = [
    (
        IntentProbe,
        "Columns: region (category), revenue (number), order_date (date). "
        "User objective: 'How are we doing?'. Assess whether the objective is clear; "
        "if ambiguous ask at most 3 short questions.",
    ),
    (
        PlanProbe,
        "Columns: region (category), revenue (number), cost (number). "
        "User objective: 'Compare revenue by region and check if cost relates to revenue'. "
        "Produce an analysis plan using only the listed columns.",
    ),
]


def _settings() -> Settings:
    return Settings()


@pytest.fixture(scope="module")
def configured() -> Settings:
    settings = _settings()
    status = assistant_status(settings)
    if status.status != "ready":
        pytest.skip(f"live provider not configured: {status.detail or status.status}")
    return settings


@pytest.mark.parametrize(("schema", "task"), CASES, ids=[c[0].__name__ for c in CASES])
def test_structured_output_compatibility(
    configured: Settings, schema: type[BaseModel], task: str
) -> None:
    latencies: list[int] = []
    modes: set[str] = set()
    failures: list[str] = []
    for _ in range(RUNS_PER_SCHEMA):
        # Standalone: no database, so the budget is counted in memory.
        provider = create_provider(configured, ledger=InMemoryUsageLedger())
        try:
            result = provider.generate_structured(
                [
                    LLMMessage(
                        role="system",
                        content="You are a data-analysis planner. Reply only with JSON.",
                    ),
                    LLMMessage(role="user", content=task),
                ],
                schema,
                purpose=f"live_check:{schema.__name__}",
                timeout_s=60,
            )
        except LLMError as exc:
            failures.append(type(exc).__name__)
            continue
        latencies.append(result.latency_ms)
        modes.add(result.structured_mode)

    passed = RUNS_PER_SCHEMA - len(failures)
    print(
        f"\n[llm_live] provider={configured.llm_provider} model={configured.groq_model} "
        f"schema={schema.__name__} mode={sorted(modes)} pass={passed}/{RUNS_PER_SCHEMA} "
        f"median_latency_ms={statistics.median(latencies) if latencies else 'n/a'} "
        f"failures={failures}"
    )
    assert passed == RUNS_PER_SCHEMA
