"""Explicitly opt-in, disposable schema PostgreSQL tests; never use DATABASE_URL.
GEO_TEST_POSTGRES_URL must point at an isolated local test cluster.
"""
import importlib.util
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, text, inspect
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import sessionmaker

from app.training_data.models import CollectionJob as Job, CollectionRecord as Record, CollectionVersion as Version
from app.training_data.service import create_job, process_job, export_chunks
from app.training_data.worker import LOCK_ID
from test_training_data import config, FixtureProvider, fetcher

URL = os.environ.get("GEO_TEST_POSTGRES_URL")
pytestmark = pytest.mark.skipif(not URL, reason="Isolated PostgreSQL URL not supplied")


@pytest.fixture
def postgres():
    assert URL.startswith("postgresql://") and ("@127.0.0.1:" in URL or "@localhost:" in URL), "Use only an isolated local test cluster"
    schema = "geo_test_" + uuid4().hex
    engine = create_engine(URL)
    with engine.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    scoped = create_engine(URL, connect_args={"options": f"-csearch_path={schema}"})
    migration_path = Path(__file__).parents[1] / "alembic/versions/20261120_0030_geo_collection.py"
    spec = importlib.util.spec_from_file_location("geo_collection_migration", migration_path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    with scoped.begin() as connection:
        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()
    try:
        yield scoped
    finally:
        scoped.dispose()
        with engine.begin() as connection:
            connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        engine.dispose()


def test_migration_persistence_immutability_and_streaming(postgres):
    assert len(inspect(postgres).get_table_names()) == 6
    with sessionmaker(bind=postgres)() as db:
        job = create_job(db, config())
        process_job(db, job.id, provider=FixtureProvider(), fetcher=fetcher(), sleep=lambda _: None)
        assert job.status == "completed"
        version = db.query(Version).one()
        export = "".join(export_chunks(db, version, "jsonl"))
        assert len(export.splitlines()) == 3
        assert db.query(Record).count() == 3
        record_id = db.query(Record).first().id
        with pytest.raises(DBAPIError, match="immutable"):
            db.execute(text("UPDATE geo_collection_records SET analysis='{}' WHERE id=:id"), {"id": record_id})
        db.rollback()
        assert "".join(export_chunks(db, version, "jsonl")) == export
        with pytest.raises(DBAPIError, match="immutable"):
            db.execute(text("UPDATE geo_collection_questions SET text='changed'"))
        db.rollback()


def test_concurrent_duplicate_creation_and_queue_lock(postgres):
    def create():
        with sessionmaker(bind=postgres)() as db:
            return create_job(db, config()).id
    with ThreadPoolExecutor(max_workers=2) as executor:
        ids = list(executor.map(lambda _: create(), range(2)))
    assert ids[0] == ids[1]
    with postgres.connect() as one, postgres.connect() as two:
        assert one.execute(text("SELECT pg_try_advisory_lock(:key)"), {"key": LOCK_ID}).scalar() is True
        assert two.execute(text("SELECT pg_try_advisory_lock(:key)"), {"key": LOCK_ID}).scalar() is False
        one.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": LOCK_ID})
        assert two.execute(text("SELECT pg_try_advisory_lock(:key)"), {"key": LOCK_ID}).scalar() is True
        two.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": LOCK_ID})
