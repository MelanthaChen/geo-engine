from datetime import datetime, timezone
from types import SimpleNamespace
import hashlib
import json

import pytest

from app.integration.experiment_provenance import build_experiment_provenance, query_set_hash


def _experiment(*, environment="staging", database="geo-staging-a", model="gpt-test", archived=True, metric=0.25, conflicting_metric=False):
    now = datetime.now(timezone.utc)
    query_text = "How do I check a resume reading order?"
    document_text = "The guide explains reading order and document headings."
    document = SimpleNamespace(
        rank=1, url="https://example.test/guide", plain_text=document_text,
        content_sha256=hashlib.sha256(document_text.encode()).hexdigest(),
    )
    query = SimpleNamespace(id=7, query=query_text, documents=[document])
    metrics = {"word_count": 2, "position": 1, "pawc": metric, "citation_count": 1, "visibility_score": metric}
    answer = "Check headings and reading order [1]."
    strategy_result = SimpleNamespace(answer=answer, **metrics)
    evaluation_metrics = dict(metrics)
    if conflicting_metric:
        evaluation_metrics["pawc"] = metric + 0.1
    evaluation = SimpleNamespace(
        status="completed", evaluator="princeton_geo_citation", evaluator_version="1.0",
        details_json=json.dumps(evaluation_metrics),
    )
    run = SimpleNamespace(
        id=14, experiment_query_id=7, strategy="original", sample_index=0,
        status="completed", provider="chatgpt", model=model,
        raw_prompt="Question and source document", raw_response=answer,
        strategy_result=strategy_result, evaluations=[evaluation],
        generation_params_json='{"temperature":0,"top_p":1}',
        finished_at=now, created_at=now, token_cost=0.0,
    )
    return SimpleNamespace(
        id=8, experiment_uid="3987d31b-f4c6-47aa-bc20-bd66cf4f0c7e",
        deployment_environment=environment, database_identity=database,
        query_set_sha256=query_set_hash([query_text]),
        evaluator_version="princeton_geo_citation/1.0", queries=[query],
        runs=[run] if archived else [], provider="chatgpt", llm_model=model,
        generation_params_json='{"temperature":0,"top_p":1}', completed_at=now,
    )


def test_same_numeric_id_in_different_databases_has_distinct_identity():
    left = build_experiment_provenance(_experiment(database="render-staging"))
    right = build_experiment_provenance(_experiment(environment="production", database="render-production"))
    assert left["experiment_identity"]["experiment_id"] == right["experiment_identity"]["experiment_id"] == 8
    assert left["experiment_identity"] != right["experiment_identity"]
    left_key = tuple(left["experiment_identity"][key] for key in ("deployment_environment", "database_identity", "experiment_uid"))
    right_key = tuple(right["experiment_identity"][key] for key in ("deployment_environment", "database_identity", "experiment_uid"))
    assert left_key != right_key


def test_mismatched_model_or_query_hash_blocks_provenance():
    experiment = _experiment(model="gpt-test")
    experiment.runs[0].model = "other-model"
    with pytest.raises(ValueError, match="provider/model"):
        build_experiment_provenance(experiment)

    experiment = _experiment()
    experiment.query_set_sha256 = "0" * 64
    with pytest.raises(ValueError, match="query-set hash"):
        build_experiment_provenance(experiment)


def test_missing_run_archive_and_conflicting_metric_snapshots_block_export():
    with pytest.raises(ValueError, match="response archives"):
        build_experiment_provenance(_experiment(archived=False))
    with pytest.raises(ValueError, match="conflicting pawc"):
        build_experiment_provenance(_experiment(metric=0.5, conflicting_metric=True))
