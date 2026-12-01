"""Offline collection regression tests. No real providers or production database."""
import csv
import io
import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.training_data import service
from app.training_data.extraction import PolicyFetcher, analyze, normalize_url, public_address
from app.training_data.models import (Base, CollectionJob as Job, CollectionQuestion as Question,
    CollectionResult as Result, CollectionRecord as Record, CollectionSnapshot as Snapshot, CollectionVersion as Version, now)
from app.training_data.queries import CollectionConfig, generate_questions
from app.training_data.router import router
from app.core.database import get_db
from app.ge.search_provider import RetrievedDocument

HTML = Path(__file__).with_name("fixtures").joinpath("geo_collection_page.html").read_bytes()
TABLES = [table for table in Base.metadata.sorted_tables if table.name.startswith("geo_collection_")]


@pytest.fixture(autouse=True)
def no_network():
    with patch("requests.get", side_effect=AssertionError("Network forbidden in tests")), \
         patch("requests.post", side_effect=AssertionError("Network forbidden in tests")), \
         patch("urllib3.HTTPSConnectionPool.urlopen", side_effect=AssertionError("Network forbidden in tests")):
        yield


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine, tables=TABLES)
    with sessionmaker(bind=engine)() as session:
        yield session
    engine.dispose()


def config(**kwargs):
    return CollectionConfig(topic="solar panels", query_count=3, **kwargs)


class FixtureProvider:
    provider_id = "fixture-search-no-live-rank"
    def __init__(self, fail=False):
        self.calls = []
        self.fail = fail
    def search(self, query, top_k, **kwargs):
        self.calls.append(query)
        assert kwargs["hydrate"] is False
        if self.fail:
            raise TimeoutError("simulated provider timeout")
        return [RetrievedDocument(rank=2, title="Synthetic ranked fixture", url="https://example.org/solar?utm_source=test#faq",
                    plain_text="", snippet="Provider snippet is not the body", retrieval_provider=self.provider_id,
                    retrieved_at=now(), provider_metadata={"fixture": True})]


def fetcher(conf=None, *, robots=b"User-agent: *\nAllow: /", headers=None, status=200):
    requests = []
    def get(url):
        requests.append(url)
        if url.endswith("/robots.txt"):
            return 200, {}, robots
        return status, headers or {"Content-Type": "text/html"}, HTML
    instance = PolicyFetcher(conf or config(), get=get, sleep=lambda _: None,
                             persist_cooldown=lambda *_: None, load_cooldown=lambda *_: 0)
    instance.requests = requests
    return instance


def run(db, conf=None, provider=None, capture=None):
    job = service.create_job(db, conf or config())
    provider = provider or FixtureProvider()
    capture = capture or fetcher()
    service.process_job(db, job.id, provider=provider, fetcher=capture, sleep=lambda _: None)
    return job, provider, capture


def test_questions_dedup_language_metadata_and_finite_pool():
    rows = list(generate_questions(config(seed_questions=["WHAT is solar?", " what is solar! ", "¿Cuánto cuesta?"])))
    assert len(rows) == 3
    assert len({row["fingerprint"] for row in rows}) == 3
    assert rows[0]["generation"]["source"] == "seed"
    assert rows[0]["generation"]["observed_search_demand"] is False
    spanish = list(generate_questions(config(language="es")))
    assert all(row["text"].startswith("¿") for row in spanish)
    with pytest.raises(ValueError, match="Only"):
        list(generate_questions(CollectionConfig(topic="solar", query_count=1000)))
    with pytest.raises(ValueError):
        CollectionConfig(topic="  ")


def test_preview_is_offline_and_budget_enforced():
    result = service.preview(config())
    assert result["generation_api_calls"] == 0
    assert result["estimated_cost_usd"] is None
    with pytest.raises(ValueError, match="budget"):
        service.preview(config(max_search_calls=1))


