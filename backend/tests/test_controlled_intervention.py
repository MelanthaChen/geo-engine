from copy import deepcopy

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.core.database import Base
from app.experiment.token_usage_profiler import ProviderBudgetBlocked
from app.integration.controlled_intervention import bind_selected_intervention, build_plan, run_controlled_intervention
from app.models import Property, WebsiteAudit, WebsitePage


SITE = "https://test.example"
KEY = "outreach-v2:inv-tested:business-v3-experiment-v1"
CAPTURED = "2026-12-16T18:00:00+00:00"
QUOTE = "The inn serves breakfast in the riverside dining room."
COPY = ("The inn serves breakfast in the riverside dining room, where guests can also enjoy the daylight "
        "and look out towards the garden. Use the dining room page for current breakfast information before planning your stay.")


class Store(dict):
    def get_record(self, key):
        return self.get(key)

    def append(self, kind, row):
        self.setdefault(row["record_id"], deepcopy(row))


class Budget:
    def __init__(self):
        self.reserved, self.settled = {}, set()

    def reserve_model(self, model, messages, max_tokens, *, experiment_sample):
        assert model == "gpt-6-luna" and max_tokens == 1024 and len(messages) == 1
        assert experiment_sample not in self.reserved
        assert len(self.reserved) < 4
        seq = len(self.reserved) + 1
        self.reserved[experiment_sample] = seq
        return seq

    def experiment_sample_reservation(self, sample_id):
        return self.reserved.get(sample_id)

    def experiment_sample_pending(self, sequence, sample_id):
        assert self.reserved[sample_id] == sequence
        return sequence not in self.settled

    def settle_model(self, sequence, model, usage):
        assert model == "gpt-6-luna" and usage.prompt_tokens == 512
        self.settled.add(sequence)


class Provider:
    def __init__(self, fail_at=None):
        self.prompts = []
        self.fail_at = fail_at

    def run_controlled_experiment_sample(self, *, prompt, **settings):
        assert settings == {"model": "gpt-6-luna", "max_tokens": 1024, "temperature": .2}
        self.prompts.append(prompt)
        if len(self.prompts) == self.fail_at:
            raise TimeoutError
        answer = ("The first source identifies the inn [1]." if COPY in prompt
                  else "An alternative property offers breakfast.")
        return {"id": f"response-{len(self.prompts)}", "model": "gpt-6-luna", "created": 1797444000,
                "choices": [{"finish_reason": "stop", "message": {"content": answer}}],
                "usage": {"prompt_tokens": 512, "completion_tokens": 30}}


def setup(db):
    property = Property(name="Sample Inn", domain=SITE)
    db.add(property)
    db.flush()
    audit = WebsiteAudit(property_id=property.id, base_url=SITE, status="completed")
    db.add(audit)
    db.flush()
    page = WebsitePage(audit_id=audit.id, url=SITE + "/dining", content_sha256="b" * 64,
                       evidence_json={"content": {"body_text": "Dining room\n\n" + QUOTE + "\n\nOther verified details."}})
    db.add(page)
    db.commit()
    page_id = f"website-page:{page.id}"
    report = {"identity": {"status": "VERIFIED", "website": SITE},
              "pages": [{"id": page_id, "url": page.url, "content_sha256": page.content_sha256,
                         "captured_at": CAPTURED, "title": "Dining room"}],
              "queries": [{"id": "q1", "text": "Where can I stay near Portland and have breakfast?"}],
              "visibility": {"observations": [{"status": "MEASURED", "query_id": "q1",
                    "source_id": "o1", "measured_at": CAPTURED}]},
              "competitor_evidence": [{"id": "comp1", "status": "VERIFIED", "url": "https://another.example/inn",
                    "query_id": "q1", "provider_evidence_ids": ["o1:row:2"], "captured_at": CAPTURED,
                    "content_sha256": "a" * 64, "excerpt": "A nearby lodging property describes a daily "
                    "breakfast for guests as well as appropriate dining arrangements for visitors who need an early meal "
                    "before local outings."}],
              "recommendations": [{"id": "edit1", "method": "evidence_bound_llm", "page_url": page.url,
                    "section": "Dining room", "original_quote": QUOTE, "proposed_copy": COPY,
                    "placement": "Replace quoted text", "evidence_ids": [page_id],
                    "related_query_ids": ["q1"], "related_observation_ids": ["o1"]}]}
    return audit, report


