"""Run a bounded, local-only GEO citation pilot over Wikimedia content.

Required environment: APP_ENV=development, GEO_TRAINING_COLLECTION_ENABLED=true,
GEO_TRAINING_ANSWER_GENERATION_ENABLED=true, a local PostgreSQL DATABASE_URL,
and OLLAMA_BASE_URL bound to localhost. No external paid provider is called.
"""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timezone
import gzip
import hashlib
import json
import shutil
import time
from pathlib import Path
from urllib.parse import urlparse

import requests
from sqlalchemy import func

from app.core.config import settings
from app.core.database import SessionLocal, engine
from app.training_data import service
from app.training_data.answers import OllamaAnswerProvider, generate_answers, quality_summary, review_queue
from app.training_data.extraction import PolicyFetcher
from app.training_data.models import (CollectionAnswer, CollectionJob, CollectionQuestion,
    CollectionCandidateLabel, CollectionCitation, CollectionRecord, CollectionResult,
    CollectionSnapshot, CollectionVersion)
from app.training_data.queries import CollectionConfig
from app.training_data.seeds import RESEARCHER_SEED_PATH, load_researcher_seed_set
from app.ge.wikimedia_search_provider import WikimediaSearchProvider


def assert_local_only() -> None:
    if settings.APP_ENV == "production":
        raise SystemExit("Refusing to run a local pilot with APP_ENV=production")
    database = urlparse(settings.DATABASE_URL)
    if database.hostname not in {"127.0.0.1", "localhost", "::1"} or database.path.strip("/") != "geo_training_pilot":
        raise SystemExit("DATABASE_URL must point to the isolated local geo_training_pilot database")
    model = urlparse(settings.OLLAMA_BASE_URL)
    if model.scheme != "http" or model.hostname not in {"127.0.0.1", "localhost", "::1"}:
        raise SystemExit("OLLAMA_BASE_URL must remain HTTP on localhost for this local pilot")
    if not settings.GEO_TRAINING_COLLECTION_ENABLED or not settings.GEO_TRAINING_ANSWER_GENERATION_ENABLED:
        raise SystemExit("Set both GEO_TRAINING_COLLECTION_ENABLED and GEO_TRAINING_ANSWER_GENERATION_ENABLED=true for this authorized local run")
    try:
        tags = requests.get(f"{settings.OLLAMA_BASE_URL.rstrip('/')}/api/tags", timeout=5).json()
    except requests.RequestException as exc:
        raise SystemExit(f"Local Ollama is not reachable: {type(exc).__name__}") from exc
    installed = {item.get("name") for item in tags.get("models", [])}
    if settings.GEO_TRAINING_ANSWER_MODEL not in installed and f"{settings.GEO_TRAINING_ANSWER_MODEL}:latest" not in installed:
        raise SystemExit(f"Required local model is not installed: {settings.GEO_TRAINING_ANSWER_MODEL}")


def build_config(seed_set: dict) -> CollectionConfig:
    items = seed_set["items"]
    return CollectionConfig(
        topic="researcher-authored controlled corpus pilot",
        query_count=len(items), language="en", seed_questions=[row["query"] for row in items],
        seed_metadata=items, seed_dataset_version=seed_set["seed_set_id"],
        provider="wikimedia", top_k=5, max_search_calls=len(items), delay_seconds=2,
        allowed_domains=["en.wikipedia.org"], blocked_domains=[],
        source_terms_reviewed=True,
    )


def write_json(path: Path, value: object) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n", encoding="utf-8")


def write_gzip_jsonl(path: Path, chunks) -> None:
    with path.open("wb") as raw:
        with gzip.GzipFile(filename="", mode="wb", compresslevel=6, fileobj=raw, mtime=0) as compressed:
            for chunk in chunks:
                compressed.write(chunk.encode("utf-8"))


