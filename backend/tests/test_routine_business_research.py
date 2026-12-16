from copy import deepcopy
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.experiment.token_usage_profiler import OutreachProviderBudget, ProviderBudgetBlocked
from app.integration.business_versions import ROUTINE_BUSINESS_VERSION
from app.integration.durable_outreach import metadata, submit_business, submit_versioned
from app.integration.routine_business import freeze_discovery_plan, run_routine_business_research
from test_business_report_visibility import Exa, Records, doc
from test_business_semantic_research import ENV, SemanticProvider, case
from test_grounded_visibility import Provider, TRUSTED

KEY = "outreach-v2:inv-independent:" + ROUTINE_BUSINESS_VERSION


def enable(monkeypatch, *, cap="2.00"):
    for key, val in ENV.items():
        monkeypatch.setenv(key, val)
    monkeypatch.setenv("GEO_OUTREACH_RESEARCH_ENABLED", "true")
    monkeypatch.setenv("GEO_OUTREACH_BUSINESS_V3_BUDGET_USD", cap)


def case_with_extra():
    discovery, understood, text = case()
    understood["queries"].extend([
        {"text": "Which places near Example Harbor, Maine offer quiet reading areas?", "kind": "amenity",
         "intent": "quiet reading spaces", "page_id": "p1", "anchor": "quiet reading areas",
         "quote": "Guest rooms have private baths and quiet reading areas."},
        {"text": "Where can I find a dining room near Example Harbor, Maine?", "kind": "service",
         "intent": "dedicated dining room", "page_id": "p2", "anchor": "dining room",
         "quote": "Breakfast is served every morning in the dining room."},
    ])
    return discovery, understood, text


def test_new_authorized_routine_measures_original_and_expanded_once(monkeypatch):
    enable(monkeypatch)
    discovery, understood, text = case_with_extra()
    sem, ground, store = SemanticProvider(understood, text), Provider(TRUSTED), Records()
    exa = Exa([[doc(2, "Owl House Inn", "https://owls.example.com/")]] * 3 + [[], [
        doc(4, "Owl House Inn", "https://owls.example.com/breakfast")]])
    monkeypatch.setattr("app.integration.semantic_research.collect_competitor_pages", lambda *a, **k: [])
    kwargs = dict(db=None, audit=SimpleNamespace(id=51, pages=[]), store=store, job_key=KEY,
                  search_provider=exa, grounded_provider=ground, semantic_provider=sem,
                  citation_fetcher=lambda _: None)
    result = run_routine_business_research(discovery, budget=OutreachProviderBudget(store, KEY), **kwargs)
    old = deepcopy(result)
    assert run_routine_business_research(discovery, budget=OutreachProviderBudget(store, KEY), **kwargs) == old
    assert len(ground.calls) == len(exa.queries) == 5
    assert len(sem.calls) >= 2
    assert not result["provider_budget"]["unresolved_provider_usage"]
    assert result["routine_study"]["status"] == "COMPLETE"
    assert len([row for row in result["visibility"]["observations"] if row["status"] == "MEASURED"]) == 6
    extra = result["deep_study"]["expanded_discovery"]
    grounds = result["final_study"]["expanded_grounded"]
    assert extra["status"] == grounds["status"] == "COMPLETE"
    assert len(extra["observations"]) == len(grounds["observations"]) == 2
    assert sum(row["target_appeared"] is True for row in extra["observations"]) == 1
    assert not set(row["source_id"] for row in extra["observations"]) & {
        row.get("source_id") for row in result["visibility"]["observations"]}
    assert result["provider_budget"]["surfaces"]["exa_search"]["responses_settled"] == 5


def test_optional_discovery_is_omitted_under_tight_budget_and_cannot_be_injected(monkeypatch):
    enable(monkeypatch, cap="0.60")
    store = Records()
    budget = OutreachProviderBudget(store, KEY)
    budget.authorize_business_v3()
    questions = [{"id": f"q{i}", "text": f"Exact question {i}", "intent": f"intent {i}",
                  "evidence_ids": ["p1"]} for i in range(1, 6)]
    args = dict(store=store, job_key=KEY, budget=budget, identity={"status": "VERIFIED"},
                pages=[{"id": "p1"}], original=questions[:3], proposed=questions)
    chosen, reason = freeze_discovery_plan(**args)
    assert chosen == questions[:3] and "allocation" in reason
    budget.bind_routine_queries(chosen)
    with pytest.raises(ProviderBudgetBlocked, match="frozen query"):
        budget.reserve_search("exa", visibility_query_id="q4", visibility_sequence=1)
    with pytest.raises(ProviderBudgetBlocked, match="frozen query"):
        budget.reserve_model("gpt-6-luna", [{"content": "system"}, {"content": "changed"}], 1024,
                             grounded_query_id="q1", grounded_sequence=1)
    assert not store.records("outreach_provider_budget")