def test_collection_provenance_dedup_persistence_and_exports(db):
    job, provider, capture = run(db)
    assert job.status == "completed"
    assert len(provider.calls) == 3
    assert db.query(Result).count() == db.query(Record).count() == 3
    assert db.query(Snapshot).count() == 1
    assert len(capture.requests) == 2  # robots + one URL, not three page downloads
    assert service.create_job(db, config()).id == job.id
    service.process_job(db, job.id, provider=provider, fetcher=capture, sleep=lambda _: None)
    assert len(provider.calls) == 3
    version = db.query(Version).one()
    before = "".join(service.export_chunks(db, version, "jsonl"))
    records = [json.loads(line) for line in before.splitlines()]
    row = records[0]
    assert row["retrieval"]["rank"] == 2  # never renumber a provider's rank
    assert row["retrieval"]["retrieval_provider"] == provider.provider_id
    assert row["retrieval"]["collection_timestamp"]
    assert row["snapshot"]["raw_html"].startswith("<!doctype")
    assert row["snapshot"]["extracted"]["json_ld"][0]["@type"] == "Article"
    assert "Menu" not in row["snapshot"]["extracted"]["main_content"]
    assert row["analysis"]["label"]["confidence"] is None
    assert row["analysis"]["ai_citation_observed"] is False
    assert row["analysis"]["causal_rank_explanation"] is None
    assert row["analysis"]["declared_authorship"]["author_name"] == "Fixture Researcher"
    assert row["analysis"]["readability"]
    assert service.seal_version(db, job.id).id == version.id
    csv_rows = list(csv.DictReader(io.StringIO("".join(service.export_chunks(db, version, "csv")))))
    assert json.loads(csv_rows[0]["retrieval"])["rank"] == 2
    assert "".join(service.export_chunks(db, version, "jsonl")) == before
    assert version.manifest["quality"]["supervised_ground_truth_labels"] == 0
    snapshot = db.query(Snapshot).one()
    snapshot.url = "changed"
    with pytest.raises(ValueError, match="immutable"):
        db.commit()
    db.rollback()


def test_failed_calls_and_crash_dispatch_are_never_repeated(db):
    job = service.create_job(db, config())
    question = db.query(Question).order_by(Question.id).first()
    question.status = "requesting"
    question.dispatched_at = now()
    job.calls_used = 1
    db.commit()
    provider = FixtureProvider(fail=True)
    service.process_job(db, job.id, provider=provider, fetcher=fetcher(), sleep=lambda _: None)
    assert job.status == "failed"
    assert job.calls_used == 3
    assert db.get(Question, question.id).status == "uncertain"
    assert len(provider.calls) == 2
    job.status = "queued"
    db.commit()
    service.process_job(db, job.id, provider=provider, fetcher=fetcher(), sleep=lambda _: None)
    assert len(provider.calls) == 2
    assert db.query(Version).count() == 1


def test_processing_failure_resumes_after_saved_search(db):
    class BrokenFetcher:
        def capture(self, url):
            raise RuntimeError("worker terminated before snapshot commit")
    job, provider, _ = run(db, capture=BrokenFetcher())
    assert job.status == "failed"
    assert len(provider.calls) == 1
    assert db.query(Result).count() == 1
    job.status = "queued"
    db.commit()
    service.process_job(db, job.id, provider=provider, fetcher=fetcher(), sleep=lambda _: None)
    assert job.status == "completed"
    assert len(provider.calls) == 3
    assert db.query(Record).count() == 3


