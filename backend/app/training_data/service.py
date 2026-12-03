"""Database checkpoints for bounded collection. No model training or answer citations."""
import csv
import hashlib
import io
import json
import re
import time
from dataclasses import asdict

from sqlalchemy import func
from sqlalchemy.exc import IntegrityError

from app.core.config import settings
from app.ge.brave_search_provider import BraveSearchProvider
from app.ge.wikimedia_search_provider import WikimediaSearchProvider
from app.ge.exa_search_provider import ExaSearchProvider
from app.ge.google_search_provider import GoogleSearchProvider
from app.ge.search_provider_factory import build_search_provider
from app.teacher_pipeline.provenance import canonical_json, provenance_hash
from app.training_data.extraction import PolicyFetcher, analyze, normalize_url
from app.training_data.models import (CollectionJob as Job, CollectionQuestion as Question,
    CollectionResult as Result, CollectionSnapshot as Snapshot, CollectionRecord as Record,
    CollectionVersion as Version, CollectionAnswer as Answer, CollectionCandidateLabel as CandidateLabel,
    CollectionReviewEvent as ReviewEvent, now, uid)
from app.training_data.queries import CollectionConfig, generate_questions, POLICY, normalized_question

SCHEMA = {
    "schema_version": "geo-observations-v1",
    "fields": {"source_mode": "observational_web or fixture", "record_id": "integer", "dataset_id": "collection UUID", "query": "text and generation metadata",
        "retrieval": "original provider result: rank, URL, title, snippet, timestamp, parameters",
        "snapshot": "immutable raw HTML, extracted content, source policy and hashes; may be unavailable",
        "analysis": "observed feature proxies; unreviewed label with null confidence",
        "processed_at": "UTC timestamp", "record_sha256": "SHA256 of canonical record excluding this field"},
    "csv": "Nested values are JSON strings. Spreadsheet formula prefixes are escaped with an apostrophe.",
    "manifest_hash_policy": "manifest_sha256 is SHA-256 of canonical manifest JSON with its own field omitted.",
    "label_policy": "Search ranks are observations, not AI citations, causal effects or ground-truth GEO labels.",
}


def provider_options():
    return [
        {"id": "exa", "configured": bool(settings.EXA_API_KEY), "top_k_limit": min(10, settings.EXA_SEARCH_RESULT_COUNT), "language_policy": "Query text language; Exa auto search has no enforced locale here"},
        {"id": "brave", "configured": bool(settings.BRAVE_SEARCH_API_KEY), "top_k_limit": min(10, settings.BRAVE_SEARCH_RESULT_COUNT), "language_policy": "search_lang; country US"},
        {"id": "wikimedia", "configured": True, "top_k_limit": 5, "language_policy": "Wikipedia language edition selected by query language; public Action API"},
        {"id": "google", "configured": bool(settings.GOOGLE_SEARCH_API_KEY and settings.GOOGLE_SEARCH_ENGINE_ID), "top_k_limit": 10, "language_policy": "lr=lang_<language>; configured search engine scope"},
    ]


def retrieval_parameters(config):
    if config.provider == "brave":
        return {"count": min(20, settings.BRAVE_SEARCH_RESULT_COUNT), "country": "US",
                "search_lang": config.language, "requested_count": min(20, settings.BRAVE_SEARCH_RESULT_COUNT),
                "retained_top_k": config.top_k}
    if config.provider == "wikimedia":
        return {"action": "query", "list": "search", "srnamespace": 0,
                "srlimit": config.top_k, "language": config.language,
                "retained_top_k": config.top_k}
    if config.provider == "exa":
        return {"numResults": config.top_k, "type": "auto", "language_filter": None}
    return {"num": config.top_k, "lr": f"lang_{config.language}", "search_engine_id": settings.GOOGLE_SEARCH_ENGINE_ID}


def preview(config):
    examples = []
    count = 0
    for row in generate_questions(config):
        count += 1
        if len(examples) < 10:
            examples.append(row)
    option = next(item for item in provider_options() if item["id"] == config.provider)
    if config.top_k > option["top_k_limit"]:
        raise ValueError(f"Configured provider supports at most {option['top_k_limit']} results")
    if count > config.max_search_calls:
        raise ValueError("Search call budget is smaller than the requested question count")
    return {"questions": count, "examples": examples, "search_calls_upper_bound": count,
        "webpages_upper_bound": count * config.top_k, "generation_api_calls": 0,
        "estimated_cost_usd": None, "cost_note": "No generation API cost. Search price depends on your provider plan; review its terms and quota. No price is assumed.",
        "provider": option, "enabled": settings.GEO_TRAINING_COLLECTION_ENABLED, "policy": POLICY}


