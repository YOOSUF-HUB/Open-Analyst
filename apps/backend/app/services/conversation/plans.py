"""
Plans and their tool invocations, and the link to analysis records.

M3.3 checks a plan's structure only.  Whether its columns and types fit the
dataset is checked by the plan validator (M4) and again by ``submit_analysis``
before every step.

A step's record and invocation always change together: :func:`begin_step` and
:func:`finish_step` run in the transactions of ``records.submit_analysis``.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.analysis import AnalysisOrigin, AnalysisRecord, AnalysisStatus
from app.models.conversation import (
    AnalysisPlanRecord,
    Conversation,
    ConversationTurn,
    InvocationStatus,
    PlanStatus,
    ToolInvocation,
    TurnStatus,
)
from app.schemas.analysis import AnalysisRequest
from app.services.analysis.exceptions import (
    AnalysisTimeoutError,
    DatasetFileNotFoundError,
    DatasetLoadError,
    DatasetNotReadyError,
    QueryBuilderError,
    UnsupportedDatasetFormatError,
)
from app.services.conversation.content import check_json, check_text
from app.services.conversation.errors import (
    InvalidTransitionError,
    PlanNotFoundError,
    ProvenanceError,
    TurnCancelRequestedError,
)
from app.services.conversation.locking import (
    TurnRef,
    db_now,
    lock_running_turn,
    require_conversation,
    transaction,
)
from app.services.conversation.views import PlanView
from app.services.ownership import OwnerContext, can_access_dataset, owned_by

MAX_PLAN_BYTES = 131_072
MAX_PLAN_STEPS = 10
MAX_PLAN_ISSUES = 50
MAX_ERROR_MESSAGE_CHARS = 1_000

OPEN_INVOCATION_STATUSES = (InvocationStatus.PENDING, InvocationStatus.RUNNING)


class _Strict(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class PlanStepDraft(_Strict):
    step_id: str = Field(pattern=r"^s[1-9][0-9]?$")
    purpose: str = Field(min_length=1, max_length=200)
    request: AnalysisRequest


class PlanDraft(_Strict):
    """The smallest plan that can be stored; M4 adds goal type and assumptions."""

    schema_version: Literal[1] = 1
    objective: str = Field(min_length=1, max_length=500)
    steps: list[PlanStepDraft] = Field(min_length=1, max_length=MAX_PLAN_STEPS)

    @model_validator(mode="after")
    def _unique_steps(self) -> Self:
        if len({s.step_id for s in self.steps}) != len(self.steps):
            raise ValueError("Step ids must be unique.")
        return self


class PlanIssue(_Strict):
    step_id: str | None = Field(default=None, max_length=20)
    code: str = Field(min_length=1, max_length=40)
    message: str = Field(min_length=1, max_length=300)


@dataclass(frozen=True)
class AnalysisProvenance:
    """The plan step that an analysis is run for."""

    turn: TurnRef
    invocation_id: uuid.UUID


# ---------------------------------------------------------------------------
# Plans
# ---------------------------------------------------------------------------


def save_plan(db: Session, turn: TurnRef, draft: PlanDraft, *, prompt_version: str) -> PlanView:
    """Store a validated plan with one pending invocation per step."""
    document = _document(draft)
    with transaction(db):
        _, turn_row = lock_running_turn(db, turn)
        plan = _insert_plan(db, turn, draft, document, PlanStatus.VALIDATED, prompt_version)
        steps = [
            ToolInvocation(
                id=uuid.uuid4(),
                conversation_id=turn.conversation_id,
                plan_id=plan.id,
                step_no=number,
                step_id=step["step_id"],
                tool_name=f"analysis.{step['request']['operation']}",
                arguments=step["request"],
            )
            for number, step in enumerate(document["steps"], start=1)
        ]
        db.add_all(steps)
        turn_row.steps_total = len(steps)
        db.flush()
        return PlanView.of(plan, steps)


def save_rejected_plan(
    db: Session,
    turn: TurnRef,
    draft: PlanDraft,
    issues: Sequence[PlanIssue],
    *,
    prompt_version: str,
) -> PlanView:
    """Store a plan that failed validation, for audit.  It has no invocations."""
    document = _document(draft)
    if not 1 <= len(issues) <= MAX_PLAN_ISSUES:
        raise ValueError(f"A rejected plan needs 1 to {MAX_PLAN_ISSUES} issues.")
    issue_list = [issue.model_dump() for issue in issues]
    check_json(issue_list, MAX_PLAN_BYTES, "list of plan issues")
    with transaction(db):
        lock_running_turn(db, turn)
        plan = _insert_plan(db, turn, draft, document, PlanStatus.REJECTED, prompt_version)
        plan.validation_issues = issue_list
        db.flush()
        return PlanView.of(plan, [])


def _document(draft: PlanDraft) -> dict:
    document = draft.model_dump(mode="json")
    check_json(document, MAX_PLAN_BYTES, "analysis plan")
    return document


def _insert_plan(
    db: Session, turn: TurnRef, draft: PlanDraft, document: dict, status: str, prompt_version: str
) -> AnalysisPlanRecord:
    if db.scalar(select(AnalysisPlanRecord.id).where(AnalysisPlanRecord.turn_id == turn.turn_id)):
        raise InvalidTransitionError("The turn already has a plan.")
    plan = AnalysisPlanRecord(
        id=uuid.uuid4(),
        conversation_id=turn.conversation_id,
        turn_id=turn.turn_id,
        objective=draft.objective,
        plan=document,
        status=status,
        prompt_version=prompt_version,
    )
    db.add(plan)
    db.flush()
    return plan


def get_plan(db: Session, owner: OwnerContext, plan_id: uuid.UUID) -> PlanView:
    with transaction(db):
        row = db.execute(
            select(AnalysisPlanRecord, Conversation.dataset_id)
            .join(Conversation, Conversation.id == AnalysisPlanRecord.conversation_id)
            .where(AnalysisPlanRecord.id == plan_id, owned_by(owner))
        ).first()
        if row is None or not can_access_dataset(owner, row.dataset_id):
            raise PlanNotFoundError(plan_id)
        return _views(db, [row[0]])[0]


def list_plans(
    db: Session, owner: OwnerContext, conversation_id: uuid.UUID, *, limit: int, offset: int
) -> list[PlanView]:
    """Newest first."""
    with transaction(db):
        require_conversation(db, owner, conversation_id)
        plans = db.scalars(
            select(AnalysisPlanRecord)
            .where(AnalysisPlanRecord.conversation_id == conversation_id)
            .order_by(AnalysisPlanRecord.created_at.desc(), AnalysisPlanRecord.id.desc())
            .limit(limit)
            .offset(offset)
        ).all()
        return _views(db, plans)


def _views(db: Session, plans: Sequence[AnalysisPlanRecord]) -> list[PlanView]:
    steps: dict[uuid.UUID, list[ToolInvocation]] = {p.id: [] for p in plans}
    for row in db.scalars(
        select(ToolInvocation)
        .where(ToolInvocation.plan_id.in_(steps))
        .order_by(ToolInvocation.step_no)
    ):
        steps[row.plan_id].append(row)
    return [PlanView.of(p, steps[p.id]) for p in plans]


# ---------------------------------------------------------------------------
# Steps
# ---------------------------------------------------------------------------


def begin_step(
    db: Session,
    provenance: AnalysisProvenance,
    *,
    record_id: uuid.UUID,
    dataset_id: uuid.UUID,
    arguments: dict,
    created_at: datetime,
) -> None:
    """Create the running analysis record and link it, in one transaction."""
    with transaction(db):
        conversation, turn = lock_running_turn(db, provenance.turn)
        if turn.cancel_requested_at is not None:
            raise TurnCancelRequestedError(turn.id)
        if conversation.dataset_id != dataset_id:
            raise ProvenanceError("The dataset is not the conversation's dataset.")
        plan, step = _lock_step(db, provenance)
        _require_pending(step)
        if step.arguments != arguments:
            raise ProvenanceError("The request differs from the planned step.")
        db.add(
            AnalysisRecord(
                id=record_id,
                dataset_id=dataset_id,
                origin=AnalysisOrigin.ASSISTANT,
                conversation_id=conversation.id,
                operation=arguments["operation"],
                parameters=arguments,
                status=AnalysisStatus.RUNNING,
                created_at=created_at,
            )
        )
        db.flush()
        step.status = InvocationStatus.RUNNING
        step.started_at = db_now(db)
        step.analysis_record_id = record_id
        plan.status = PlanStatus.EXECUTING


def finish_step(
    db: Session,
    provenance: AnalysisProvenance,
    turn: ConversationTurn,
    *,
    error: tuple[str, str] | None,
) -> None:
    """Close the running invocation inside the transaction that closes its record.

    The caller holds the turn and the record.  ``error`` is (code, message).
    """
    _, step = _lock_step(db, provenance)
    if step.status != InvocationStatus.RUNNING:
        raise InvalidTransitionError(f"A {step.status} step cannot be finished.")
    _close_step(db, turn, step, error)


def fail_step(db: Session, provenance: AnalysisProvenance, *, code: str, message: str) -> None:
    """Fail a step that never started, such as one refused by validation."""
    check_text(message)
    with transaction(db):
        _, turn = lock_running_turn(db, provenance.turn)
        _, step = _lock_step(db, provenance)
        _require_pending(step)
        _close_step(db, turn, step, (code, message))


def _lock_step(
    db: Session, provenance: AnalysisProvenance
) -> tuple[AnalysisPlanRecord, ToolInvocation]:
    """Levels 5 and 6: the step and its plan, which must be the turn's own."""
    plan = _lock_plan(db, provenance.turn.turn_id)
    step = plan and db.scalar(
        select(ToolInvocation)
        .where(ToolInvocation.id == provenance.invocation_id, ToolInvocation.plan_id == plan.id)
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    )
    if not plan or not step:
        raise ProvenanceError("The step does not belong to this turn's plan.")
    return plan, step