def test_pause_seal_resume_preserves_old_version(db):
    job = service.create_job(db, config())
    provider = FixtureProvider()
    capture = fetcher()
    original = capture.capture
    def pause(url):
        evidence = original(url)
        db.query(Job).filter_by(id=job.id).update({"status": "paused"}, synchronize_session=False)
        db.commit()
        return evidence
    capture.capture = pause
    service.process_job(db, job.id, provider=provider, fetcher=capture, sleep=lambda _: None)
    assert db.get(Job, job.id).status == "paused"
    old = service.seal_version(db, job.id)
    old_export = "".join(service.export_chunks(db, old, "jsonl"))
    assert old.manifest["record_count"] == 1
    job.status = "queued"
    db.commit()
    service.process_job(db, job.id, provider=provider, fetcher=fetcher(), sleep=lambda _: None)
    assert db.query(Version).count() == 2
    assert "".join(service.export_chunks(db, old, "jsonl")) == old_export
    assert len(provider.calls) == 3


@pytest.mark.parametrize("robots,headers,status,reason", [
    (b"User-agent: *\nDisallow: /", None, 200, "disallows"),
    (b"User-agent: *\nAllow: /", {"Content-Type": "text/html", "X-Robots-Tag": "noarchive"}, 200, "restricted"),
    (b"User-agent: *\nAllow: /", None, 429, "HTTP 429"),
    (b"User-agent: *\nAllow: /", None, 302, "HTTP 302"),
    (b"User-agent: *\nAllow: /", {"Content-Type": "application/pdf"}, 200, "not HTML"),
])
def test_capture_restrictions(robots, headers, status, reason):
    capture = fetcher(robots=robots, headers=headers, status=status)
    result = capture.capture("https://example.org/solar")
    assert result["status"] == "unavailable"
    assert reason in result["error"]
    assert result["raw_html"] is None
    assert analyze("query", result)["query_token_coverage"] is None


def test_domain_rules_and_url_identity_and_ssrf():
    capture = fetcher(config(blocked_domains=["example.org"]))
    assert "excluded" in capture.capture("https://sub.example.org/")["error"]
    assert not capture.requests
    assert normalize_url("https://EXAMPLE.org/path?a=1&utm_source=ad#top") == "https://example.org/path?a=1"
    assert normalize_url("https://example.org/path?a=1") != normalize_url("https://example.org/path?a=2")
    assert normalize_url("https://example.org/path/") != normalize_url("https://example.org/path")
    with patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("127.0.0.1", 443))]):
        with pytest.raises(ValueError, match="Private"):
            public_address("https://example.org")
    with pytest.raises(ValueError):
        public_address("http://example.org")


def client_for(db):
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[__import__("app.training_data.router", fromlist=["require_training_auth"]).require_training_auth] = lambda: None
    return TestClient(app)


def test_api_disabled_cost_gate_pagination_and_manifest(db):
    client = client_for(db)
    with patch.object(service.settings, "GEO_TRAINING_COLLECTION_ENABLED", False):
        assert client.post("/api/v1/training-data/jobs", json=config().model_dump()).status_code == 403
        assert client.post("/api/v1/training-data/preview", json=config().model_dump()).status_code == 200
    job, _, _ = run(db)
    first = client.get("/api/v1/training-data/records", params={"job_id": job.id, "limit": 2}).json()
    second = client.get("/api/v1/training-data/records", params={"job_id": job.id, "limit": 2, "offset": 2}).json()
    assert first["total"] == 3 and len(second["items"]) == 1
    assert first["items"][0]["id"] != second["items"][0]["id"]
    assert client.get("/api/v1/training-data/records", params={"job_id": job.id, "limit": 101}).status_code == 422
    assert client.get("/api/v1/training-data/records", params={"job_id": job.id, "q": "missing"}).json()["total"] == 0
    versions = client.get("/api/v1/training-data/versions", params={"job_id": job.id}).json()["items"]
    manifest = client.get(f"/api/v1/training-data/versions/{versions[0]['id']}/export?format=manifest").json()
    assert manifest["record_count"] == 3
    with patch("app.training_data.router.SessionLocal", sessionmaker(bind=db.bind)):
        response = client.get(f"/api/v1/training-data/versions/{versions[0]['id']}/export")
        assert response.status_code == 200
        assert len(response.text.splitlines()) == 3
    assert client.get("/api/v1/training-data/records/99999").status_code == 404


