from copy import deepcopy
import json

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.core.database import Base
from app.experiment.token_usage_profiler import OutreachProviderBudget
from app.integration import competitive_followup as followup, deep_business_study as depth
from test_controlled_intervention import CAPTURED, QUOTE, setup
from test_deep_business_study import MemoryStore

KEY = "outreach-v2:inv-compete:business-v3-experiment-v8"
TEXT = "Guests can reserve private tables for an early breakfast"


def ledger(store, key):
    model = OutreachProviderBudget(store, key)
    model._inherited_provider_summary = {"reserved_or_accounted_usd": 1.865}
    model.authorize_business_v3()
    return model


class Provider:
    def __init__(self):
        self.prompts = []

    def run_controlled_experiment_sample(self, *, prompt, **kw):
        self.prompts.append(prompt)
        is_treatment = TEXT in prompt
        source = 1 if "### Source 1: Sample Inn" in prompt else 2
        if "### Source 1: Rival Inn" not in prompt and "### Source 2: Rival Inn" not in prompt:
            response = {"detail_quotes": [{"source": 1, "quote": TEXT}] if is_treatment else []}
        else:
            response = {"recommendations": [
                {"name": "Sample Inn", "citations": [source], "detail_quotes": [{"source": source, "quote": TEXT}]},
                {"name": "Rival Inn", "citations": [3-source], "detail_quotes": []},
            ] if is_treatment else [{"name": "Rival Inn", "citations": [3-source], "detail_quotes": []}]}
        return {"id": f"sample-{len(self.prompts)}", "model": kw["model"], "created": 1797444000,
                "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(response)}}],
                "usage": {"prompt_tokens": 250, "completion_tokens": 100}}


def test_competitive_counterbalances_corpus_order_preserves_past_and_replays_nothing():
    database = create_engine("sqlite://")
    Base.metadata.create_all(database)
    with Session(database) as db:
        audit, report = setup(db)
        report["identity"]["business_name"] = "Sample Inn"
        report["competitor_evidence"] = []
        report["queries"][0]["intent"] = "breakfast"
        report["visibility"]["observations"][0]["platform_id"] = "exa"
        candidate = report["recommendations"][0]
        candidate.update(controlled_candidate_eligible=False, proposed_copy=QUOTE + " " + TEXT +
                         ". Guests should call ahead to reserve and check the current plan before arriving.",
                         evidence_ids=[*candidate["evidence_ids"], "faq"],
                         measurement_facts=[{"id": "early", "page_id": "faq", "quote": TEXT, "criterion": TEXT}])
        discovery = {"identity": report["identity"], "pages": [
            {**report["pages"][0], "text": QUOTE}, {"id": "faq", "text": TEXT + "."}]}
        store, provider = MemoryStore(), Provider()
        original_key = KEY.replace("v8", "v7")
        original, = depth.evaluate_candidates(report, discovery, [candidate], {}, db=db, audit=audit, store=store,
                                               job_key=original_key, budget=ledger(store, original_key), provider=provider)
        assert original["status"] == "COMPLETE"
        report["deep_study"] = {"evaluations": [original]}
        archived = deepcopy(report)
        rival_url = "https://new-comparator.example/stays"
        competitor_source = "grounded-v8-pet:1:citation:1"
        expanded = {
            "observations": [
                {"query_id": "q1", "source_id": "grounded-v8-pet:1", "status": "MEASURED", "measured_at": CAPTURED,
                 "platform_id": "openai_web", "citation_evidence": [{"id": competitor_source, "url": rival_url}]}],
            "competitors": [{"query_id": "q1", "name": "Rival Inn", "observed": True, "url": rival_url,
                             "evidence_ids": [competitor_source]}],
            "competitor_evidence": [{"id": "competitor1", "status": "VERIFIED", "url": rival_url,
                 "title": "Rival Inn", "competitor_name": "Rival Inn", "query_id": "q1",
                 "provider_evidence_ids": [competitor_source], "captured_at": CAPTURED, "content_sha256": "a" * 64,
                 "excerpt": "Breakfast is available in the dining room. Families planning early activities can ask Rival Inn "
                            "about a morning reservation at check-in before booking a room."}],
        }
        kwargs = dict(db=db, audit=audit, store=store, job_key=KEY, budget=ledger(store, KEY), provider=provider)
        skipped = followup.evaluate_competitive_followup(report, discovery, candidate, original, {}, **kwargs)
        assert skipped["status"] == "NOT_RUN" and len(provider.prompts) == 4
        different = deepcopy(candidate)
        different["proposed_copy"] += " Changed."
        skipped = followup.evaluate_competitive_followup(report, discovery, different, original, expanded, **kwargs)
        assert skipped["status"] == "NOT_RUN" and len(provider.prompts) == 4
        result = followup.evaluate_competitive_followup(report, discovery, candidate, original, expanded, **kwargs)
        assert result["status"] == "COMPLETE", result
        assert result["prior_experiment_id"] == original["experiment_id"]
        assert result["experiment_id"] != original["experiment_id"] and result["protocol"] == depth.PROTOCOL
        assert result["target_source_index_by_pair"] == {"1": 1, "2": 2}
        assert [p["target_reciprocal_rank"] for p in result["paired_deltas"]] == [1, 1]
        assert [p["target_source_cited"] for p in result["paired_deltas"]] == [1, 1]
        assert [p["required_fact_coverage"] for p in result["paired_deltas"]] == [1, 1]
        assert provider.prompts[4].replace(QUOTE, candidate["proposed_copy"]) == provider.prompts[5]
        assert provider.prompts[7].replace(QUOTE, candidate["proposed_copy"]) == provider.prompts[6]
        assert provider.prompts[4].index("Sample Inn") < provider.prompts[4].index("Rival Inn")
        assert provider.prompts[7].index("Sample Inn") > provider.prompts[7].index("Rival Inn")
        assert report == archived
        assert followup.evaluate_competitive_followup(report, discovery, candidate, original, expanded, **kwargs) == result
        assert len(provider.prompts) == 8


def test_pet_intent_requires_positive_policy_from_competitor():
    query = {"intent": "pet-friendly stays"}
    assert followup._intent_passage(query, "We are not pet-friendly. Dogs are not allowed in any rooms.") is None
    assert followup._intent_passage(query, "Dogs are allowed in two rooms. Please call.") == "Dogs are allowed in two rooms."