def _lock_plan(db: Session, turn_id: uuid.UUID) -> AnalysisPlanRecord | None:
    return db.scalar(
        select(AnalysisPlanRecord)
        .where(AnalysisPlanRecord.turn_id == turn_id)
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    )


def _require_pending(step: ToolInvocation) -> None:
    if step.status != InvocationStatus.PENDING:
        raise InvalidTransitionError(f"A {step.status} step cannot be started or refused.")


def _close_step(
    db: Session, turn: ConversationTurn, step: ToolInvocation, error: tuple[str, str] | None
) -> None:
    now = db_now(db)
    step.status = InvocationStatus.FAILED if error else InvocationStatus.COMPLETED
    if error:
        step.error_code, step.error_message = error[0], error[1][:MAX_ERROR_MESSAGE_CHARS]
    step.finished_at = now
    if step.started_at is not None:
        step.duration_ms = max(int((now - step.started_at).total_seconds() * 1000), 0)
    db.flush()
    turn.steps_completed = db.scalar(
        select(func.count())
        .select_from(ToolInvocation)
        .where(
            ToolInvocation.plan_id == step.plan_id,
            ToolInvocation.status == InvocationStatus.COMPLETED,
        )
    )


def step_error_code(exc: BaseException) -> str:
    """The invocation error code for an analysis failure (PHASE_03 §9.4)."""
    if isinstance(exc, QueryBuilderError):
        return "invalid_request"
    if isinstance(exc, DatasetNotReadyError):
        return "dataset_not_ready"
    if isinstance(exc, DatasetLoadError | DatasetFileNotFoundError | UnsupportedDatasetFormatError):
        return "data_load_failed"
    if isinstance(exc, AnalysisTimeoutError):
        return "timeout"
    return "execution_failed"