def create_job(db, config):
    preview(config)
    fingerprint = provenance_hash({"config": config.model_dump(), "policy": POLICY})
    existing = db.query(Job).filter_by(fingerprint=fingerprint).first()
    if existing:
        return existing
    job = Job(id=uid(), fingerprint=fingerprint, config=config.model_dump(), status="queued")
    try:
        db.add(job)
        db.flush()
        batch = []
        generated_at = now().isoformat()
        for row in generate_questions(config):
            batch.append({"job_id": job.id, **row, "generation": {**row["generation"], "generated_at": generated_at}, "status": "pending"})
            if len(batch) == 200:
                db.bulk_insert_mappings(Question, batch)
                batch = []
        if batch:
            db.bulk_insert_mappings(Question, batch)
        db.commit()
    except IntegrityError:
        db.rollback()
        existing = db.query(Job).filter_by(fingerprint=fingerprint).first()
        if existing:
            return existing
        raise
    return job


def search_provider(name):
    if name == settings.SEARCH_PROVIDER:
        return build_search_provider()
    return {"exa": ExaSearchProvider, "brave": BraveSearchProvider,
            "wikimedia": WikimediaSearchProvider,
            "google": lambda: GoogleSearchProvider(require_api_credentials=True)}[name]()


def provider_error_summary(exc):
    # Preserve actionable provider failure categories without echoing URLs,
    # credentials, request headers or Google response body previews.
    message = str(exc).lower()
    if "rate limit" in message or "429" in message:
        category = "provider rate limit (HTTP 429)"
    elif "authentication" in message or "401" in message or "403" in message:
        category = "provider authentication/access failure"
    elif "timeout" in message or "timed out" in message or "timeout" in type(exc).__name__.lower():
        category = "provider timeout"
    elif "not configured" in message:
        category = "provider not configured"
    elif "no web results" in message or "zero search results" in message:
        category = "provider returned no results"
    elif "json" in message:
        category = "invalid provider JSON response"
    else:
        status = re.search(r"http(?: status)?\s+(\d{3})", message)
        category = f"provider HTTP {status.group(1)}" if status else f"provider failure ({type(exc).__name__})"
    return f"Search failed: {category}; dispatched call will not be replayed."


