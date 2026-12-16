from copy import deepcopy
import json

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.core.database import Base
from app.experiment.token_usage_profiler import OutreachProviderBudget, ProviderBudgetBlocked
from app.integration import deep_business_study as depth
from test_controlled_intervention import CAPTURED, COPY, QUOTE, SITE, Store, setup

KEY = "outreach-v2:inv-depth:business-v3-experiment-v5"

class MemoryStore(Store):
    def records_for_job(self, kind, job_key):
        assert kind == "outreach_provider_budget"
        return [item for item in self.values() if item.get("job_key") == job_key and "event" in item]


def authorize(store):
    ledger = OutreachProviderBudget(store, KEY)
    ledger._inherited_provider_summary = {"reserved_or_accounted_usd": 1.8493}
    ledger.authorize_business_v3()
    return ledger


def test_approved_hold_includes_all_planned_calls_and_reports_excess_for_optional_web():
    store = MemoryStore()
    budget = authorize(store)
    projection = budget.depth_study_projection(searches=2, semantic=True, samples=8)
    assert projection["projected_max_usd"] == 1.922796
    assert projection["extra_ceiling_for_one_grounded_query_usd"] == .082796
    assert projection["extra_ceiling_for_two_grounded_queries_usd"] == .242796
    assert projection["within_ceiling"] is True
    with pytest.raises(ProviderBudgetBlocked, match="allows one funded analysis"):
        budget.reserve_model("gpt-6-luna", [], 100, grounded_query_id="q", grounded_sequence=1)
    for ordinal in (1, 2):
        budget.reserve_search("exa", visibility_query_id=f"q{ordinal}", visibility_sequence=ordinal)
        budget.settle_search("exa", 6)
    with pytest.raises(ProviderBudgetBlocked, match="two new"):
        budget.reserve_search("exa", visibility_query_id="unexpected", visibility_sequence=3)


def test_depth_preregisters_distinct_unmeasured_intents_and_preserves_parents(monkeypatch):
    database = create_engine("sqlite://")
    Base.metadata.create_all(database)
    with Session(database) as db:
        audit, report = setup(db)
        pages = report["pages"]
        report["identity"].update(business_name="Sample Inn", location="Portland, ME")
        q1 = report["queries"][0]
        q1.update(intent="breakfast", category="stays", evidence_ids=[pages[0]["id"]])
        for n, intent in ((2, "accessibility"), (3, "pet-friendly stays"), (4, "breakfast"), (5, "venue")):
            report["queries"].append({"id": f"q{n}", "text": f"Which Portland places offer {intent}?",
                    "intent": intent, "category": "stays", "evidence_ids": [pages[0]["id"]]})
            report["visibility"]["observations"].append({"platform_id": "exa", "query_id": f"q{n}",
                    "status": "UNAVAILABLE", "target_resolution": "FAILED" if n == 5 else "UNSAMPLED"})
        report["visibility"]["observations"][0]["platform_id"] = "exa"
        original = deepcopy(report)
        discovery = {"identity": report["identity"], "pages": [{**pages[0], "text": QUOTE}]}
        store = MemoryStore()
        budget = authorize(store)
        tested = []
        def measure(queries, identity, **kwargs):
            tested.extend(q["id"] for q in queries)
            return [{"query_id": q["id"], "status": "MEASURED", "target_appeared": False, "results": []}
                    for q in queries], None
        monkeypatch.setattr(depth, "_measure_exa", measure)
        expanded = depth.expand_discovery(report, discovery, store=store, job_key=KEY, budget=budget)
        assert tested == ["q2", "q3"]
        assert expanded["status"] == "COMPLETE" and all(
            row["target_resolution"] == "VERIFIED_ABSENT" for row in expanded["observations"])
        assert original == report


