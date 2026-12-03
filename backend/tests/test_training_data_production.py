"""Offline tests for GEO-Bench seeds, local answers, reviews, exports and baseline."""
import json
import hashlib
from pathlib import Path
from unittest.mock import patch

import pytest
from jsonschema import validate
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.training_data import service
from app.training_data.answers import generate_answers, match_citations, quality_summary, review_candidate
from app.training_data.baseline import group_ids, load_eligible_records, train_and_evaluate
from app.training_data.models import (Base, CollectionAnswer as Answer, CollectionCandidateLabel as CandidateLabel,
    CollectionJob as Job, CollectionReviewEvent, CollectionVersion as Version)
from app.training_data.queries import CollectionConfig
from app.training_data.seeds import DATASET_VERSION, load_seeds, stratified_sample
from test_training_data import FixtureProvider, client_for, config, fetcher

TABLES = [table for table in Base.metadata.sorted_tables if table.name.startswith("geo_collection_")]


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine, tables=TABLES)
    with sessionmaker(bind=engine)() as session:
        yield session
    engine.dispose()


def test_geobench_seed_count_ids_dedup_strata_and_reproducibility():
    rows = load_seeds()
    assert len(rows) == 988
    assert len({row["query_id"] for row in rows}) == len(rows)
    assert all(row["dataset"] == DATASET_VERSION and row["provenance"]["split"] == "test" for row in rows)
    left = stratified_sample(count=20, seed=810, stratify_by="category")
    right = stratified_sample(count=20, seed=810, stratify_by="category")
    assert [item["query_id"] for item in left["items"]] == [item["query_id"] for item in right["items"]]
    assert len({item["query_id"] for item in left["items"]}) == 20
    assert all("sugg_idx_semantics" in item["provenance"] for item in left["items"])
    assert stratified_sample(count=20, seed=811)["items"] != left["items"]


def test_seeded_job_route_requires_terms_review_and_rehydrates_seed_provenance(db):
    from unittest.mock import patch
    from app.training_data import router as router_module
    sample = stratified_sample(count=3, seed=11)
    client = client_for(db)
    payload = CollectionConfig(topic="GEO Bench", query_count=3, provider="exa", top_k=5,
        max_search_calls=3, source_terms_reviewed=True, seed_ids=[row["query_id"] for row in sample["items"]],
        seed_terms_reviewed=False).model_dump()
    with patch.object(router_module.settings, "GEO_TRAINING_COLLECTION_ENABLED", True), \
         patch.object(router_module.settings, "EXA_API_KEY", "fixture"), \
         patch("app.training_data.router.drain_queue"):
        assert client.post("/api/v1/training-data/jobs", json=payload).status_code == 422
        payload["seed_terms_reviewed"] = True
        response = client.post("/api/v1/training-data/jobs", json=payload)
    assert response.status_code == 200
    questions = db.query(__import__("app.training_data.models", fromlist=["CollectionQuestion"]).CollectionQuestion).filter_by(job_id=response.json()["id"]).all()
    assert {row.generation["query_id"] for row in questions} == set(payload["seed_ids"])
    assert all(row.generation["seed_provenance"]["dataset_version"] == DATASET_VERSION for row in questions)


def test_geo_seed_metadata_survives_question_creation(db):
    seed = stratified_sample(count=1, seed=34)["items"][0]
    conf = CollectionConfig(topic="GEO-Bench seed", query_count=1, seed_questions=[seed["query"]],
        seed_metadata=[seed], seed_dataset_version=DATASET_VERSION, seed_terms_reviewed=True)
    job = service.create_job(db, conf)
    question = db.query(__import__("app.training_data.models", fromlist=["CollectionQuestion"]).CollectionQuestion).filter_by(job_id=job.id).one()
    assert question.generation["query_id"] == seed["query_id"]
    assert question.generation["seed_tags"] == seed["tags"]
    assert question.generation["seed_provenance"]["dataset_version"] == DATASET_VERSION
    assert question.generation["observed_search_demand"] is False