def process_job(db, job_id, *, provider, fetcher, sleep=time.sleep):
    """Called only under the queue's global database lock. Inject fixtures in tests.

    Dispatch is committed before network IO. A crash after dispatch cannot be
    distinguished from a billable call; requesting rows become uncertain and
    are NEVER dispatched again, even on explicit safe retry.
    """
    job = db.get(Job, job_id)
    if job.status not in {"queued", "running", "completed"}:
        return
    if job.status == "completed":
        if not db.query(Version).filter_by(job_id=job_id).first(): seal_version(db, job_id)
        return
    config = CollectionConfig(**job.config)
    db.query(Question).filter_by(job_id=job_id, status="requesting").update({
        "status": "uncertain", "error": "Interrupted after dispatch; provider outcome unknown. Not replayed."})
    job.status, job.error, job.updated_at = "running", None, now()
    db.commit()
    processed_after = 0
    try:
        while True:
            db.refresh(job)
            if job.status != "running":
                return
            # Finish committed results before issuing another paid search.
            pending = (db.query(Result).outerjoin(Record, Record.result_id == Result.id)
                       .filter(Result.job_id == job_id, Result.id > processed_after, Record.id.is_(None)).order_by(Result.id).first())
            if pending:
                snapshot = db.query(Snapshot).filter_by(job_id=job_id, url_hash=pending.url_hash).first()
                if snapshot is None:
                    evidence = fetcher.capture(pending.url)
                    snapshot = Snapshot(id=uid(), job_id=job_id, url_hash=pending.url_hash, url=pending.url,
                                        evidence=evidence, content_hash=provenance_hash(evidence))
                    db.add(snapshot)
                    db.flush()
                question = db.get(Question, pending.question_id)
                db.add(Record(job_id=job_id, result_id=pending.id, snapshot_id=snapshot.id,
                              analysis=analyze(question.text, snapshot.evidence)))
                job.updated_at = now()
                db.commit()
                processed_after = pending.id
                continue
            question = db.query(Question).filter_by(job_id=job_id, status="pending").order_by(Question.id).first()
            if question is None:
                break
            if job.calls_used >= config.max_search_calls:
                raise ValueError("Call budget exhausted; remaining questions were not dispatched")
            claimed = db.query(Question).filter(Question.id == question.id, Question.status == "pending").update(
                {"status": "requesting", "dispatched_at": now()}, synchronize_session=False)
            if not claimed:
                db.rollback()
                continue
            reserved = db.query(Job).filter(Job.id == job_id, Job.status == "running",
                Job.calls_used < config.max_search_calls).update(
                    {"calls_used": Job.calls_used + 1, "updated_at": now()}, synchronize_session=False)
            if not reserved:
                db.rollback()
                db.refresh(job)
                if job.status != "running":
                    return
                raise ValueError("Call budget exhausted")
            db.commit()
            sleep(config.delay_seconds)
            try:
                documents = provider.search(question.text, top_k=config.top_k, hydrate=False, language=config.language)
                collected_at = now()
                ranks = set()
                rows = []
                for document in documents[:config.top_k]:
                    if document.rank < 1 or document.rank in ranks:
                        raise ValueError("Provider returned invalid or duplicate ranks")
                    ranks.add(document.rank)
                    try:
                        url = normalize_url(document.url)
                    except ValueError:
                        # Preserve the result and its rank; capture will record a policy failure.
                        url = document.url
                    raw = asdict(document)
                    raw["retrieved_at"] = document.retrieved_at.isoformat() if document.retrieved_at else None
                    raw.update(collection_timestamp=collected_at.isoformat(),
                        retrieval_provider=getattr(provider, "provider_id", config.provider),
                        evidence_type="search_result_order", ai_citation_observed=False,
                        request={"query": question.text, "top_k": config.top_k, "language": config.language,
                                 "provider": config.provider, "hydrate": False,
                                 "parameters": retrieval_parameters(config),
                                 "context": next(option for option in provider_options() if option["id"] == config.provider)})
                    rows.append(Result(job_id=job_id, question_id=question.id, rank=document.rank, url=url,
                                       url_hash=provenance_hash({"url": url}), evidence=raw))
                db.add_all(rows)
                question.status, question.collected_at = "collected", collected_at
                db.commit()
            except Exception as exc:
                db.rollback()
                question = db.get(Question, question.id)
                question.status = "failed"
                question.error = provider_error_summary(exc)
                job.error = question.error
                db.commit()
        db.refresh(job)
        if job.status != "running":
            return
        failures = db.query(Question).filter(Question.job_id == job_id, Question.status.in_(["failed", "uncertain"])).count()
        job.status = "failed" if failures else "completed"
        job.updated_at = now()
        if failures:
            job.error = f"{failures} failed/uncertain searches. Safe retry never repeats dispatched calls."
        db.commit()
        seal_version(db, job_id)
    except Exception as exc:
        db.rollback()
        job = db.get(Job, job_id)
        if job.status == "completed":
            raise
        if job.status != "paused":
            job.status = "failed"
        job.error = f"Processing interrupted ({type(exc).__name__}); safe retry resumes committed checkpoints."
        job.updated_at = now()
        db.commit()


def overview(db):
    count = lambda model: db.query(func.count(model.id)).scalar()
    return {"questions": count(Question), "search_results": count(Result),
        "unique_webpages": db.query(func.count(func.distinct(Result.url_hash))).scalar(),
        "processed_records": count(Record), "dataset_versions": count(Version),
        "failed_jobs": db.query(Job).filter_by(status="failed").count(),
        "pending_jobs": db.query(Job).filter(Job.status.in_(["queued", "running", "paused"])).count()}


def serialize_job(db, job):
    counts = dict(db.query(Question.status, func.count(Question.id)).filter_by(job_id=job.id).group_by(Question.status).all())
    processed = db.query(Record).filter_by(job_id=job.id).count()
    results = db.query(Result).filter_by(job_id=job.id).count()
    return {"id": job.id, "status": job.status, "config": job.config, "calls_used": job.calls_used,
            "error": job.error, "created_at": job.created_at, "updated_at": job.updated_at,
            "question_counts": counts, "processed_records": processed, "search_results": results}