class Provider:
    def __init__(self):
        self.prompts = []
    def run_controlled_experiment_sample(self, *, prompt, **settings):
        self.prompts.append(prompt)
        item = {"name": "Sample Inn", "citations": [1], "detail_quotes": [
            {"source": 1, "quote": "The inn serves breakfast in the riverside dining room"}]}
        answer = {"recommendations": [item] if COPY in prompt else []}
        return {"id": f"answer-{len(self.prompts)}", "model": settings["model"], "created": 1797444000,
                "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(answer)}}],
                "usage": {"prompt_tokens": 250, "completion_tokens": 50}}


def test_depth_new_candidate_reuses_paired_infrastructure_and_never_replays():
    database = create_engine("sqlite://")
    Base.metadata.create_all(database)
    with Session(database) as db:
        audit, report = setup(db)
        report["identity"]["business_name"] = "Sample Inn"
        report["visibility"]["observations"][0]["platform_id"] = "exa"
        historical = report["controlled_intervention"] = dict(
            recommendation_id="historical", target_url=SITE + "/legacy", proposed_copy_sha256="5"*64,
            treatment_sha256="7"*64, status="COMPLETE")
        candidate = report["recommendations"][0]
        candidate["measurement_facts"] = [{"page_id": report["pages"][0]["id"],
            "quote": QUOTE.removesuffix("."), "id": "dining"}]
        discovery = {"identity": report["identity"], "pages": [{**report["pages"][0], "text": QUOTE}]}
        store, provider = MemoryStore(), Provider()
        budget = authorize(store)
        prior = deepcopy(report)
        results = depth.evaluate_candidates(report, discovery, [candidate], {}, db=db, audit=audit, store=store,
                                            job_key=KEY, budget=budget, provider=provider)
        assert results[0]["status"] == "COMPLETE"
        assert results[0]["arms"]["original"]["target_position"] == {"mean": None, "scored_samples": 0}
        assert results[0]["arms"]["treatment"]["required_fact_coverage"] == {"mean": 1, "scored_samples": 2}
        assert len(provider.prompts) == 4 and provider.prompts[0].replace(QUOTE, COPY) == provider.prompts[1]
        again = depth.evaluate_candidates(report, discovery, [candidate], {}, db=db, audit=audit, store=store,
                                         job_key=KEY, budget=budget, provider=provider)
        assert again == results and len(provider.prompts) == 4 and report == prior
        historical["proposed_copy_sha256"] = depth._hash(COPY)
        historical["target_url"] = candidate["page_url"]
        assert depth._build_plans(report, discovery, [candidate], {}, audit=audit, job_key=KEY)[1][0]["status"] == "NOT_RUN"


def test_competitor_quote_cannot_validate_target_fact():
    plan = {"target_name": "Sample Inn", "documents": [{"content": "We offer accessible self parking"},
            {"content": "We offer indoor valet parking"}], "treatment": "", "fact_checks": [
                {"id": "parking", "quote": "We offer indoor valet parking"}]}
    answer = json.dumps({"recommendations": [{"name":"Sample Inn", "citations":[2],
        "detail_quotes":[{"source":2,"quote":"We offer indoor valet parking"}]}]})
    score = depth._score(answer, plan=plan, arm="original")
    assert score["target_position"] == 1
    assert score["fact_quote_support"] == score["required_fact_coverage"] == 0
    assert depth._score("nothing structured", plan=plan, arm="original") is None