def test_new_routine_job_cannot_be_started_as_admin_revision(monkeypatch):
    enable(monkeypatch)
    database = create_engine("sqlite://")
    metadata.create_all(database)
    site, email = "https://independent.example.com", "staff@independent.example.com"
    profile = {"profile_id": "candidate-independent", "profile_version": "inv-independent",
        "report_version": ROUTINE_BUSINESS_VERSION, "invitation_id": "inv-independent",
        "invitation_recipient": email, "identity": {"name": "Independent Example", "website": site},
        "consent": {"status": "VERIFIED", "consent_id": "consent-independent", "version": "v1", "research_scope": "public_website_analysis",
            "representative_email": email, "submission_id": "sub-independent", "scope_website": site,
            "research_interest": "YES", "research_authorization": "YES",
            "verified_identity": {"provider": "GOOGLE_FORMS_VERIFIED", "email": email, "response_id": "external-form-1"}}}
    with Session(database) as db:
        blocked = deepcopy(profile)
        blocked["consent"]["research_authorization"] = "NO"
        with pytest.raises(ValueError):
            submit_business(db, KEY, blocked)
        job = submit_business(db, KEY, profile)
        assert submit_business(db, KEY, profile) == job and job["status"] == "QUEUED"
        with pytest.raises(ValueError, match="only accepts new"):
            submit_versioned(db, KEY, {"report_version": ROUTINE_BUSINESS_VERSION, "invitation_id": "inv-independent",
                "submission_id": "sub-independent", "profile_id": "candidate-independent", "website": site})


def test_routine_resumes_saved_analysis_and_runs_real_shared_pair_executor(monkeypatch):
    from app.core.database import Base
    from app.integration.controlled_intervention import _hash
    from app.integration.routine_business import FOUNDATION
    from test_controlled_intervention import setup, QUOTE
    from test_deep_business_study import Provider as PairedProvider

    enable(monkeypatch)
    database = create_engine("sqlite://")
    Base.metadata.create_all(database)
    store, pairs = Records(), PairedProvider()
    with Session(database) as db:
        audit, evidence = setup(db)
        evidence["identity"]["business_name"] = "Sample Inn"
        evidence["visibility"]["observations"][0]["platform_id"] = "exa"
        evidence["queries"][0]["intent"] = "breakfast"
        candidate = evidence["recommendations"][0]
        candidate["measurement_facts"] = [{"page_id": evidence["pages"][0]["id"],
            "quote": QUOTE.removesuffix("."), "id": "dining"}]
        # Second editorial option lacks an exact experiment context. It
        # isn't allowed to consume samples or claim a completed measurement.
        other = deepcopy(candidate)
        other.update(id="other", page_url="https://test.example/other")
        evidence["recommendations"].append(other)
        evidence.update(findings=[], semantic_analysis={"status": "VALIDATED"},
                        research_progress={}, quality={"issues": [], "status": "READY_FOR_ADMIN_REVIEW"},
                        deep_study={"expanded_discovery": {"status": "NOT_RUN", "queries": [], "observations": []}},
                        final_study={"expanded_grounded": {"status": "NOT_RUN", "queries": [], "observations": []}})
        discovery = {"identity": evidence["identity"], "pages": [{**evidence["pages"][0], "text": QUOTE}]}
        store.append("outreach_routine_foundation", {"record_id": FOUNDATION + _hash(KEY)[:24], "report": evidence,
                                                   "audit_id": audit.id})
        kwargs = dict(db=db, audit=audit, job_key=KEY, store=store, semantic_provider=object(), sample_provider=pairs)
        report = run_routine_business_research(discovery, budget=OutreachProviderBudget(store, KEY), **kwargs)
        completed = [r for r in report["deep_study"]["evaluations"] if r["status"] == "COMPLETE"]
        assert [(r["recommendation_id"], len(r["samples"])) for r in completed] == [(candidate["id"], 4)]
        assert len(pairs.prompts) == 4
        assert report["research_progress"]["controlled_intervention"] == "COMPLETE"
        assert "NOT_RUN" == report["final_study"]["competitive_evaluation"]["status"]
        assert run_routine_business_research(discovery, budget=OutreachProviderBudget(store, KEY), **kwargs) == report
        assert len(pairs.prompts) == 4


def test_uncertain_routine_charge_stops_without_retransmission(monkeypatch):
    enable(monkeypatch)
    discovery, understood, text = case_with_extra()
    sem, ground, store = SemanticProvider(understood, text), Provider(TRUSTED), Records()
    exa = Exa([TimeoutError("ambiguous provider outcome")])
    monkeypatch.setattr("app.integration.semantic_research.collect_competitor_pages", lambda *a, **k: [])
    kwargs = dict(db=None, audit=SimpleNamespace(id=20, pages=[]), store=store, job_key=KEY,
                  search_provider=exa, grounded_provider=ground, semantic_provider=sem,
                  citation_fetcher=lambda _: None)
    for _ in range(2):
        report = run_routine_business_research(discovery, budget=OutreachProviderBudget(store, KEY), **kwargs)
        assert report["routine_study"]["status"] == "BLOCKED"
        assert report["quality"]["status"] == "INCOMPLETE_DRAFT"
    assert len(exa.queries) == 1
    assert len(ground.calls) == 5
    assert len(sem.calls) == 1