def test_controlled_pairs_change_only_one_snapshot_and_persist_without_repeat():
    database = create_engine("sqlite://")
    Base.metadata.create_all(database)
    with Session(database) as db:
        audit, report = setup(db)
        store, budget, provider = Store(), Budget(), Provider()
        kwargs = dict(store=store, job_key=KEY, budget=budget, provider=provider)
        result = run_controlled_intervention(db, report, audit, **kwargs)
        assert result["status"] == "COMPLETE", result
        assert len(provider.prompts) == 4 == len(result["samples"])
        assert provider.prompts[0].replace(QUOTE, COPY) == provider.prompts[1]
        assert provider.prompts[0] == provider.prompts[3] and provider.prompts[1] == provider.prompts[2]
        assert [pair["citation_count"] for pair in result["paired_deltas"]] == [1, 1]
        assert all(sample["pawc"] == 0 for sample in result["samples"] if sample["condition"] == "original")
        second = run_controlled_intervention(db, report, audit, **kwargs)
        assert second == result and len(provider.prompts) == len(budget.settled) == 4


def test_missing_exact_same_query_evidence_cannot_spend():
    database = create_engine("sqlite://")
    Base.metadata.create_all(database)
    with Session(database) as db:
        audit, report = setup(db)
        report["competitor_evidence"][0]["query_id"] = "unrelated"
        assert build_plan(report, audit, job_key=KEY) is None


def test_ambiguous_paid_sample_cannot_be_replayed():
    database = create_engine("sqlite://")
    Base.metadata.create_all(database)
    with Session(database) as db:
        audit, report = setup(db)
        store, budget, provider = Store(), Budget(), Provider(fail_at=2)
        kwargs = dict(store=store, job_key=KEY, budget=budget, provider=provider)
        first = run_controlled_intervention(db, report, audit, **kwargs)
        second = run_controlled_intervention(db, report, audit, **kwargs)
        assert first["status"] == second["status"] == "BLOCKED"
        assert first["experiment_id"] == second["experiment_id"]
        assert len(first["samples"]) == len(second["samples"]) == 1
        assert len(provider.prompts) == 2 and len(budget.reserved) == 2 and len(budget.settled) == 1


def test_v2_tests_a_validated_same_page_alternate_without_upgrading_delivery():
    database = create_engine("sqlite://")
    Base.metadata.create_all(database)
    with Session(database) as db:
        audit, report = setup(db)
        recommendation = report["recommendations"][0]
        other_query = {"id": "q2", "text": "Where can I stay near Portland?"}
        report["queries"].append(other_query)
        report["visibility"]["observations"].append({
            "status": "MEASURED", "query_id": "q2", "source_id": "o2", "measured_at": CAPTURED,
        })
        report["quality"] = {"status": "INCOMPLETE_DRAFT", "issues": ["Two distinct pages still required."]}
        report["experimental_candidates"] = [{**recommendation, "id": "edit-alternate", "finding_id": "finding-alt",
                                               "placement": "Add after the quoted opening sentence.",
                                               "implementation": "Do not replace existing wording."}]
        report["experimental_findings"] = [{
            "id": "finding-alt", "page_url": recommendation["page_url"], "section": recommendation["section"],
            "observation": "The lodging detail belongs near the existing breakfast description.",
        }]
        recommendation.update(related_query_ids=["q2"], related_observation_ids=["o2"])
        prior = deepcopy(report)
        assert build_plan(report, audit, job_key=KEY) is None
        key = KEY.removesuffix("v1") + "v2"
        plan = build_plan(report, audit, job_key=key)
        assert plan["query_id"] == "q1" and plan["recommendation_id"] == "edit-alternate"
        assert plan["rewrite_plan"]["operation"] == "insert_after"
        assert QUOTE in plan["treatment"] and COPY in plan["treatment"]
        provider = Provider()
        result = run_controlled_intervention(
            db, report, audit, store=Store(), job_key=key, budget=Budget(), provider=provider,
        )
        assert result["status"] == "COMPLETE" and len(provider.prompts) == 4
        assert report == prior
        assert bind_selected_intervention(report, result)
        assert [row["id"] for row in report["recommendations"]] == ["edit-alternate"]
        assert [row["id"] for row in report["findings"]] == ["finding-alt"]
        assert report["quality"] == prior["quality"]
        invalid = deepcopy(prior)
        invalid["experimental_findings"].clear()
        assert build_plan(invalid, audit, job_key=key) is None



