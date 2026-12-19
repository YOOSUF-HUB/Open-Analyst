"""
The conversation migration: upgrade with existing data, guarded downgrade and
drift detection.  Each test gets its own temporary database on the test server.
"""

import os
import re
import subprocess
import sys
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest
from sqlalchemy import Engine, create_engine, make_url, text
from sqlalchemy.orm import Session

from app.models import AnalysisRecord, Conversation, ToolInvocation
from tests import conversation_factories as make

pytestmark = pytest.mark.postgres

BACKEND_DIR = Path(__file__).resolve().parents[2]
PREVIOUS, HEAD = "c3d4e5f60781", "d5e6f7a8b9c0"


@dataclass
class MigrationDb:
    engine: Engine
    alembic: Callable[..., subprocess.CompletedProcess]

    def run(self, *args: str) -> str:
        done = self.alembic(*args)
        assert done.returncode == 0, done.stderr[-3000:]
        return done.stdout + done.stderr

    def all(self, sql: str, **params) -> list:
        with self.engine.connect() as conn:
            return conn.execute(text(sql), params).all()

    def execute(self, *statements: str) -> None:
        with self.engine.begin() as conn:
            for statement in statements:
                conn.execute(text(statement))

    @property
    def revision(self) -> str:
        return self.all("SELECT version_num FROM alembic_version")[0][0]

    def snapshot(self) -> dict[str, list]:
        """Every row of every table."""
        tables = self.all(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'"
        )
        return {
            name: sorted(str(r[0]) for r in self.all(f'SELECT to_jsonb(t) FROM "{name}" t'))
            for (name,) in tables
        }


@pytest.fixture
def mdb(pg_url: str) -> Iterator[MigrationDb]:
    name = f"oa_migration_{uuid.uuid4().hex[:12]}"
    admin = create_engine(pg_url, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{name}"'))
    url = make_url(pg_url).set(database=name)
    rendered = url.render_as_string(hide_password=False)

    def alembic(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-m", "alembic", *args],
            cwd=BACKEND_DIR,
            env={**os.environ, "DATABASE_URL": rendered},
            capture_output=True,
            text=True,
        )

    engine = create_engine(url)
    try:
        yield MigrationDb(engine, alembic)
    finally:
        engine.dispose()
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE "{name}" WITH (FORCE)'))
        admin.dispose()


def _seed_old_schema(mdb: MigrationDb) -> None:
    """A dataset and two analyses, written as Phase 2 code writes them."""
    dataset_id = uuid.uuid4()
    with mdb.engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO datasets (id, original_filename, storage_filename, file_type,"
                " file_size, storage_path, status)"
                " VALUES (:d, 'f.csv', 'f.csv', 'csv', 1, 'f.csv', 'PROFILED')"
            ),
            {"d": dataset_id},
        )
        for status, result in (("completed", '{"rows": [1, 2]}'), ("failed", None)):
            conn.execute(
                text(
                    "INSERT INTO analysis_records (id, dataset_id, operation, parameters,"
                    " result, status) VALUES (:i, :d, 'describe', '{\"k\": \"é\"}',"
                    " CAST(:r AS jsonb), :s)"
                ),
                {"i": uuid.uuid4(), "d": dataset_id, "r": result, "s": status},
            )


def _add_conversation(mdb: MigrationDb) -> make.Thread:
    with Session(mdb.engine) as db:
        return make.add_thread(db, mdb.all("SELECT id FROM datasets")[0][0])


def _old_records(mdb: MigrationDb) -> list:
    return mdb.all(
        "SELECT id, dataset_id, operation, parameters, result, status, error_message,"
        " created_at, completed_at, updated_at FROM analysis_records ORDER BY id"
    )