def canonical_datetime(value):
    from datetime import datetime, timezone
    if value is None: return None
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return value
    if value.tzinfo is None: value=value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def canonicalize_timestamps(value, key=None):
    if isinstance(value, dict):
        return {name: canonicalize_timestamps(item, name) for name, item in value.items()}
    if isinstance(value, list):
        return [canonicalize_timestamps(item) for item in value]
    if key and (key.endswith("_at") or key.endswith("_timestamp")):
        return canonical_datetime(value)
    return value


def record_payload(db, record):
    result = db.get(Result, record.result_id)
    question = db.get(Question, result.question_id)
    snapshot = db.get(Snapshot, record.snapshot_id)
    payload = {"schema_version": SCHEMA["schema_version"],
        "source_mode": "fixture" if (result.evidence.get("provider_metadata") or {}).get("fixture") else "observational_web", "record_id": record.id, "dataset_id": record.job_id,
        "query": {"id": question.id, "text": question.text,
                  "generation": canonicalize_timestamps(question.generation)},
        "retrieval": canonicalize_timestamps({"id": result.id, **result.evidence, "normalized_url": result.url}),
        "snapshot": canonicalize_timestamps({"id": snapshot.id, "evidence_sha256": snapshot.content_hash, **snapshot.evidence}),
        "analysis": record.analysis, "processed_at": canonical_datetime(record.created_at)}
    payload["record_sha256"] = provenance_hash(payload)
    return payload


def iter_records(db, job_id, max_id):
    after = 0
    while True:
        # Keyset pagination, bounded ORM identity map; never materialize the dataset.
        rows = db.query(Record).filter(Record.job_id == job_id, Record.id > after, Record.id <= max_id).order_by(Record.id).limit(50).all()
        if not rows:
            return
        for row in rows:
            yield record_payload(db, row)
        after = rows[-1].id


def iter_research_records(db, job_id, answer_ids, max_review_id, dataset_version=None):
    if not answer_ids:
        return
    answers = (db.query(Answer).filter(Answer.job_id == job_id, Answer.id.in_(answer_ids), Answer.status == "complete")
               .order_by(Answer.created_at, Answer.id).all())
    for answer in answers:
        question = db.get(Question, answer.question_id)
        labels = db.query(CandidateLabel).filter_by(answer_id=answer.id).order_by(CandidateLabel.result_id).all()
        for label in labels:
            result = db.get(Result, label.result_id)
            record = db.query(Record).filter_by(result_id=result.id).one_or_none()
            snapshot = db.get(Snapshot, record.snapshot_id) if record else None
            extracted_content = ((snapshot.evidence.get("extracted") or {}).get("main_content") if snapshot else None)
            extracted_content_hash = hashlib.sha256((extracted_content or "").encode("utf-8")).hexdigest() if snapshot else None
            query_id = (question.generation or {}).get("query_id") or "q_" + hashlib.sha256(normalized_question(question.text).encode()).hexdigest()[:24]
            reviews = (db.query(ReviewEvent).filter(ReviewEvent.candidate_label_id == label.id,
                ReviewEvent.id <= max_review_id).order_by(ReviewEvent.id.desc()).first()) if max_review_id else None
            payload = {
                "schema_version": "geo-citation-pair-v1",
                "dataset_id": job_id,
                "dataset_version": dataset_version,
                "query": {"query_id": query_id, "text": question.text,
                    "category": (question.generation or {}).get("category"),
                    "intent": (question.generation or {}).get("intent"),
                    "tags": (question.generation or {}).get("seed_tags", []),
                    "provenance": (question.generation or {}).get("seed_provenance")},
                "answer": {"engine": answer.engine, "model_version": answer.model_version,
                    "text": answer.answer_text, "citations": answer.citations,
                    "generated_at": canonical_datetime(answer.generated_at),
                    "prompt_version": answer.prompt_version, "configuration": answer.configuration,
                    "prompt_sha256": answer.prompt_sha256, "answer_sha256": answer.answer_sha256,
                    "source_context_sha256": answer.source_context_sha256},
                "candidate": {"result_id": result.id, "url": result.url,
                    "domain": result.evidence.get("domain") or _domain(result.url),
                    "original_rank": result.rank, "title": result.evidence.get("title"),
                    "retrieval_provider": result.evidence.get("retrieval_provider"),
                    "provider_metadata": result.evidence.get("provider_metadata"),
                    "source_license": (result.evidence.get("provider_metadata") or {}).get("license"),
                    "attribution_url": (result.evidence.get("provider_metadata") or {}).get("attribution_url"),
                    "retrieval_parameters": (result.evidence.get("request") or {}).get("parameters"),
                    "retrieved_at": canonical_datetime(result.evidence.get("retrieved_at")),
                    "snapshot_id": snapshot.id if snapshot else None,
                    "content_sha256": extracted_content_hash,
                    "snapshot_evidence_sha256": snapshot.content_hash if snapshot else None,
                    "content": extracted_content,
                    "geo_features": record.analysis if record else None},
                "label": {"automatic": label.automatic_label,
                    "effective": reviews.label if reviews else label.automatic_label,
                    "source": "human_review" if reviews else "automatic_unreviewed",
                    "attribution_status": label.attribution_status,
                    "review": {"reviewer_id": reviews.reviewer_id, "label": reviews.label,
                        "note": reviews.note, "evidence": reviews.evidence,
                        "reviewed_at": canonical_datetime(reviews.reviewed_at),
                        "provenance_sha256": reviews.provenance_sha256} if reviews else None,
                    "automatic_evidence": label.evidence,
                    "provenance_sha256": label.provenance_sha256},
                "recorded_at": canonical_datetime(answer.created_at),
                "provenance_sha256": answer.provenance_sha256,
            }
            payload["record_sha256"] = provenance_hash(payload)
            yield payload