# ---------------------------------------------------------------------------
# Closing a turn's open work (used when a turn is finalised or recovered)
# ---------------------------------------------------------------------------


def completed_record_ids(db: Session, turn_id: uuid.UUID) -> list[uuid.UUID]:
    """Records of the turn's completed steps, except records deleted since."""
    return list(
        db.scalars(
            select(ToolInvocation.analysis_record_id)
            .join(AnalysisPlanRecord, AnalysisPlanRecord.id == ToolInvocation.plan_id)
            .where(
                AnalysisPlanRecord.turn_id == turn_id,
                ToolInvocation.status == InvocationStatus.COMPLETED,
                ToolInvocation.analysis_record_id.is_not(None),
            )
            .order_by(ToolInvocation.step_no)
        )
    )


def closing_plan_status(step_statuses: Sequence[str], turn_status: str) -> str:
    """The final plan status that follows from its closed steps."""
    completed = step_statuses.count(InvocationStatus.COMPLETED)
    if completed and completed == len(step_statuses):
        return PlanStatus.COMPLETED
    if completed:
        return PlanStatus.PARTIALLY_COMPLETED
    return PlanStatus.CANCELLED if turn_status == TurnStatus.CANCELLED else PlanStatus.FAILED


def close_open_work(
    db: Session, turn: ConversationTurn, *, turn_status: str, error_code: str, now: datetime
) -> None:
    """Levels 4-6: leave no record, step or plan of this turn open.

    Only one turn can be active, so every running assistant record of the
    conversation belongs to it.
    """
    message = (
        "The request was cancelled."
        if turn_status == TurnStatus.CANCELLED
        else "The request ended before this step finished."
    )
    for record in db.scalars(
        select(AnalysisRecord)
        .where(
            AnalysisRecord.conversation_id == turn.conversation_id,
            AnalysisRecord.status.in_((AnalysisStatus.PENDING, AnalysisStatus.RUNNING)),
        )
        .order_by(AnalysisRecord.id)
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    ):
        record.status = AnalysisStatus.FAILED
        record.error_message = message
    db.flush()

    plan = _lock_plan(db, turn.id)
    if plan is None or plan.status == PlanStatus.REJECTED:
        return
    steps = db.scalars(
        select(ToolInvocation)
        .where(ToolInvocation.plan_id == plan.id)
        .order_by(ToolInvocation.step_no)
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    ).all()
    for step in steps:
        if step.status in OPEN_INVOCATION_STATUSES:
            cancelled = turn_status == TurnStatus.CANCELLED
            step.status = InvocationStatus.CANCELLED if cancelled else InvocationStatus.FAILED
            step.error_code = None if cancelled else error_code
            step.error_message = None if cancelled else message
            step.finished_at = now
    plan.status = closing_plan_status([s.status for s in steps], turn_status)
    db.flush()