def test_large_question_pagination_and_no_request_before_start(db):
    large = CollectionConfig(topic="solar panels", query_count=2000, max_search_calls=2000,
                             categories=[f"application {i}" for i in range(20)])
    job = service.create_job(db, large)
    assert job.calls_used == 0
    client = client_for(db)
    result = client.get("/api/v1/training-data/questions", params={"job_id": job.id, "offset": 1900, "limit": 100}).json()
    assert result["total"] == 2000
    assert len(result["items"]) == 100


@pytest.mark.parametrize("name", ["brave", "exa", "google"])
def test_metadata_only_provider_does_not_fetch_webpages(name):
    from app.ge.brave_search_provider import BraveSearchProvider
    from app.ge.exa_search_provider import ExaSearchProvider
    from app.ge.google_search_provider import GoogleSearchProvider
    from unittest.mock import Mock
    response = Mock(status_code=200, text="fixture")
    response.json.return_value = {"web": {"results": [{"title": "T", "url": "https://example.org", "description": "S"}]},
                                  "results": [{"title": "T", "url": "https://example.org"}],
                                  "items": [{"title": "T", "link": "https://example.org", "snippet": "S"}]}
    with patch("requests.get", return_value=response) as get, patch("requests.post", return_value=response) as post, \
         patch.object(service.settings, "GOOGLE_SEARCH_API_KEY", "fixture"), patch.object(service.settings, "GOOGLE_SEARCH_ENGINE_ID", "fixture"):
        provider = {"brave": lambda: BraveSearchProvider(api_key="fixture"), "exa": lambda: ExaSearchProvider(api_key="fixture"), "google": GoogleSearchProvider}[name]()
        documents = provider.search("solar", top_k=1, hydrate=False, language="es")
        assert len(documents) == 1
        assert documents[0].rank == 1
        assert documents[0].plain_text == ""
        assert get.call_count + post.call_count == 1
        if name == "exa":
            assert post.call_args.kwargs["json"]["numResults"] == 1
        if name == "google":
            assert get.call_args.kwargs["params"]["lr"] == "lang_es"
            with patch.object(provider, "_hydrate_results", return_value=[]):
                provider.search("solar", top_k=1)
            assert "lr" not in get.call_args.kwargs["params"]  # Existing experiments retain their locale policy.


def test_api_live_gate_terms_idempotence_and_pause_resume(db):
    client = client_for(db)
    with patch.object(service.settings, "GEO_TRAINING_COLLECTION_ENABLED", True), \
         patch.object(service.settings, "EXA_API_KEY", "fixture"), \
         patch("app.training_data.router.drain_queue") as drain:
        assert client.post("/api/v1/training-data/jobs", json=config().model_dump()).status_code == 422
        payload = config(source_terms_reviewed=True).model_dump()
        first = client.post("/api/v1/training-data/jobs", json=payload)
        second = client.post("/api/v1/training-data/jobs", json=payload)
        assert first.status_code == second.status_code == 200
        assert first.json()["id"] == second.json()["id"]
        job_id = first.json()["id"]
        assert client.post(f"/api/v1/training-data/jobs/{job_id}/pause").json()["status"] == "paused"
        assert client.post(f"/api/v1/training-data/jobs/{job_id}/resume").json()["status"] == "queued"
        assert db.query(Job).count() == 1
        assert db.query(Job).one().calls_used == 0
        assert drain.call_count == 3