def _domain(url):
    from urllib.parse import urlparse
    return urlparse(url).hostname


def seal_version(db, job_id):
    job = db.get(Job, job_id)
    if job.status not in {"completed", "failed", "paused"}:
        raise ValueError("Pause or finish the job before sealing a version")
    max_id = db.query(func.max(Record.id)).filter_by(job_id=job_id).scalar() or 0
    answer_ids = [row[0] for row in db.query(Answer.id).filter_by(job_id=job_id, status="complete").order_by(Answer.created_at, Answer.id).all()]
    max_review_id = (db.query(func.max(ReviewEvent.id)).join(CandidateLabel).filter(CandidateLabel.job_id == job_id).scalar() or 0)
    legacy_fingerprint = provenance_hash({"job": job_id, "max_record_id": max_id, "schema": SCHEMA["schema_version"]})
    fingerprint = legacy_fingerprint if not answer_ids and not max_review_id else provenance_hash({
        "job": job_id, "max_record_id": max_id, "schema": SCHEMA["schema_version"],
        "answer_ids": answer_ids, "max_review_id": max_review_id})
    existing = db.query(Version).filter_by(fingerprint=fingerprint).first()
    if existing:
        return existing
    digest = hashlib.sha256()
    count = extracted = fixtures = 0
    patterns = {}
    for record in iter_records(db, job_id, max_id):
        digest.update((record["record_sha256"] + "\n").encode())
        count += 1
        fixtures += record["source_mode"] == "fixture"
        available = record["snapshot"]["status"] == "extracted"
        extracted += available
        rank = str(record["retrieval"]["rank"])
        bucket = patterns.setdefault(rank, {"records": 0, "extracted": 0, "with_faq": 0, "with_schema": 0,
                                            "with_named_author": 0, "with_reference_links": 0, "token_coverage_sum": 0.0})
        bucket["records"] += 1
        bucket["extracted"] += available
        analysis = record["analysis"]
        bucket["with_faq"] += bool((analysis["faq"] or {}).get("detected_qa_pair_count"))
        bucket["with_schema"] += bool((analysis["structured_data"] or {}).get("schema_types"))
        bucket["with_named_author"] += bool((analysis["declared_authorship"] or {}).get("author_name"))
        bucket["with_reference_links"] += bool((analysis["citation_structure"] or {}).get("reference_like_link_count"))
        bucket["token_coverage_sum"] += analysis["query_token_coverage"] or 0.0
    for bucket in patterns.values():
        bucket["mean_query_token_coverage"] = bucket.pop("token_coverage_sum") / bucket["extracted"] if bucket["extracted"] else None
    version_id = uid()
    research_digest = hashlib.sha256()
    research_count = 0
    automatic_labels, reviewed_labels = {}, {}
    for pair in iter_research_records(db, job_id, answer_ids, max_review_id, dataset_version=version_id):
        research_digest.update((pair["record_sha256"] + "\n").encode())
        research_count += 1
        auto = pair["label"]["automatic"]
        effective = pair["label"]["effective"]
        automatic_labels[auto] = automatic_labels.get(auto, 0) + 1
        reviewed_labels[effective] = reviewed_labels.get(effective, 0) + 1
    manifest = {"observed_patterns_by_rank": patterns,
        "pattern_interpretation": "Query-result weighted descriptive counts, not causal rank explanations. Repeated URLs can contribute multiple observations.", "schema": SCHEMA, "config": job.config, "generation_policy": POLICY,
        "record_count": count, "records_sha256": digest.hexdigest(), "order": "record_id ascending",
        "quality": {"extracted": extracted, "unavailable_or_empty": count - extracted,
                    "unreviewed_labels": count, "supervised_ground_truth_labels": 0,
                    "searches": dict(db.query(Question.status, func.count(Question.id)).filter_by(job_id=job_id).group_by(Question.status).all())},
        "provenance": {"dataset_id": job_id, "collection_created_at": canonical_datetime(job.created_at),
                       "source_mode": "fixture" if fixtures and fixtures == count else "mixed" if fixtures else "observational_web", "experiment_ids": [], "calls_dispatched": job.calls_used},
        "research_dataset": {"schema_version": "geo-citation-pair-v1", "answer_context_count": len(answer_ids),
            "candidate_pair_count": research_count, "records_sha256": research_digest.hexdigest(),
            "automatic_labels": automatic_labels, "effective_labels": reviewed_labels,
            "max_review_event_id": max_review_id, "answer_ids": answer_ids,
            "review_policy": "Most recent append-only reviewer event at or before this version; otherwise automatic label remains unreviewed."},
        "deduplication": "Questions normalized within job; normalized URLs captured once per job. Split datasets by URL/content hash to avoid leakage."}
    if config := (job.config or {}).get("provider"):
        if config == "wikimedia":
            manifest["research_design"] = "Controlled-corpus retrieval experiment over Wikimedia Wikipedia; corpus result ranks are not commercial search-engine visibility observations."
            manifest["source_reuse"] = {
                "source": "English Wikipedia via Wikimedia Action API and bounded page capture",
                "content_license": "CC BY-SA 4.0 for Wikipedia text, subject to page-specific notices and exceptions",
                "license_url": "https://creativecommons.org/licenses/by-sa/4.0/",
                "attribution": "Each candidate carries its article URL and history URL for contributor attribution; identify page extraction and AI answer as modifications.",
                "share_alike": "Adapted Wikipedia text and distributed derivatives must comply with CC BY-SA 4.0; this internal mixed dataset is not cleared for redistribution without page-level notice review.",
                "api_policy": "Sequential, identifiable Action API requests with maxlag and a two-second minimum interval; robots.txt checked for each page.",
                "researcher_seed_set": "Original researcher-authored questions; no GEO-Bench seed or benchmark ranking used.",
            }
    manifest["manifest_sha256"] = provenance_hash(manifest)
    version = Version(id=version_id, job_id=job_id, fingerprint=fingerprint, max_record_id=max_id, manifest=manifest)
    db.add(version)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        version = db.query(Version).filter_by(fingerprint=fingerprint).one()
    return version


