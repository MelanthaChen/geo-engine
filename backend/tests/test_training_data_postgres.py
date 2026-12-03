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
from unittest.mock import patch
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import sessionmaker

from app.training_data.models import CollectionJob as Job, CollectionRecord as Record, CollectionVersion as Version
from app.training_data import service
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
    cooldown_path = Path(__file__).parents[1] / "alembic/versions/20261201_0031_geo_origin_cooldowns.py"
    cooldown_spec = importlib.util.spec_from_file_location("geo_origin_cooldown_migration", cooldown_path)
    cooldown_migration = importlib.util.module_from_spec(cooldown_spec)
    cooldown_spec.loader.exec_module(cooldown_migration)
    with scoped.begin() as connection:
        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()
            cooldown_migration.upgrade()
            research_path = Path(__file__).parents[1] / "alembic/versions/20261203_0033_geo_answer_citation_review.py"
            research_spec = importlib.util.spec_from_file_location("geo_answer_citation_review", research_path)
            research_migration = importlib.util.module_from_spec(research_spec)
            research_spec.loader.exec_module(research_migration)
            research_migration.upgrade()
    try:
        yield scoped
    finally:
        scoped.dispose()
        with engine.begin() as connection:
            connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        engine.dispose()


def test_migration_persistence_immutability_and_streaming(postgres):
    assert len(inspect(postgres).get_table_names()) == 11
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


def test_completed_job_reseals_after_crash_and_timezone_exports_match(postgres):
    from app.training_data.models import CollectionQuestion as Question
    from app.training_data.queries import CollectionConfig
    from app.training_data import service
    with sessionmaker(bind=postgres)() as db:
        job=create_job(db, config())
        process_job(db, job.id, provider=FixtureProvider(), fetcher=fetcher(), sleep=lambda _:None)
        version=db.query(Version).filter_by(job_id=job.id).one()
        from app.training_data.service import iter_records, seal_version
        from app.teacher_pipeline.provenance import canonical_json, provenance_hash
        before_records = [canonical_json(row) for row in iter_records(db, job.id, version.max_record_id)]
        manifest_copy = {key: value for key, value in version.manifest.items() if key != "manifest_sha256"}
        assert version.manifest["manifest_sha256"] == provenance_hash(manifest_copy)
        fingerprint = version.fingerprint
        original="".join(export_chunks(db,version,"jsonl"))
        db.execute(text("SET TIME ZONE 'UTC'")); db.expire_all()
        utc_version=db.get(Version,version.id)
        utc="".join(export_chunks(db,utc_version,"jsonl"))
        utc_records = [canonical_json(row) for row in iter_records(db, job.id, version.max_record_id)]
        assert seal_version(db, job.id).fingerprint == fingerprint
        db.execute(text("SET TIME ZONE 'America/New_York'")); db.expire_all()
        ny_version=db.get(Version,version.id)
        ny="".join(export_chunks(db,ny_version,"jsonl"))
        ny_records = [canonical_json(row) for row in iter_records(db, job.id, version.max_record_id)]
        assert utc==ny==original and utc_records==ny_records==before_records
        assert ny_version.manifest["manifest_sha256"] == version.manifest["manifest_sha256"]
        job.status="running"; db.commit()
        with pytest.raises(SystemExit):
            with patch("app.training_data.service.seal_version",side_effect=SystemExit):
                service.process_job(db,job.id,provider=FixtureProvider(),fetcher=fetcher(),sleep=lambda _:None)
        assert db.get(Job,job.id).status=="completed"
        # Delete is prohibited by the immutable evidence trigger; simulate the
        # precise crash window on a separate completed job before first seal.
        other=create_job(db, CollectionConfig(topic="crash seal",query_count=1,max_search_calls=1))
        db.query(Question).filter_by(job_id=other.id).update({"status":"failed"})
        other.status="completed"; db.commit()
        with patch("app.training_data.service.seal_version",side_effect=SystemExit):
            try: service.process_job(db,other.id,provider=FixtureProvider(),fetcher=fetcher(),sleep=lambda _:None)
            except SystemExit: pass
        with patch("app.training_data.service.seal_version",wraps=service.seal_version) as seal:
            service.process_job(db,other.id,provider=FixtureProvider(),fetcher=fetcher(),sleep=lambda _:None)
            seal.assert_called_once()
        assert db.query(Version).filter_by(job_id=other.id).count()==1