@pytest.mark.parametrize("version", ["v6", "v7"])
def test_exact_continuation_uses_one_destination_and_never_scores_rank_or_searches(version):
    from app.experiment.experiment_service import ExperimentService, SOURCE_ONLY_INTERVENTION_DATASET
    from app.models.experiment import Experiment
    from app.storage.experiment_repository import ExperimentRepository

    key = "outreach-v2:inv-depth:business-v3-experiment-" + version
    d = create_engine("sqlite://")
    Base.metadata.create_all(d)
    with Session(d) as db:
        audit, parent = setup(db)
        parent["identity"]["business_name"] = "Sample Inn"
        parent["competitor_evidence"] = []
        parent["visibility"]["observations"][0]["platform_id"] = "exa"
        text = "Guests can reserve private tables for an early breakfast"
        source = {"id": "faq", "text": text + ". Please call ahead to reserve."}
        candidate = parent["recommendations"][0]
        candidate.update(controlled_candidate_eligible=False, proposed_copy=QUOTE + " " + text +
                         ". Guests should call ahead to reserve and check the current plan before arriving.",
                         evidence_ids=[*candidate["evidence_ids"], "faq"],
                         measurement_facts=[{"id": "early", "page_id": "faq", "quote": text, "criterion": text}])
        discovery = {"identity": parent["identity"], "pages": [{**parent["pages"][0], "text": QUOTE}, source]}
        parent_before = deepcopy(parent)
        class SourceProvider:
            def __init__(self):
                self.prompts = []
            def run_controlled_experiment_sample(self, *, prompt, **kw):
                self.prompts.append(prompt)
                quotes = [{"source":1, "quote":text}] if text in prompt else []
                answer = json.dumps({"detail_quotes":quotes})
                return {"id": f"sample-{len(self.prompts)}", "model": kw["model"], "created": 1797444000,
                        "choices": [{"finish_reason": "stop", "message": {"content": answer}}],
                        "usage": {"prompt_tokens": 250, "completion_tokens": 100}}
        store, provider = MemoryStore(), SourceProvider()
        ledger = OutreachProviderBudget(store, key)
        ledger._inherited_provider_summary = {"reserved_or_accounted_usd": 1.865}
        ledger.authorize_business_v3()
        with pytest.raises(ProviderBudgetBlocked, match="cannot perform new searches"):
            ledger.reserve_search("exa", visibility_query_id="old", visibility_sequence=1)
        restriction = "permits only the exact candidate samples" if version == "v7" else "allows one funded analysis"
        with pytest.raises(ProviderBudgetBlocked, match=restriction):
            ledger.reserve_model("gpt-6-luna", [], 100, grounded_query_id="q", grounded_sequence=1)
        if version == "v7":
            assert ledger.model_call_limit == 8
            with pytest.raises(ProviderBudgetBlocked, match=restriction):
                ledger.reserve_model("gpt-6-luna", [], 100, business_stage="analysis")
            with pytest.raises(ProviderBudgetBlocked, match=restriction):
                ledger.reserve_model("gpt-6-luna", [], 100, business_stage="understanding")
            with pytest.raises(ProviderBudgetBlocked, match="exact authorized"):
                ledger.depth_study_projection(searches=0, semantic=True, samples=8)
            assert ledger.depth_study_projection(
                searches=0, semantic=False, samples=8
            )["remaining_worst_case_hold_usd"] == .052096
        kwargs = dict(db=db, audit=audit, job_key=key, store=store, budget=ledger, provider=provider)
        result, = depth.evaluate_candidates(parent, discovery, [candidate], {}, **kwargs)
        assert result["status"] == "COMPLETE" and result["protocol"] == depth.SOURCE_ONLY_PROTOCOL
        assert result["references"] == [] and result["mode"] == "source_only_fact_extraction"
        assert "target_position" not in result["metric_definitions"]
        assert [pair["required_fact_coverage"] for pair in result["paired_deltas"]] == [1, 1]
        assert provider.prompts[0].replace(QUOTE, candidate["proposed_copy"]) == provider.prompts[1]
        assert text not in provider.prompts[0] and "ranking task" in provider.prompts[0]
        assert depth.evaluate_candidates(parent, discovery, [candidate], {}, **kwargs) == [result]
        assert len(provider.prompts) == 4 and parent == parent_before
        exp = db.get(Experiment, result["experiment_id"])
        assert exp.dataset_name == SOURCE_ONLY_INTERVENTION_DATASET
        with pytest.raises(ValueError, match="consent-bound"):
            ExperimentService(ExperimentRepository(db), ge_service=object()).execute_experiment(exp.id)