def export_chunks(db, version, format):
    if format == "research-jsonl":
        research = version.manifest.get("research_dataset") or {}
        yield from (canonical_json(record) + "\n" for record in iter_research_records(
            db, version.job_id, research.get("answer_ids", []),
            research.get("max_review_event_id", 0), dataset_version=version.id))
        return
    fields = ["schema_version", "source_mode", "record_id", "dataset_id", "query", "retrieval", "snapshot", "analysis", "processed_at", "record_sha256"]
    if format == "jsonl":
        for record in iter_records(db, version.job_id, version.max_record_id):
            yield canonical_json(record) + "\n"
    elif format == "csv":
        buffer = io.StringIO()
        writer = csv.DictWriter(buffer, fieldnames=fields)
        writer.writeheader()
        yield buffer.getvalue()
        for record in iter_records(db, version.job_id, version.max_record_id):
            buffer.seek(0)
            buffer.truncate()
            row = {key: canonical_json(value) if isinstance(value, (dict, list)) else value for key, value in record.items()}
            row = {key: "'" + value if isinstance(value, str) and value.startswith(("=", "+", "-", "@", "\t", "\r")) else value for key, value in row.items()}
            writer.writerow(row)
            yield buffer.getvalue()
    else:
        raise ValueError("Unsupported export format")