def test_followup_exports_same_paid_experiment_without_replaying(monkeypatch):
    import pytest
    from app.integration import semantic_research, controlled_intervention
    from app.integration.adapter import GeoResearchIntegrationAdapter
    from app.integration.business_versions import EXPERIMENT_REPAIR_VERSION, EXPERIMENT_BUSINESS_VERSION
    from app.integration.research_pipeline import (
        _business_research_result, _controlled_export_references, _checked_paired_parent,
        _preserve_paired_edit, ResearchPipelineBlocked,
    )
    from app.experiment import token_usage_profiler

    database = create_engine("sqlite://")
    Base.metadata.create_all(database)
    with Session(database) as db:
        audit, report = setup(db)
        store, budget, provider = Store(), Budget(), Provider()
        key = KEY.removesuffix("v1") + "v2"
        report["limitations"] = []
        cert = run_controlled_intervention(db, report, audit, store=store, job_key=key, budget=budget, provider=provider)
        assert cert["status"] == "COMPLETE"
        report["controlled_intervention"] = cert
        adapter = GeoResearchIntegrationAdapter(db, "", store=store)
        profile = {"source_profile_id": "inn", "source_profile_version": "v2", "property_id": audit.property_id}
        consent = {"invitation_id": "inv-tested", "submission_id": "sub", "scope_website": SITE}
        strategies, questions, baseline, intervention = _controlled_export_references(adapter, profile, report)
        prior = {**profile, "report_version": EXPERIMENT_REPAIR_VERSION, "audit_id": audit.id, "record_id": "prior",
                 "consent_evidence": consent, "report_evidence": report, "strategies": strategies["strategies"],
                 "question_set_reference": questions, "baseline_reference": baseline,
                 "controlled_intervention_reference": intervention}
        checkpoint = {"job_key": key, "result": prior, "experiment_id": cert["experiment_id"], "audit_id": audit.id}
        monkeypatch.setattr(token_usage_profiler, "active_outreach_budget", lambda: budget)
        budget.authorize_business_v3 = lambda: None
        budget.has_unsettled_provider = lambda: False
        budget.public_spending_summary = lambda: {}
        monkeypatch.setattr(controlled_intervention, "run_controlled_intervention",
                            lambda *args, **kwargs: pytest.fail("duplicate paid work"))
        monkeypatch.setattr(semantic_research, "recover_business_evidence", lambda *args, **kwargs: deepcopy(report))
        request = {"invitation_id": "inv-tested", "consent": consent}
        for _ in range(2):
            output = _business_research_result(
                adapter, profile, request, "v3", audit, key.removesuffix("v2") + "v3", store, {},
                report_version=EXPERIMENT_BUSINESS_VERSION, source_checkpoint=checkpoint,
            )
            assert output["experiment_id"] == cert["experiment_id"]
            result = output["result"]
            assert result["report_evidence"]["controlled_intervention"] == cert
            assert result["baseline_reference"] == baseline
            assert result["controlled_intervention_reference"] == intervention
            assert result["source_profile_version"] == "v3"
            assert store[baseline["record_id"]]["source_profile_version"] == "v2"
        from app.integration.business_versions import EXPERIMENT_REFINEMENT_VERSION
        final_checkpoint = {"job_key": key.removesuffix("v2") + "v3", "result": result,
                            "paired_source": checkpoint, "experiment_id": cert["experiment_id"], "audit_id": audit.id}
        for _ in range(2):
            final = _business_research_result(
                adapter, profile, request, "v4", audit, key.removesuffix("v2") + "v4", store, {},
                report_version=EXPERIMENT_REFINEMENT_VERSION, source_checkpoint=final_checkpoint,
            )["result"]
            assert final["report_evidence"]["controlled_intervention"] == cert
            assert final["baseline_reference"] == baseline
            assert final["controlled_intervention_reference"] == intervention
            assert final["prior_business_result_version"] == "v3"
        invalid = deepcopy(final_checkpoint)
        invalid["result"]["report_evidence"]["controlled_intervention"]["samples"][0]["answer"] = "tampered"
        with pytest.raises(ResearchPipelineBlocked, match="original paired experiment"):
            _business_research_result(
                adapter, profile, request, "v4", audit, key.removesuffix("v2") + "v4", store, {},
                report_version=EXPERIMENT_REFINEMENT_VERSION, source_checkpoint=invalid)
        changed = deepcopy(report)
        changed["recommendations"][0]["placement"] = "Replace a different paragraph"
        with pytest.raises(ResearchPipelineBlocked):
            _preserve_paired_edit(prior, changed, cert)
        sample = next(k for k in store if k.startswith("outreach-controlled-sample:"))
        store[sample]["answer"] = "different"
        with pytest.raises(ResearchPipelineBlocked):
            _checked_paired_parent(store, checkpoint)
        assert len(provider.prompts) == 4