def test_collection_routes_require_configured_bearer_token(monkeypatch):
    from fastapi import Depends
    import app.training_data.router as router_module
    app = FastAPI()
    app.add_api_route("/protected", lambda: {"ok": True}, dependencies=[Depends(router_module.require_training_auth)])
    client = TestClient(app)
    monkeypatch.setenv("GEO_ENGINE_HANDOFF_TOKEN", "test-session-secret")
    assert client.get("/protected").status_code == 401
    assert client.get("/protected", headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert client.get("/protected", headers={"Authorization": "Bearer test-session-secret"}).json() == {"ok": True}
    monkeypatch.delenv("GEO_ENGINE_HANDOFF_TOKEN")
    assert client.get("/protected", headers={"Authorization": "Bearer test-session-secret"}).status_code == 401


def test_worker_disabled_never_opens_database():
    from app.training_data import worker
    with patch.object(worker.settings, "GEO_TRAINING_COLLECTION_ENABLED", False), patch.object(worker, "engine") as engine:
        worker.drain_queue()
        engine.connect.assert_not_called()


def test_robots_failure_and_source_rate_delay():
    denied = PolicyFetcher(config(), get=lambda _: (503, {}, b"Unavailable"), sleep=lambda _: None,
                           load_cooldown=lambda *_: 0, persist_cooldown=lambda *_: None)
    assert "denied" in denied.capture("https://example.org")["error"]
    slept = []
    def get(url):
        if url.endswith("robots.txt"):
            return 200, {}, b"User-agent: *\nCrawl-delay: 8\nAllow: /"
        return 200, {"Content-Type": "text/html"}, HTML
    with patch("app.training_data.extraction.time.monotonic", return_value=100):
        evidence = PolicyFetcher(config(), get=get, sleep=slept.append,
                                 load_cooldown=lambda *_: 0, persist_cooldown=lambda *_: None).capture("https://example.org")
    assert evidence["status"] == "extracted"
    assert slept[-1] == 8


def test_bounded_fetch_pins_public_address_and_rejects_large_responses():
    from unittest.mock import Mock
    from app.training_data.extraction import bounded_get, MAX_BYTES
    response = Mock(status=200, headers={"Content-Type": "text/html"})
    response.read1.side_effect = [b"x" * MAX_BYTES, b"x"]
    pool = Mock()
    pool.urlopen.return_value = response
    with patch("app.training_data.extraction.public_address", return_value="93.184.216.34"), \
         patch("app.training_data.extraction.urllib3.HTTPSConnectionPool", return_value=pool) as constructor:
        with pytest.raises(ValueError, match="2 MB"):
            bounded_get("https://example.org/path")
        assert constructor.call_args.args[0] == "93.184.216.34"
        assert constructor.call_args.kwargs["assert_hostname"] == "example.org"
        assert pool.urlopen.call_args.kwargs["redirect"] is False
        assert pool.urlopen.call_args.kwargs["retries"] is False
        response.close.assert_called_once()
        pool.close.assert_called_once()


def test_large_record_export_is_batched_and_version_hash_matches(db):
    import hashlib
    job, _, _ = run(db)
    snapshot = db.query(Snapshot).one()
    question = db.query(Question).first()
    template = db.query(Result).first()
    for rank in range(3, 1203):
        result = Result(job_id=job.id, question_id=question.id, rank=rank, url=template.url,
                        url_hash=template.url_hash, evidence={**template.evidence, "rank": rank})
        db.add(result)
        db.flush()
        db.add(Record(job_id=job.id, result_id=result.id, snapshot_id=snapshot.id,
                      analysis=analyze(question.text, snapshot.evidence)))
    db.commit()
    version = service.seal_version(db, job.id)
    client = client_for(db)
    page = client.get("/api/v1/training-data/records", params={"job_id": job.id, "offset": 1100, "limit": 100}).json()
    assert page["total"] == 1203 and len(page["items"]) == 100
    count = 0
    digest = hashlib.sha256()
    for chunk in service.export_chunks(db, version, "jsonl"):
        digest.update((json.loads(chunk)["record_sha256"] + "\n").encode())
        count += 1
    assert count == 1203
    assert digest.hexdigest() == version.manifest["records_sha256"]


def test_retry_after_blocks_followup_origin_request_with_injected_clock():
    clock=[100.0]; requests=[]; persisted=[]
    def get(url):
        requests.append((url,clock[0]))
        if url.endswith("robots.txt"): return 200,{},b"User-agent: *\nAllow: /"
        if url.endswith("/first"): return 429,{"Retry-After":"30"},b""
        return 200,{"Content-Type":"text/html"},HTML
    def sleep(seconds): clock[0]+=seconds
    cooldowns={}
    cfg=config(delay_seconds=1)
    f=PolicyFetcher(cfg,get=get,sleep=sleep,clock=lambda:clock[0],cooldowns=cooldowns,
                    load_cooldown=lambda *_: 0,
                    persist_cooldown=lambda origin,deadline:persisted.append((origin,deadline)))
    f.capture("https://example.org/first")
    clock[0]+=2
    f.capture("https://example.org/second")
    second=next(t for url,t in requests if url.endswith("/second"))
    assert second >= 130
    assert persisted and persisted[0][1] >= 130


def test_retry_after_http_date_and_cooldown_bound_are_deterministic():
    assert PolicyFetcher.retry_after({"Retry-After": "Thu, 01 Jan 1970 00:02:10 GMT"}, 100) == 130
    assert PolicyFetcher.retry_after({"Retry-After": "999999"}, 100) == 86500
    assert PolicyFetcher.retry_after({"Retry-After": "invalid"}, 100) is None


def test_host_canonicalization_blocks_trailing_dot_case_and_idna():
    from app.training_data.extraction import canonical_host
    assert canonical_host("EXAMPLE.ORG.")=="example.org"
    assert canonical_host("bücher.example.")==canonical_host("xn--bcher-kva.example")
    assert canonical_host("faß.example")==canonical_host("xn--fa-hia.example")
    for blocked, url in [("example.org","https://example.org./x"),("example.org","https://EXAMPLE.ORG/x"),("bücher.example","https://xn--bcher-kva.example/x")]:
        f=fetcher(config(blocked_domains=[blocked]))
        result=f.capture(url)
        assert result["status"]=="unavailable" and "excluded" in result["error"]
        assert not f.requests


def test_redirect_is_never_followed_and_external_redirect_is_checked():
    calls=[]
    def get(url):
        calls.append(url)
        return (200,{},b"User-agent: *\nAllow: /") if url.endswith("robots.txt") else (302,{"Location":"https://other.example/path"},b"")
    f=PolicyFetcher(config(allowed_domains=["example.org"]),get=get,sleep=lambda _:None,
                    load_cooldown=lambda *_:0,persist_cooldown=lambda *_:None)
    result=f.capture("https://example.org/path")
    assert "Redirect destination excluded" in result["error"]
    assert len(calls)==2


def test_redirect_to_blocked_trailing_dot_domain_is_rejected():
    calls=[]
    def get(url):
        calls.append(url)
        return (200,{},b"User-agent: *\nAllow: /") if url.endswith("robots.txt") else (302,{"Location":"https://BLOCKED.example.org./path"},b"")
    f=PolicyFetcher(config(blocked_domains=["example.org"]),get=get,sleep=lambda _:None,
                    load_cooldown=lambda *_:0,persist_cooldown=lambda *_:None)
    result=f.capture("https://allowed.example/path")
    assert "Redirect destination excluded" in result["error"]
    assert len(calls)==2


def test_naive_datetime_is_documented_utc_and_stable():
    from app.training_data.service import canonical_datetime, canonicalize_timestamps
    from datetime import datetime, timezone, timedelta
    assert canonical_datetime(datetime(2026,1,1))=="2026-01-01T00:00:00Z"
    assert canonical_datetime(datetime(2026,1,1,5,tzinfo=timezone(timedelta(hours=-5))))=="2026-01-01T10:00:00Z"
    assert canonicalize_timestamps({"generated_at": "2026-01-01T00:00:00"}) == {"generated_at": "2026-01-01T00:00:00Z"}