def _sources():
    return [{"source_id": "S1", "result_id": 11, "url": "https://a.example/one", "rank": 1, "content": "source one"},
            {"source_id": "S2", "result_id": 12, "url": "https://b.example/two", "rank": 2, "content": "source two"}]


def test_inline_markers_are_direct_evidence_and_declaration_conflicts_remain_visible():
    citations, labels = match_citations("Evidence supports this [S2].", ["S2"], _sources())
    assert labels[11][0] == "uncited" and labels[12][0] == "cited"
    assert citations[0]["match_status"] == "matched"
    _, conflict = match_citations("Evidence supports this [S2].", ["S1"], _sources())
    assert conflict[11][0] == "ambiguous"  # Model declared S1 but did not cite it inline.
    assert conflict[12] == ("cited", "explicit_answer_marker_or_exact_candidate_url")
    undeclared, direct = match_citations("Evidence supports this [S2].", [], _sources())
    assert direct[12][0] == "cited" and direct[11][0] == "uncited"
    assert undeclared[0]["match_status"] == "matched"
    _, unknown = match_citations("Evidence supports this [S9].", [], _sources())
    assert {item[0] for item in unknown.values()} == {"ambiguous"}
    _, no_source = match_citations("I cannot verify this answer.", [], _sources())
    assert {item[0] for item in no_source.values()} == {"unverified"}
    _, external_source = match_citations("See https://external.example/report.", [], _sources())
    assert {item[0] for item in external_source.values()} == {"ambiguous"}
    duplicate_url = _sources() + [{"source_id": "S3", "result_id": 13, "url": "https://a.example/one", "rank": 3}]
    citation_rows, duplicate = match_citations("See https://a.example/one.", [], duplicate_url)
    assert citation_rows[0]["match_status"] == "ambiguous"
    assert duplicate[11][0] == duplicate[13][0] == "ambiguous"


def test_unextracted_candidates_are_not_negative_labels_and_model_declarations_are_retained():
    sources = _sources()
    sources[0]["content"] = ""
    citations, labels = match_citations("Evidence supports this [S2].", ["S2"], sources)
    assert labels[11] == ("unverified", "candidate_content_unavailable_for_citation_assessment")
    assert labels[12][0] == "cited"

    declared, mismatch = match_citations("I cannot verify this answer.", ["S2"], _sources())
    assert any(row["reference_type"] == "model_declared" and row["reference_text"] == "S2"
               and row["match_status"] == "unverified" for row in declared)
    assert mismatch[12][0] == "ambiguous"


def test_stored_answer_reassessment_uses_inline_evidence_without_mutating_labels():
    from app.training_data.reassessment import PARSER_VERSION, reassess_answer

    result = reassess_answer("Supported by [S2].", _sources())
    assert result[12]["automatic_label"] == "cited"
    assert result[11]["automatic_label"] == "uncited"
    assert result[12]["parser_version"] == PARSER_VERSION
    assert result[12]["citation_evidence"][0]["reference_text"] == "S2"


class FakeAnswerer:
    engine = "fixture-answer-engine"
    model_version = "mock-1"
    def generate(self, *, prompt, configuration):
        assert "S2" in prompt
        return {"answer": "Compare the evidence [S2].", "citations": ["S2"]}


class FailingAnswerer(FakeAnswerer):
    def generate(self, *, prompt, configuration):
        raise TimeoutError("fixture interruption")


def _collected_job(db):
    job = service.create_job(db, CollectionConfig(topic="solar panels", query_count=1,
        seed_questions=["How should I compare solar panels?"], max_search_calls=1))
    service.process_job(db, job.id, provider=FixtureProvider(), fetcher=fetcher(), sleep=lambda _: None)
    return job


