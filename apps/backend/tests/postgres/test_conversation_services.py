"""The conversation service tests of tests/integration, run again on PostgreSQL:
real row locks, JSONB, timestamptz and composite foreign keys."""

from collections.abc import Iterator

import pytest
from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

from tests.integration.test_conversation_store import *  # noqa: F403
from tests.integration.test_llm_audit import *  # noqa: F403
from tests.integration.test_plan_persistence import *  # noqa: F403
from tests.integration.test_turn_lifecycle import *  # noqa: F403

pytestmark = pytest.mark.postgres


# These replace the SQLite fixtures that the imported tests use.


@pytest.fixture
def db_engine(pg_engine: Engine) -> Engine:
    return pg_engine


@pytest.fixture
def db_session(pg_sessionmaker: sessionmaker[Session]) -> Iterator[Session]:
    with pg_sessionmaker() as session:
        yield session


@pytest.fixture
def tmp_upload_dir(upload_dir):
    return upload_dir


@pytest.fixture
def client(pg_client):
    return pg_client


def test_no_imported_test_hides_another() -> None:
    from tests.integration import (
        test_conversation_store,
        test_llm_audit,
        test_plan_persistence,
        test_turn_lifecycle,
    )

    modules = (
        test_conversation_store,
        test_llm_audit,
        test_plan_persistence,
        test_turn_lifecycle,
    )
    names = [n for m in modules for n in vars(m) if n.startswith("test_")]
    assert len(names) == len(set(names)) > 40
