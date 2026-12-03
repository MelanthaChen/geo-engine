"""Portable, content-addressed identity for GEO Engine experiment exports."""

from __future__ import annotations

import hashlib
import json
from typing import Any


PROVENANCE_CONTRACT = "geo-engine-experiment-provenance/v1"


def canonical_sha256(value: Any) -> str:
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def query_set_hash(queries: list[str]) -> str:
    return canonical_sha256([str(query).strip() for query in queries])


def build_experiment_provenance(
    experiment,
    *,
    website_capture_hashes: list[str] | None = None,
) -> dict[str, Any]:
    """Build provenance only from complete, mutually consistent persisted rows.

    This function is read-only. Legacy experiments without an explicit instance
    identity or archived prompts/responses are intentionally not exportable as
    verified research results.
    """
    required_identity = (
        experiment.experiment_uid,
        experiment.deployment_environment,
        experiment.database_identity,
    )
    if any(not value for value in required_identity):
        raise ValueError("experiment provenance is ambiguous: UUID, environment, and database identity are required")

    query_rows = sorted(experiment.queries, key=lambda row: row.id)
    queries = [str(row.query).strip() for row in query_rows]
    if not queries or any(not query for query in queries):
        raise ValueError("experiment provenance is missing its query set")
    qhash = query_set_hash(queries)
    if experiment.query_set_sha256 and experiment.query_set_sha256 != qhash:
        raise ValueError("experiment query-set hash conflicts with persisted queries")

    document_artifacts = []
    for query in query_rows:
        for document in sorted(query.documents, key=lambda row: row.rank):
            # The historical column is an ordinary SHA-256 of the UTF-8 text.
            content_hash = hashlib.sha256((document.plain_text or "").encode("utf-8")).hexdigest()
            if document.content_sha256 and document.content_sha256 != content_hash:
                raise ValueError(f"source document hash conflicts for query {query.id}, rank {document.rank}")
            document_artifacts.append({
                "query_id": query.id,
                "query_sha256": hashlib.sha256(query.query.encode("utf-8")).hexdigest(),
                "rank": document.rank,
                "url": document.url,
                "sha256": content_hash,
            })
    if not document_artifacts:
        raise ValueError("experiment provenance is missing frozen retrieval documents")

    query_by_id = {query.id: query for query in query_rows}
    run_rows = sorted(experiment.runs, key=lambda row: (row.experiment_query_id or 0, row.strategy, row.sample_index, row.id))
    if not run_rows or any(row.status != "completed" for row in run_rows):
        raise ValueError("experiment provenance is missing completed response archives")

    evaluator_pairs: set[tuple[str, str]] = set()
    archive_rows = []
    for run in run_rows:
        if not run.raw_prompt or not run.raw_response:
            raise ValueError(f"run {run.id} is missing its prompt or response archive")
        if run.provider != experiment.provider or run.model != experiment.llm_model:
            raise ValueError(f"run {run.id} provider/model differs from its experiment")
        query = query_by_id.get(run.experiment_query_id)
        if query is None:
            raise ValueError(f"run {run.id} is not bound to an experiment query")
        strategy_result = run.strategy_result
        if strategy_result is None or strategy_result.answer != run.raw_response:
            raise ValueError(f"run {run.id} response archive conflicts with its strategy result")

        evaluations = [item for item in run.evaluations if item.status == "completed"]
        versions = {(item.evaluator, item.evaluator_version) for item in evaluations}
        if len(versions) != 1:
            raise ValueError(f"run {run.id} is missing a unique compatible evaluator version")
        evaluator_name, evaluator_version = next(iter(versions))
        evaluator_pairs.add((evaluator_name, evaluator_version))
        if experiment.evaluator_version and experiment.evaluator_version != f"{evaluator_name}/{evaluator_version}":
            raise ValueError("experiment evaluator-version snapshot conflicts with run evaluations")
        evaluation = evaluations[-1]
        metrics = json.loads(evaluation.details_json or "{}")
        for archived_evaluation in evaluations[:-1]:
            prior_metrics = json.loads(archived_evaluation.details_json or "{}")
            for key in set(metrics) & set(prior_metrics):
                if metrics[key] != prior_metrics[key]:
                    raise ValueError(f"run {run.id} has conflicting evaluator snapshots for {key}")
        persisted_metrics = {
            "word_count": strategy_result.word_count,
            "position": strategy_result.position,
            "pawc": strategy_result.pawc,
            "citation_count": strategy_result.citation_count,
            "visibility_score": strategy_result.visibility_score,
        }
        for key, value in persisted_metrics.items():
            if key in metrics and metrics[key] != value:
                raise ValueError(f"run {run.id} has conflicting {key} metric snapshots")

        generation_settings = json.loads(run.generation_params_json or experiment.generation_params_json or "{}")
        prompt_hash = hashlib.sha256(run.raw_prompt.encode("utf-8")).hexdigest()
        response_hash = hashlib.sha256(run.raw_response.encode("utf-8")).hexdigest()
        archive_rows.append({
            "run_id": run.id,
            "query_id": query.id,
            "query": query.query,
            "strategy": run.strategy,
            "sample_index": run.sample_index,
            "provider": run.provider,
            "model": run.model,
            "generation_settings": generation_settings,
            "prompt": run.raw_prompt,
            "prompt_sha256": prompt_hash,
            "response": run.raw_response,
            "response_sha256": response_hash,
            "captured_at": (run.finished_at or run.created_at).isoformat() if (run.finished_at or run.created_at) else None,
            "token_cost": run.token_cost,
            "evaluator": {"name": evaluator_name, "version": evaluator_version},
            "metrics": metrics,
        })
    if len(evaluator_pairs) != 1:
        raise ValueError("experiment contains incompatible evaluator versions")

    captured_times = [row["captured_at"] for row in archive_rows if row["captured_at"]]
    captured_at = max(captured_times) if captured_times else (
        experiment.completed_at.isoformat() if experiment.completed_at else None
    )
    if not captured_at:
        raise ValueError("experiment provenance is missing a response capture timestamp")

    archive_manifest = [{
        key: row[key] for key in (
            "run_id", "query_id", "strategy", "sample_index", "provider", "model",
            "generation_settings", "prompt_sha256", "response_sha256", "captured_at",
            "token_cost", "evaluator", "metrics",
        )
    } for row in archive_rows]
    response_archive_sha256 = canonical_sha256(archive_manifest)
    evaluator_name, evaluator_version = next(iter(evaluator_pairs))
    return {
        "contract": PROVENANCE_CONTRACT,
        "experiment_identity": {
            "source_system": "geo-engine",
            "deployment_environment": experiment.deployment_environment,
            "database_identity": experiment.database_identity,
            "experiment_id": experiment.id,
            "experiment_uid": experiment.experiment_uid,
        },
        "provider": experiment.provider,
        "model": experiment.llm_model,
        "generation_settings": json.loads(experiment.generation_params_json or "{}"),
        "query_set": {"sha256": qhash, "queries": queries},
        "evaluator": {"name": evaluator_name, "version": evaluator_version},
        "captured_at": captured_at,
        "source_artifact_hashes": {
            "query_documents": document_artifacts,
            "website_captures": sorted(set(website_capture_hashes or [])),
            "prompts": [{"run_id": row["run_id"], "sha256": row["prompt_sha256"]} for row in archive_rows],
            "responses": [{"run_id": row["run_id"], "sha256": row["response_sha256"]} for row in archive_rows],
            "response_archive_sha256": response_archive_sha256,
        },
        "runs": archive_rows,
    }
