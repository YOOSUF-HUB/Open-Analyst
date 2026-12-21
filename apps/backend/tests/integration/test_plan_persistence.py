"""Plans, steps and the provenance of assistant analyses (SQLite)."""

import uuid

import pytest
from pydantic import TypeAdapter
from sqlalchemy.exc import OperationalError

from app.models import AnalysisPlanRecord, AnalysisRecord, ToolInvocation
from app.schemas.analysis import AnalysisRequest
from app.services.analysis import records
from app.services.analysis.exceptions import AnalysisTimeoutError
from app.services.conversation import plans
from app.services.conversation.errors import (
    ContentTooLargeError,
    InvalidTransitionError,
    PlanNotFoundError,
    ProvenanceError,
    TurnCancelRequestedError,
    TurnNotActiveError,
)
from app.services.conversation.plans import AnalysisProvenance, PlanIssue
from app.services.storage.local import LocalStorage
from tests.conversation_helpers import (
    DESCRIBE,
    OWNER,
    SETTINGS,
    SORT,
    STRANGER,
    cancel,
    expire_lease,
    finalise,
    new_conversation,
    open_work,
    plan_draft,
    provenance,
    recover,
    rows,
    save_plan,
    start,
    upload,
)

REQUEST = TypeAdapter(AnalysisRequest)


@pytest.fixture
def db(db_session):
    return db_session


@pytest.fixture
def dataset_id(client) -> uuid.UUID:
    return upload(client)


@pytest.fixture
def turn(db, dataset_id):
    return start(db, new_conversation(db, dataset_id))


@pytest.fixture
def submit(db, dataset_id, tmp_upload_dir):
    def run(provenance: AnalysisProvenance, request: dict = DESCRIBE, dataset=None):
        return records.submit_analysis(
            db,
            dataset or dataset_id,
            REQUEST.validate_python(request),
            storage=LocalStorage(tmp_upload_dir),
            settings=SETTINGS,
            provenance=provenance,
        )

    return run


def step_rows(db, turn) -> list[ToolInvocation]:
    return sorted(rows(db, ToolInvocation, turn.conversation_id), key=lambda s: s.step_no)


def test_plan_round_trip(db, turn) -> None:
    saved = save_plan(db, turn)
    assert (saved.status, saved.turn_id) == ("validated", turn.turn_id)
    assert [(s.step_no, s.tool_name, s.arguments, s.status) for s in saved.steps] == [
        (1, "analysis.describe", DESCRIBE, "pending"),
        (2, "analysis.sort", SORT, "pending"),
    ]
    assert saved.plan["steps"][1]["request"] == SORT
    assert plans.get_plan(db, OWNER, saved.id) == saved
    assert plans.list_plans(db, OWNER, turn.conversation_id, limit=5, offset=0) == [saved]
    with pytest.raises(PlanNotFoundError):
        plans.get_plan(db, STRANGER, saved.id)
    with pytest.raises(InvalidTransitionError, match="already has a plan"):
        save_plan(db, turn)


def test_rejected_plan_keeps_its_issues_and_has_no_steps(db, turn) -> None:
    issue = PlanIssue(step_id="s1", code="unknown_column", message="No such column.")
    saved = plans.save_rejected_plan(db, turn, plan_draft(), [issue], prompt_version="v1")
    assert (saved.status, saved.steps) == ("rejected", [])
    assert saved.validation_issues == [issue.model_dump()]
    finalise(db, turn)
    assert plans.get_plan(db, OWNER, saved.id).status == "rejected"


def test_plan_size_limit(db, turn) -> None:
    value = "é" * 1_000
    condition = {"column": "region", "operator": "eq", "value": value}
    big = {"operation": "filter", "conditions": [condition] * 20}
    with pytest.raises(ContentTooLargeError):
        save_plan(db, turn, *[big] * 10)
    assert rows(db, AnalysisPlanRecord, turn.conversation_id) == []


