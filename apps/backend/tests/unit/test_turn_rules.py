"""Pure lifecycle rules: transitions, derived statuses, plan structure."""

import itertools

import pytest
from pydantic import ValidationError

from app.services.analysis import exceptions as ex
from app.services.conversation.content import MessageDraft
from app.services.conversation.errors import InvalidTransitionError
from app.services.conversation.plans import PlanDraft, closing_plan_status, step_error_code
from app.services.conversation.turns import TurnResult, check_transition, resting_status

STATUSES = ["pending", "running", "completed", "failed", "cancelled"]
ALLOWED = {
    ("pending", "running"),
    ("pending", "failed"),
    ("pending", "cancelled"),
    ("running", "completed"),
    ("running", "failed"),
    ("running", "cancelled"),
}


@pytest.mark.parametrize(("old", "new"), list(itertools.product(STATUSES, STATUSES)))
def test_turn_transitions(old: str, new: str) -> None:
    if (old, new) in ALLOWED:
        check_transition(old, new)
    else:
        with pytest.raises(InvalidTransitionError):
            check_transition(old, new)


@pytest.mark.parametrize(
    ("steps", "turn", "plan"),
    [
        (["completed", "completed"], "completed", "completed"),
        (["completed", "completed"], "cancelled", "completed"),
        (["completed", "failed"], "completed", "partially_completed"),
        (["completed", "cancelled"], "cancelled", "partially_completed"),
        (["failed", "failed"], "completed", "failed"),
        (["cancelled", "cancelled"], "cancelled", "cancelled"),
        (["failed"], "failed", "failed"),
    ],
)
def test_plan_status_follows_from_its_steps(steps: list[str], turn: str, plan: str) -> None:
    assert closing_plan_status(steps, turn) == plan


def test_resting_status() -> None:
    assert resting_status({}) == resting_status({"pending_clarification": None}) == "idle"
    assert resting_status({"pending_clarification": {"id": "1"}}) == "awaiting_clarification"


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (ex.UnknownColumnError("x"), "invalid_request"),
        (ex.DatasetNotReadyError("x"), "dataset_not_ready"),
        (ex.NonFiniteValueError("x"), "data_load_failed"),
        (ex.DatasetFileNotFoundError("x"), "data_load_failed"),
        (ex.AnalysisTimeoutError("x"), "timeout"),
        (ex.AnalysisExecutionError("x"), "execution_failed"),
        (KeyError("x"), "execution_failed"),
    ],
)
def test_step_error_codes(error: Exception, code: str) -> None:
    assert step_error_code(error) == code


TEXT = MessageDraft(role="assistant", kind="text", content="x")


@pytest.mark.parametrize(
    "bad",
    [
        {"outcome": "answer", "messages": []},
        {"outcome": "answer", "messages": [TEXT], "error_code": "x"},
        {"outcome": "failure", "messages": [TEXT]},
        {"outcome": "cancelled", "messages": [TEXT]},
        {"outcome": "answer", "messages": [MessageDraft(role="user", kind="text", content="x")]},
    ],
)
def test_inconsistent_turn_results_are_rejected(bad: dict) -> None:
    with pytest.raises(ValidationError):
        TurnResult(**bad)


STEP = {"step_id": "s1", "purpose": "p", "request": {"operation": "describe"}}


def test_plan_structure() -> None:
    plan = PlanDraft(
        objective="o" * 500, steps=[{**STEP, "step_id": f"s{n}"} for n in range(1, 11)]
    )
    dumped = plan.model_dump(mode="json")
    assert dumped["schema_version"] == 1
    assert PlanDraft.model_validate(dumped) == plan


@pytest.mark.parametrize(
    "bad",
    [
        {"objective": ""},
        {"objective": "o" * 501},
        {"steps": []},
        {"steps": [{**STEP, "step_id": f"s{n}"} for n in range(1, 12)]},
        {"steps": [STEP, STEP]},
        {"steps": [{**STEP, "step_id": "step1"}]},
        {"steps": [{**STEP, "purpose": "p" * 201}]},
        {"steps": [{**STEP, "request": {"operation": "run_python", "code": "1"}}]},
        {"steps": [{**STEP, "sql": "select 1"}]},
        {"schema_version": 2},
        {"goal_type": "trend"},
    ],
)
def test_bad_plans_are_rejected(bad: dict) -> None:
    with pytest.raises(ValidationError):
        PlanDraft(**{"objective": "o", "steps": [STEP]} | bad)