def test_origin_cooldown_and_robots_delay_survive_fetcher_restart(postgres):
    from app.training_data.extraction import PolicyFetcher
    clock = [100.0]
    requests = []
    def sleep(seconds):
        clock[0] += seconds
    with patch("app.core.database.SessionLocal", sessionmaker(bind=postgres)):
        def limited_get(url):
            requests.append((url, clock[0]))
            if url.endswith("robots.txt"):
                return 200, {}, b"User-agent: *\nAllow: /"
            return 429, {"Retry-After": "30"}, b""
        first = PolicyFetcher(config(delay_seconds=1), get=limited_get, sleep=sleep, clock=lambda: clock[0])
        first.capture("https://example.org/limited")
        with postgres.connect() as connection:
            persisted = connection.execute(text(
                "SELECT cooldown_until FROM geo_collection_origin_state WHERE origin='https://example.org:443'"
            )).scalar_one()
        assert persisted.timestamp() >= 130
        clock[0] += 2

        def success_get(url):
            requests.append((url, clock[0]))
            if url.endswith("robots.txt"):
                return 200, {}, b"User-agent: *\nAllow: /\nCrawl-delay: 30"
            return 200, {"Content-Type": "text/html"}, b"<html><body><main><p>Research page</p></main></body></html>"
        second = PolicyFetcher(config(delay_seconds=1), get=success_get, sleep=sleep, clock=lambda: clock[0])
        assert second.capture("https://example.org/after-restart")["status"] == "extracted"
        page_time = next(at for url, at in requests if url.endswith("/after-restart"))
        assert page_time >= 130
        # A third process begins after the webpage request. The robots crawl-delay
        # has been persisted as the next allowed request time.
        clock[0] += 2
        third = PolicyFetcher(config(delay_seconds=1), get=success_get, sleep=sleep, clock=lambda: clock[0])
        third.capture("https://example.org/third")
        third_robots_time = [at for url, at in requests if url.endswith("robots.txt")][-1]
        assert third_robots_time >= page_time + 30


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


def test_experiment_provenance_migration_is_additive_and_outreach_independent():
    """The new head changes only GEO Engine's existing experiments table."""
    engine = create_engine(URL)
    schema = "geo_migration_" + uuid4().hex
    with engine.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    scoped = create_engine(URL, connect_args={"options": f"-csearch_path={schema}"})
    try:
        with scoped.begin() as connection:
            connection.execute(text("CREATE TABLE experiments (id integer PRIMARY KEY, name varchar NOT NULL)"))
            migration_path = Path(__file__).parents[1] / "alembic/versions/20261202_0032_experiment_provenance_identity.py"
            spec = importlib.util.spec_from_file_location("geo_experiment_provenance_migration", migration_path)
            migration = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(migration)
            with Operations.context(MigrationContext.configure(connection)):
                migration.upgrade()
                migration.upgrade()
            columns = {row["name"] for row in inspect(connection).get_columns("experiments")}
            assert {"experiment_uid", "deployment_environment", "database_identity", "query_set_sha256",
                    "evaluator_version", "provenance_captured_at"} <= columns
            assert set(inspect(connection).get_table_names()) == {"experiments"}
            assert any(item["name"] == "uq_experiments_experiment_uid" and item["unique"]
                       for item in inspect(connection).get_indexes("experiments"))
    finally:
        scoped.dispose()
        with engine.begin() as connection:
            connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        engine.dispose()


def test_answer_labels_reviews_and_research_exports_are_immutable(postgres):
    from app.training_data.answers import generate_answers, review_candidate
    from app.training_data.models import CollectionAnswer, CollectionCandidateLabel, CollectionReviewEvent
    class Answerer:
        engine = "fixture-answer"
        model_version = "fixture-1"
        def generate(self, *, prompt, configuration):
            return {"answer": "The page explains the topic [S2].", "citations": ["S2"]}
    with sessionmaker(bind=postgres)() as db:
        job = create_job(db, config())
        process_job(db, job.id, provider=FixtureProvider(), fetcher=fetcher(), sleep=lambda _: None)
        result = generate_answers(db, job.id, provider=Answerer())
        assert result["created"] == 3
        answer = db.query(CollectionAnswer).filter_by(job_id=job.id, status="complete").first()
        label = db.query(CollectionCandidateLabel).filter_by(answer_id=answer.id).one()
        review_candidate(db, label.id, reviewer_id="postgres-reviewer", label="ambiguous", note="Marker needs checking")
        version = service.seal_version(db, job.id)
        original = "".join(export_chunks(db, version, "research-jsonl"))
        with pytest.raises(DBAPIError, match="immutable"):
            db.execute(text("UPDATE geo_collection_answers SET answer_text='tampered' WHERE id=:id"), {"id": answer.id})
        db.rollback()
        with pytest.raises(DBAPIError, match="immutable"):
            db.execute(text("UPDATE geo_collection_review_events SET label='cited' WHERE candidate_label_id=:id"), {"id": label.id})
        db.rollback()
        assert "".join(export_chunks(db, version, "research-jsonl")) == original
        assert version.manifest["research_dataset"]["candidate_pair_count"] == 3