def test_step_runs_and_is_linked(db, turn, submit, dataset_id) -> None:
    plan = save_plan(db, turn)
    result = submit(provenance(turn, plan))
    assert result.status == "completed" and result.result is not None
    (record,) = rows(db, AnalysisRecord, turn.conversation_id)
    assert (record.origin, record.dataset_id, record.parameters) == (
        "assistant",
        dataset_id,
        DESCRIBE,
    )
    first, second = step_rows(db, turn)
    assert (first.status, first.analysis_record_id) == ("completed", record.id)
    assert first.duration_ms >= 0 and first.started_at <= first.finished_at
    assert second.status == "pending"
    assert plans.get_plan(db, OWNER, plan.id).status == "executing"
    submit(provenance(turn, plan, 2), SORT)
    assert finalise(db, turn).steps_completed == 2
    assert plans.get_plan(db, OWNER, plan.id).status == "completed"


def test_manual_analysis_is_unaffected(client, db, dataset_id) -> None:
    body = {"operation": "describe"}
    response = client.post(f"/api/v1/datasets/{dataset_id}/analyses", json=body)
    assert response.status_code == 201
    row = db.get(AnalysisRecord, uuid.UUID(response.json()["record_id"]))
    assert (row.origin, row.conversation_id, row.status) == ("manual", None, "completed")
    body = response.json()
    assert (body["origin"], body["conversation_id"]) == ("manual", None)


def test_step_must_match_turn_plan_and_dataset(client, db, turn, submit, dataset_id) -> None:
    plan = save_plan(db, turn)
    other_turn = start(db, new_conversation(db, dataset_id))
    other_plan = save_plan(db, other_turn)
    with pytest.raises(ProvenanceError, match="differs"):
        submit(provenance(turn, plan), SORT)
    with pytest.raises(ProvenanceError, match="does not belong"):
        submit(AnalysisProvenance(turn, other_plan.steps[0].id))
    with pytest.raises(ProvenanceError, match="dataset"):
        submit(provenance(turn, plan), dataset=upload(client))
    assert rows(db, AnalysisRecord, turn.conversation_id) == []
    assert step_rows(db, turn)[0].status == "pending"
    submit(provenance(turn, plan))
    with pytest.raises(InvalidTransitionError):  # a step runs once
        submit(provenance(turn, plan))


def test_failed_analysis_fails_its_step(db, turn, submit, monkeypatch) -> None:
    plan = save_plan(db, turn)

    def slow(*_args, **_kw):
        raise AnalysisTimeoutError("Took too long.")

    monkeypatch.setattr(records, "execute_analysis", slow)
    with pytest.raises(records.AnalysisFailedError):
        submit(provenance(turn, plan))
    (record,) = rows(db, AnalysisRecord, turn.conversation_id)
    assert (record.status, record.error_message) == ("failed", "Took too long.")
    step = step_rows(db, turn)[0]
    assert (step.status, step.error_code, step.error_message) == (
        "failed",
        "timeout",
        "Took too long.",
    )
    assert step.analysis_record_id == record.id


def test_step_refused_before_it_starts(db, turn, submit) -> None:
    plan = save_plan(db, turn, {"operation": "describe", "columns": ["nope"]})
    with pytest.raises(Exception, match="nope"):
        submit(provenance(turn, plan), {"operation": "describe", "columns": ["nope"]})
    assert step_rows(db, turn)[0].status == "pending"  # for the caller to decide
    plans.fail_step(db, provenance(turn, plan), code="invalid_request", message="No column.")
    step = step_rows(db, turn)[0]
    assert (step.status, step.error_code, step.started_at) == ("failed", "invalid_request", None)
    with pytest.raises(InvalidTransitionError):
        plans.fail_step(db, provenance(turn, plan), code="x", message="x")


def test_busy_server_leaves_the_step_pending(db, turn, submit) -> None:
    plan = save_plan(db, turn)
    slots = records.get_analysis_slots(SETTINGS)
    with slots.acquire(), slots.acquire(), pytest.raises(records.AnalysisCapacityError):
        submit(provenance(turn, plan))
    assert submit(provenance(turn, plan)).status == "completed"  # can be retried