def files_equal(left, right) -> bool:
    while True:
        left_chunk, right_chunk = left.read(1024 * 1024), right.read(1024 * 1024)
        if left_chunk != right_chunk:
            return False
        if not left_chunk:
            return True


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-root", type=Path, default=Path.home() / "Library/Application Support/GEOTrainingDataPilot/exports")
    parser.add_argument("--seed-file", type=Path, default=RESEARCHER_SEED_PATH)
    parser.add_argument("--answer-question-ids", nargs="*", type=int, default=None,
        help="Limit answer generation to specific already-collected question IDs; useful for bounded recovery.")
    parser.add_argument("--resume-job-id", help="Resume answer generation and export for an existing completed local job without repeating retrieval.")
    args = parser.parse_args()
    assert_local_only()
    # APP_ENV=development enables SQL echo for local web debugging; avoid
    # printing captured page evidence and large SQL payloads in this CLI run.
    engine.echo = False
    started = time.monotonic()

    seed_set = load_researcher_seed_set(args.seed_file)
    config = build_config(seed_set)
    if not args.resume_job_id:
        # Calling the same preview validator as the API verifies the 100-call/500-pair cap.
        preview = service.preview(config)
        if (preview["questions"] != len(seed_set["items"])
                or preview["search_calls_upper_bound"] > len(seed_set["items"])
                or preview["webpages_upper_bound"] > len(seed_set["items"]) * 5):
            raise SystemExit("Pilot bounds did not validate")

    with SessionLocal() as db:
        if args.resume_job_id:
            job = db.get(CollectionJob, args.resume_job_id)
            if job is None:
                raise SystemExit("Requested local collection job does not exist")
            if job.status not in {"completed", "failed", "paused"}:
                raise SystemExit("Answer recovery requires a completed, failed, or paused collection job")
            if (job.config or {}).get("seed_dataset_version") != seed_set["seed_set_id"]:
                raise SystemExit("Seed file does not match the existing job provenance")
        else:
            job = service.create_job(db, config)
            if job.status in {"failed", "paused"}:
                job.status, job.error = "queued", None
                db.commit()
            service.process_job(db, job.id, provider=WikimediaSearchProvider(),
                fetcher=PolicyFetcher(config, user_agent=WikimediaSearchProvider.user_agent),
                sleep=lambda seconds: __import__("time").sleep(seconds))
        db.refresh(job)
        if job.status not in {"completed", "failed", "paused"}:
            raise SystemExit(f"Collection did not reach a sealable state: {job.status}")

        answer_result = generate_answers(db, job.id, provider=OllamaAnswerProvider(),
            question_ids=args.answer_question_ids,
            configuration={"seed": 1729, "temperature": 0, "num_ctx": 2048, "repeat_penalty": 1.1,
                "repeat_last_n": 128, "prompt_version": "geo-citation-context-v6-instruct-json",
                "source_char_limit": 800, "max_output_tokens": 300, "json_mode": True, "thinking": False,
                "ollama_endpoint": "/api/chat", "timeout_seconds": 600,
                "engine_scope": "local-only", "paid_api_calls": 0})
        version = service.seal_version(db, job.id)
        summary = quality_summary(db, job.id)
        queue = review_queue(db, job.id, limit=1000)
        status_counts = dict(db.query(CollectionQuestion.status, func.count(CollectionQuestion.id))
            .filter_by(job_id=job.id).group_by(CollectionQuestion.status).all())
        candidate_count = db.query(CollectionResult).filter_by(job_id=job.id).count()
        unique_sources = db.query(func.count(func.distinct(CollectionResult.url_hash)))\
            .filter_by(job_id=job.id).scalar() or 0
        extracted_pages = (db.query(func.count(func.distinct(CollectionSnapshot.url_hash)))
            .join(CollectionRecord, CollectionRecord.snapshot_id == CollectionSnapshot.id)
            .filter(CollectionRecord.job_id == job.id, CollectionSnapshot.evidence["status"].as_string() == "extracted").scalar() or 0)
        version = db.get(CollectionVersion, version.id)
        export_dir = args.output_root / job.id / version.id
        export_dir.mkdir(parents=True, exist_ok=True)
        (export_dir / "research_dataset.jsonl").write_text("".join(service.export_chunks(db, version, "research-jsonl")), encoding="utf-8")
        collection_export = export_dir / "collection_records.jsonl.gz"
        write_gzip_jsonl(collection_export, service.export_chunks(db, version, "jsonl"))
        legacy_collection_export = export_dir / "collection_records.jsonl"
        if legacy_collection_export.exists():
            with gzip.open(collection_export, "rb") as compressed, legacy_collection_export.open("rb") as plain:
                if not files_equal(compressed, plain):
                    raise RuntimeError("Compressed collection export differs from its previous JSONL bytes")
            legacy_collection_export.unlink()
        # The sealed manifest is immutable. Keep version metadata beside it so
        # the file's stored manifest hash remains verifiable as exported.
        manifest = dict(version.manifest)
        write_json(export_dir / "manifest.json", manifest)
        write_json(export_dir / "export_metadata.json", {
            "dataset_version": version.id, "created_at": version.created_at.isoformat(),
            "stored_manifest_sha256": manifest["manifest_sha256"]})
        write_json(export_dir / "review_queue.json", {"items": queue, "quality": summary,
            "human_review_completed": False, "note": "Automatic labels only; no reviewer events were added."})
        write_json(export_dir / "answer_generation.json", answer_result)
        write_json(export_dir / "seed_set_provenance.json", {
            "seed_file": str(RESEARCHER_SEED_PATH), "seed_set_id": seed_set["seed_set_id"],
            "sha256": seed_set["sha256"], "authorship": seed_set["authorship"],
            "license_note": seed_set["license_note"], "queries": len(seed_set["items"])})
        label_rows = db.query(CollectionCandidateLabel).filter_by(job_id=job.id).all()
        citation_rows = db.query(CollectionCitation).join(CollectionAnswer,
            CollectionCitation.answer_id == CollectionAnswer.id).filter(CollectionAnswer.job_id == job.id).all()
        extracted_record_count = (db.query(func.count(CollectionRecord.id))
            .join(CollectionSnapshot, CollectionSnapshot.id == CollectionRecord.snapshot_id)
            .filter(CollectionRecord.job_id == job.id,
                CollectionSnapshot.evidence["status"].as_string() == "extracted").scalar() or 0)
        missing_content_count = (db.query(func.count(CollectionRecord.id))
            .join(CollectionSnapshot, CollectionSnapshot.id == CollectionRecord.snapshot_id)
            .filter(CollectionRecord.job_id == job.id,
                func.coalesce(func.length(CollectionSnapshot.evidence["extracted"]["main_content"].as_string()), 0) == 0).scalar() or 0)
        missing_license_count = (db.query(func.count(CollectionResult.id))
            .filter(CollectionResult.job_id == job.id,
                func.coalesce(CollectionResult.evidence["provider_metadata"]["license"].as_string(), "") == "").scalar() or 0)
        duplicate_query_source_groups = (db.query(CollectionResult.question_id, CollectionResult.url_hash)
            .filter_by(job_id=job.id).group_by(CollectionResult.question_id, CollectionResult.url_hash)
            .having(func.count(CollectionResult.id) > 1).count())
        attempt_statuses = dict(db.query(CollectionAnswer.status, func.count(CollectionAnswer.id))
            .filter_by(job_id=job.id).group_by(CollectionAnswer.status).all())
        prompt_versions = dict(db.query(CollectionAnswer.prompt_version, func.count(CollectionAnswer.id))
            .filter_by(job_id=job.id, status="complete").group_by(CollectionAnswer.prompt_version).all())
        metrics = [row.configuration.get("inference_metrics", {}) for row in db.query(CollectionAnswer)
            .filter_by(job_id=job.id, status="complete").all() if row.configuration]
        total_eval_count = sum(item.get("eval_count", 0) for item in metrics if isinstance(item.get("eval_count"), int))
        total_eval_duration = sum(item.get("eval_duration", 0) for item in metrics if isinstance(item.get("eval_duration"), int))
        throughput = total_eval_count / (total_eval_duration / 1_000_000_000) if total_eval_duration else None
        disk_free = shutil.disk_usage(export_dir).free
        exported_rows = 0
        invalid_record_hashes = invalid_content_hashes = cited_source_mismatches = 0
        exported_labels = Counter()
        with (export_dir / "research_dataset.jsonl").open(encoding="utf-8") as handle:
            for line in handle:
                row = json.loads(line)
                exported_rows += 1
                payload = {key: value for key, value in row.items() if key != "record_sha256"}
                invalid_record_hashes += row.get("record_sha256") != service.provenance_hash(payload)
                content = row.get("candidate", {}).get("content") or ""
                expected_content_hash = row.get("candidate", {}).get("content_sha256")
                if content and expected_content_hash != hashlib.sha256(content.encode("utf-8")).hexdigest():
                    invalid_content_hashes += 1
                if row.get("label", {}).get("automatic") == "cited":
                    exported_citations = row.get("answer", {}).get("citations") or []
                    cited_source_mismatches += not any(
                        cite.get("matched_result_id") == row.get("candidate", {}).get("result_id")
                        and cite.get("match_status") == "matched" for cite in exported_citations)
                exported_labels[row.get("label", {}).get("automatic", "missing")] += 1
        invalid_manifest_hash = manifest.get("manifest_sha256") != service.provenance_hash(
            {key: value for key, value in manifest.items() if key != "manifest_sha256"})
        quality_report = {
            "dataset_version": version.id, "candidate_pairs": candidate_count,
            "exported_research_rows": exported_rows,
            "invalid_record_hashes": invalid_record_hashes,
            "invalid_content_hashes": invalid_content_hashes,
            "invalid_manifest_hash": invalid_manifest_hash,
            "cited_source_mapping_mismatches": cited_source_mismatches,
            "unique_query_source_pairs": candidate_count - duplicate_query_source_groups,
            "duplicate_query_source_groups": duplicate_query_source_groups,
            "unique_candidate_pages": unique_sources, "extracted_candidate_records": extracted_record_count,
            "candidate_records_without_content": missing_content_count,
            "candidate_records_missing_license_metadata": missing_license_count,
            "citation_match_statuses": dict(Counter(row.match_status for row in citation_rows)),
            "automatic_label_distribution": dict(exported_labels),
            "answer_attempt_statuses": attempt_statuses, "complete_answer_prompt_versions": prompt_versions,
            "review_queue_count": len(queue), "human_reviewed_pairs": summary["reviewed_count"],
            "ollama_output_tokens_per_second": round(throughput, 2) if throughput else None,
            "available_disk_bytes_after_export": disk_free,
            "quality_note": "Unextracted pages and ambiguous/unverified citations remain explicit and require review; this dataset is not cleared for model training or redistribution.",
        }
        write_json(export_dir / "quality_report.json", quality_report)
        report = {
            "job_id": job.id, "dataset_version": version.id, "job_status": job.status,
            "created_at_utc": datetime.now(timezone.utc).isoformat(),
            "query_count": len(seed_set["items"]), "search_requests_dispatched": job.calls_used,
            "elapsed_seconds": round(time.monotonic() - started, 2),
            "search_questions_by_status": status_counts, "candidate_records": candidate_count,
            "unique_candidate_websites": unique_sources, "successfully_extracted_unique_pages": extracted_pages,
            "answer_contexts_complete": summary["answer_contexts"], "answer_generation": answer_result,
            "answer_attempt_statuses": attempt_statuses,
            "complete_answer_prompt_versions": prompt_versions,
            "automatic_label_distribution": summary["automatic_labels"],
            "reviewed_label_distribution": summary["effective_labels"],
            "human_reviewed_pairs": summary["reviewed_count"], "manual_review_queue_count": len(queue),
            "paid_spend_usd": 0.0, "provider": "wikimedia", "research_design": "controlled-corpus retrieval, not commercial search-engine visibility",
            "ollama_output_tokens_per_second": round(throughput, 2) if throughput else None,
            "available_disk_bytes_after_export": disk_free,
            "paths": {"seed_file": str(args.seed_file), "research_jsonl": str(export_dir / "research_dataset.jsonl"),
                "collection_jsonl_gz": str(collection_export), "manifest": str(export_dir / "manifest.json"),
                "export_metadata": str(export_dir / "export_metadata.json"),
                "quality_report": str(export_dir / "quality_report.json"),
                "review_queue": str(export_dir / "review_queue.json"), "seed_provenance": str(export_dir / "seed_set_provenance.json")},
        }
        prior_report_path = export_dir / "pilot_report.json"
        if prior_report_path.exists():
            prior_report = json.loads(prior_report_path.read_text(encoding="utf-8"))
            if prior_report.get("job_id") == job.id and prior_report.get("dataset_version") == version.id:
                for key in ("created_at_utc", "elapsed_seconds", "answer_generation"):
                    if key in prior_report:
                        report[key] = prior_report[key]
        write_json(export_dir / "pilot_report.json", report)
        print(json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2))


if __name__ == "__main__":
    main()