def _documented_conversion() -> list[str]:
    """The operator's SQL, exactly as printed in design §9.1 (if docs exist)."""
    path = BACKEND_DIR.parents[1] / "docs" / "PHASE_03_M3_1_DESIGN.md"
    block = re.search(r"```sql\n\s+BEGIN;(.*?)COMMIT;", path.read_text(), re.S)
    assert block, "design §9.1 no longer contains the conversion SQL"
    sql = re.sub(r"--.*", "", block[1])
    return [s.strip() for s in sql.split(";") if s.strip()]


def test_upgrade_keeps_existing_records_as_manual(mdb: MigrationDb) -> None:
    mdb.run("upgrade", PREVIOUS)
    _seed_old_schema(mdb)
    before = _old_records(mdb)
    mdb.run("upgrade", "head")
    assert mdb.revision == HEAD
    assert _old_records(mdb) == before
    assert mdb.all("SELECT DISTINCT origin, conversation_id FROM analysis_records") == [
        ("manual", None)
    ]


def test_old_code_still_inserts_into_the_new_schema(mdb: MigrationDb) -> None:
    mdb.run("upgrade", "head")
    _seed_old_schema(mdb)  # does not mention origin
    assert mdb.all("SELECT DISTINCT origin FROM analysis_records") == [("manual",)]


def test_downgrade_is_refused_with_data_and_changes_nothing(mdb: MigrationDb) -> None:
    mdb.run("upgrade", "head")
    _seed_old_schema(mdb)
    _add_conversation(mdb)
    before = mdb.snapshot()
    refused = mdb.alembic("downgrade", "-1")
    assert refused.returncode != 0
    assert (
        "Downgrade refused: 1 conversation(s) and 1 assistant analysis record(s) exist."
        in refused.stderr
    )
    assert "section 9.1" in refused.stderr
    assert mdb.snapshot() == before
    assert mdb.revision == HEAD


def test_generated_sql_script_is_guarded_too(mdb: MigrationDb) -> None:
    mdb.run("upgrade", "head")
    _seed_old_schema(mdb)
    _add_conversation(mdb)
    before = mdb.snapshot()
    script = mdb.alembic("downgrade", f"{HEAD}:{PREVIOUS}", "--sql").stdout
    assert "DROP TABLE conversations" in script
    raw = mdb.engine.raw_connection()
    try:
        with pytest.raises(Exception, match="Downgrade refused"):
            raw.cursor().execute(script)
    finally:
        raw.rollback()
        raw.close()
    assert mdb.snapshot() == before


def test_empty_downgrade_keeps_manual_records_and_can_be_repeated(mdb: MigrationDb) -> None:
    mdb.run("upgrade", PREVIOUS)
    _seed_old_schema(mdb)
    before = mdb.snapshot()
    mdb.run("upgrade", "head")
    output = mdb.run("downgrade", "-1")
    assert "llm_usage_daily" not in output  # no usage rows, no warning
    assert mdb.snapshot() == before  # same tables, columns and rows
    mdb.run("upgrade", "head")
    assert len(_old_records(mdb)) == 2


def test_downgrade_warns_about_usage_rows(mdb: MigrationDb) -> None:
    mdb.run("upgrade", "head")
    with Session(mdb.engine) as db:
        db.add_all([make.usage(), make.usage(scope="guest", scope_id=uuid.uuid4())])
        db.commit()
    output = mdb.run("downgrade", "-1")
    assert "WARN" in output
    assert "Dropping llm_usage_daily with 2 row(s)" in output
    assert mdb.revision == PREVIOUS


def test_documented_conversion_then_downgrade_keeps_every_record(mdb: MigrationDb) -> None:
    mdb.run("upgrade", "head")
    _seed_old_schema(mdb)
    _add_conversation(mdb)
    ids = mdb.all("SELECT id FROM analysis_records ORDER BY id")
    assert len(ids) == 3
    unlink, convert, delete = _documented_conversion()

    # Without clearing the links first, the conversion fails and changes nothing.
    before = mdb.snapshot()
    with pytest.raises(Exception, match="fk_invocations_record"):
        mdb.execute(convert, delete)
    assert mdb.snapshot() == before

    mdb.execute(unlink, convert, delete)
    mdb.run("downgrade", "-1")
    assert mdb.all("SELECT id FROM analysis_records ORDER BY id") == ids