def test_no_step_starts_after_a_cancel(db, turn, submit) -> None:
    plan = save_plan(db, turn)
    done = submit(provenance(turn, plan))
    cancel(db, turn)
    with pytest.raises(TurnCancelRequestedError):
        submit(provenance(turn, plan, 2), SORT)
    view = finalise(db, turn)
    assert (view.status, view.steps_completed, view.steps_total) == ("cancelled", 1, 2)
    assert [s.status for s in step_rows(db, turn)] == ["completed", "cancelled"]
    assert plans.get_plan(db, OWNER, plan.id).status == "partially_completed"
    from app.services.conversation.messages import list_messages

    notice = list_messages(db, OWNER, turn.conversation_id).messages[-1]
    assert notice.content == "Cancelled — 1 of 2 steps had completed."
    assert notice.payload["analysis_record_ids"] == [str(done.record_id)]


@pytest.mark.parametrize("ending", ["recover", "delete_record", "cancel"])
def test_turn_changes_while_the_step_runs(db, turn, submit, monkeypatch, ending) -> None:
    plan = save_plan(db, turn)
    real = records.execute_analysis

    def meanwhile(*args, **kw):
        assert not db.in_transaction()  # nothing is open while DuckDB runs
        if ending == "recover":
            expire_lease(db, turn)
            assert recover(db, turn.conversation_id)
        elif ending == "delete_record":
            records.delete_analysis(db, rows(db, AnalysisRecord, turn.conversation_id)[0].id)
        else:
            cancel(db, turn)
        db.rollback()
        return real(*args, **kw)

    monkeypatch.setattr(records, "execute_analysis", meanwhile)
    if ending == "recover":
        with pytest.raises(TurnNotActiveError):
            submit(provenance(turn, plan))
        (record,) = rows(db, AnalysisRecord, turn.conversation_id)
        assert (record.status, record.result) == ("failed", None)  # the late result is dropped
        assert open_work(db, turn.conversation_id) == 0
    elif ending == "delete_record":
        with pytest.raises(records.AnalysisRecordGoneError):
            submit(provenance(turn, plan))
        step = step_rows(db, turn)[0]
        assert (step.status, step.error_code, step.analysis_record_id) == (
            "failed",
            "record_deleted",
            None,
        )
    else:  # a running step finishes and its result is kept (Q20)
        assert submit(provenance(turn, plan)).status == "completed"


def test_deleting_a_record_keeps_the_invocation(db, turn, submit) -> None:
    plan = save_plan(db, turn)
    record_id = submit(provenance(turn, plan)).record_id
    records.delete_analysis(db, record_id)
    step = step_rows(db, turn)[0]
    assert (step.status, step.analysis_record_id, step.arguments) == ("completed", None, DESCRIBE)
    with pytest.raises(records.AnalysisNotFoundError):
        records.delete_analysis(db, record_id)


@pytest.mark.parametrize("failures", [1, 2])
def test_saving_the_result_fails(db, turn, submit, monkeypatch, failures) -> None:
    """Once: the step is recorded as failed.  Twice: it stays open until the turn
    ends, even though the turn itself never becomes stale."""
    plan = save_plan(db, turn)
    real, calls = records.finish_step, []

    def flaky(*args, **kw):
        calls.append(1)
        if len(calls) <= failures:
            raise OperationalError("UPDATE", {}, Exception("connection lost"))
        return real(*args, **kw)

    monkeypatch.setattr(records, "finish_step", flaky)
    with pytest.raises(records.AnalysisFailedError):
        submit(provenance(turn, plan))
    (record,) = rows(db, AnalysisRecord, turn.conversation_id)
    step = step_rows(db, turn)[0]
    expected = "failed" if failures == 1 else "running"
    assert record.status == step.status == expected  # always the same as each other
    if failures == 1:
        assert step.error_code == "persistence_failed"
    finalise(db, turn)
    assert open_work(db, turn.conversation_id) == 0