def test_answer_generation_candidate_labels_review_append_only_and_version_export(db):
    job = _collected_job(db)
    generated = generate_answers(db, job.id, provider=FakeAnswerer(), configuration={"seed": 73, "prompt_version": "test-prompt"})
    assert generated == {"created": 1, "skipped": 0, "failed": 0, "answer_contexts": 1}, db.query(Answer).one().error
    answer = db.query(Answer).one()
    label = db.query(CandidateLabel).one()
    assert answer.engine == "fixture-answer-engine" and answer.answer_sha256
    assert answer.source_context[0]["content_sha256"] == hashlib.sha256(
        answer.source_context[0]["content"].encode("utf-8")).hexdigest()
    assert label.automatic_label == "cited"
    first_version = db.query(Version).order_by(Version.created_at.desc()).first()
    old_export = "".join(service.export_chunks(db, first_version, "research-jsonl"))
    # The first sealed version predates answer generation and remains empty/unchanged.
    assert old_export == ""
    service.seal_version(db, job.id)
    research_version = db.query(Version).filter(Version.id != first_version.id).order_by(Version.created_at.desc()).first()
    auto_export = "".join(service.export_chunks(db, research_version, "research-jsonl"))
    auto_record = json.loads(auto_export.splitlines()[0])
    schema_path = Path(__file__).resolve().parents[2] / "schemas" / "geo-training-data" / "v1" / "citation_pair.schema.json"
    validate(auto_record, json.loads(schema_path.read_text(encoding="utf-8")))
    assert auto_record["label"]["automatic"] == "cited"
    assert auto_record["label"]["source"] == "automatic_unreviewed"
    review_candidate(db, label.id, reviewer_id="reviewer-test", label="uncited", note="The answer marker does not identify this page.")
    service.seal_version(db, job.id)
    reviewed_version = db.query(Version).order_by(Version.created_at.desc()).first()
    reviewed = json.loads("".join(service.export_chunks(db, reviewed_version, "research-jsonl")).splitlines()[0])
    assert reviewed["label"]["automatic"] == "cited"
    assert reviewed["label"]["effective"] == "uncited"
    assert reviewed["label"]["source"] == "human_review"
    assert reviewed["label"]["review"]["reviewer_id"] == "reviewer-test"
    assert auto_export == "".join(service.export_chunks(db, research_version, "research-jsonl"))
    with pytest.raises(ValueError, match="immutable"):
        db.query(CollectionReviewEvent).one().label = "cited"
        db.flush()
    db.rollback()
    assert quality_summary(db, job.id)["automatic_human_disagreements"] == 1


def test_failed_local_answer_is_not_replayed_until_explicit_retry(db):
    job = _collected_job(db)
    first = generate_answers(db, job.id, provider=FailingAnswerer())
    assert first["failed"] == 1
    failed = db.query(Answer).one()
    assert failed.status == "failed" and failed.attempt_number == 1
    second = generate_answers(db, job.id, provider=FakeAnswerer())
    assert second["created"] == 1
    rows = db.query(Answer).order_by(Answer.attempt_number).all()
    assert [(row.status, row.attempt_number) for row in rows] == [("failed", 1), ("complete", 2)]


def test_synthetic_baseline_uses_disjoint_query_domain_groups_and_marks_fixture_only():
    path = Path(__file__).with_name("fixtures") / "citation_pairs_synthetic.jsonl"
    records = load_eligible_records(path, allow_synthetic=True)
    assert len(records) == 60
    groups = group_ids(records)
    train, validation, test = __import__("app.training_data.baseline", fromlist=["split_by_query_domain"]).split_by_query_domain(records, seed=2027)
    assert not (set(groups[i] for i in train) & set(groups[i] for i in validation))
    assert not (set(groups[i] for i in train) & set(groups[i] for i in test))
    result = train_and_evaluate(records, seed=2027)
    assert result["dataset_kind"] == "synthetic_fixture"
    assert result["counts"]["test"] == len(test)
    assert "logistic_regression" in result["metrics"]
    assert "search_rank" in result["metrics"] and "keyword_overlap" in result["metrics"]