def test_deleting_conversations_allows_the_downgrade(mdb: MigrationDb) -> None:
    mdb.run("upgrade", "head")
    _seed_old_schema(mdb)
    manual = mdb.all("SELECT id FROM analysis_records ORDER BY id")
    _add_conversation(mdb)
    mdb.execute("DELETE FROM conversations")
    mdb.run("downgrade", "-1")
    assert mdb.all("SELECT id FROM analysis_records ORDER BY id") == manual


def test_upgrade_gives_up_instead_of_queueing_behind_a_lock(mdb: MigrationDb) -> None:
    mdb.run("upgrade", PREVIOUS)
    with mdb.engine.begin() as blocker:
        blocker.execute(text("LOCK TABLE analysis_records IN ACCESS SHARE MODE"))
        blocked = mdb.alembic("upgrade", "head")
    assert blocked.returncode != 0
    assert "lock timeout" in blocked.stderr
    assert mdb.revision == PREVIOUS
    mdb.run("upgrade", "head")  # the retry succeeds


_INVOCATIONS = "ALTER TABLE tool_invocations "


def test_alembic_check_is_clean_and_still_detects_drift(mdb: MigrationDb) -> None:
    mdb.run("upgrade", "head")
    assert "No new upgrade operations detected" in mdb.run("check")
    for change, undo in [
        (
            "ALTER TABLE conversations ADD COLUMN extra integer",
            "ALTER TABLE conversations DROP COLUMN extra",
        ),
        (
            "ALTER TABLE conversations ALTER COLUMN title TYPE varchar(50)",
            "ALTER TABLE conversations ALTER COLUMN title TYPE varchar(200)",
        ),
        (
            _INVOCATIONS + "DROP CONSTRAINT fk_invocations_record, "
            "ADD CONSTRAINT fk_invocations_record FOREIGN KEY (analysis_record_id) "
            "REFERENCES analysis_records (id) ON DELETE SET NULL",
            _INVOCATIONS + "DROP CONSTRAINT fk_invocations_record, "
            "ADD CONSTRAINT fk_invocations_record "
            "FOREIGN KEY (analysis_record_id, conversation_id) "
            "REFERENCES analysis_records (id, conversation_id) "
            "ON DELETE SET NULL (analysis_record_id)",
        ),
        (_INVOCATIONS + "DROP CONSTRAINT fk_invocations_plan", None),
    ]:
        mdb.execute(change)
        drifted = mdb.alembic("check")
        assert drifted.returncode != 0, change
        assert "New upgrade operations detected" in drifted.stdout + drifted.stderr, change
        if undo:
            mdb.execute(undo)
            mdb.run("check")


def test_checks_match_the_models(mdb: MigrationDb) -> None:
    """`alembic check` does not compare CHECK constraints, so do it here."""
    mdb.run("upgrade", "head")
    migrated = {
        (table, name): definition
        for table, name, definition in mdb.all(
            "SELECT conrelid::regclass::text, conname, pg_get_constraintdef(oid)"
            " FROM pg_constraint WHERE contype = 'c' AND connamespace = 'public'::regnamespace"
        )
    }
    with mdb.engine.begin() as conn:
        conn.execute(text("CREATE SCHEMA from_models"))
        conn.execute(text("SET LOCAL search_path TO from_models"))
        Conversation.metadata.create_all(conn, checkfirst=False)
        built = {
            (table, name): definition
            for table, name, definition in conn.execute(
                text(
                    "SELECT conrelid::regclass::text, conname, pg_get_constraintdef(oid)"
                    " FROM pg_constraint"
                    " WHERE contype = 'c' AND connamespace = 'from_models'::regnamespace"
                )
            )
        }
    assert migrated == built
    assert len(built) > 20
    assert {AnalysisRecord.__tablename__, ToolInvocation.__tablename__} <= {t for t, _ in built}
