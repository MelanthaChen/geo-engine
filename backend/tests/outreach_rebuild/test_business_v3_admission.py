from copy import deepcopy

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.integration.durable_outreach import (
    get_job, metadata, submit, submit_business, submit_versioned, update,
)


def profile(invitation="inv-a"):
    site = "https://harbor.example/"
    recipient = "owner@harbor.example"
    return {
        "profile_id": "candidate-" + invitation, "profile_version": invitation,
        "profile_type": "business_company", "invitation_id": invitation,
        "invitation_recipient": recipient, "report_version": "business-v3",
        "identity": {"name": "Harbor Hotel", "website": site},
        "consent": {
            "status": "VERIFIED", "consent_id": "consent-" + invitation, "version": "v1",
            "research_scope": "public_website_analysis", "submission_id": "response-" + invitation,
            "scope_website": site, "research_interest": "YES", "research_authorization": "YES",
            "representative_email": recipient,
            "verified_identity": {"provider": "GOOGLE_FORMS_VERIFIED", "email": recipient, "response_id": "r1"},
        },
    }


@pytest.fixture
def db(monkeypatch):
    monkeypatch.setenv("GEO_OUTREACH_RESEARCH_ENABLED", "true")
    monkeypatch.setenv("GEO_OUTREACH_BUSINESS_DAILY_RUNS", "1")
    monkeypatch.delenv("GEO_OUTREACH_VISIBILITY_JOB_KEY", raising=False)
    engine = create_engine("sqlite:///:memory:")
    metadata.create_all(engine)
    with Session(engine) as session:
        yield session


def test_future_invitation_is_the_only_routine_job_and_replay_does_not_use_slot(db):
    key = "outreach-v2:inv-a:business-v3"
    body = profile()
    job = submit_business(db, key, body)
    assert job["job_id"] == key and job["status"] == "QUEUED"
    assert get_job(db, "outreach-v2:inv-a") is None
    assert submit_business(db, key, body) == job
    spoofed = deepcopy(body)
    spoofed["official_domain"] = "https://other.example"
    with pytest.raises(ValueError, match="exact public HTTPS"):
        submit_business(db, key, spoofed)
    with pytest.raises(ValueError, match="daily"):
        submit_business(db, "outreach-v2:inv-b:business-v3", profile("inv-b"))


def test_controlled_version_reuses_legacy_checkpoint_without_mutating_it(db):
    body = profile()
    legacy = dict(body)
    del legacy["report_version"]
    original = "outreach-v2:inv-a"
    submit(db, original, legacy)
    update(db, original, property_id=71, status="COMPLETED")
    prior = get_job(db, original)
    key = original + ":business-v3"
    with pytest.raises(ValueError, match="explicitly versioned"):
        submit_business(db, key, body)
    selector = dict(report_version="business-v3", invitation_id=body["invitation_id"],
                    submission_id=body["consent"]["submission_id"], profile_id=body["profile_id"],
                    website=body["identity"]["website"])
    job = submit_versioned(db, key, selector)
    assert job["job_id"] == key and job["status"] == "QUEUED"
    assert get_job(db, original) == prior
    assert submit_versioned(db, key, selector) == job
    with pytest.raises(ValueError, match="does not match"):
        submit_versioned(db, key, {**selector, "submission_id":"irrelevant"})


def test_experiment_revision_only_adopts_same_completed_v3(db, monkeypatch):
    monkeypatch.setenv("GEO_OUTREACH_BUSINESS_DAILY_RUNS", "3")
    original_key = "outreach-v2:inv-a"
    old_key = original_key + ":business-v3"
    new_key = original_key + ":business-v3-experiment-v1"
    body = profile()
    selector = dict(report_version="business-v3-experiment-v1", invitation_id=body["invitation_id"],
                    submission_id=body["consent"]["submission_id"], profile_id=body["profile_id"],
                    website=body["identity"]["website"])
    with pytest.raises(ValueError, match="completed original"):
        submit_versioned(db, new_key, selector)

    submit_business(db, old_key, body)
    with pytest.raises(ValueError, match="completed original"):
        submit_versioned(db, new_key, selector)
    update(db, old_key, property_id=71, audit_id=9, status="COMPLETED")
    before = get_job(db, old_key)
    with pytest.raises(ValueError, match="explicitly versioned"):
        submit_business(db, new_key, {**body, "report_version": selector["report_version"]})
    with pytest.raises(ValueError, match="does not match"):
        submit_versioned(db, new_key, {**selector, "submission_id": "unbound"})
    accepted = submit_versioned(db, new_key, selector)
    assert accepted["status"] == "QUEUED"
    assert submit_versioned(db, new_key, selector) == accepted
    assert get_job(db, old_key) == before

    future = {**profile("inv-next"), "report_version": selector["report_version"]}
    future_job = submit_business(db, "outreach-v2:inv-next:business-v3-experiment-v1", future)
    assert future_job["status"] == "QUEUED"
    assert get_job(db, "outreach-v2:inv-next:business-v3") is None


def test_v2_controlled_experiment_requires_exact_completed_v1(db, monkeypatch):
    monkeypatch.setenv("GEO_OUTREACH_BUSINESS_DAILY_RUNS", "3")
    base = "outreach-v2:inv-follow"
    current = profile("inv-follow")
    pilot = base + ":business-v3-experiment-v1"
    follow = base + ":business-v3-experiment-v2"
    selector = dict(report_version="business-v3-experiment-v2", invitation_id=current["invitation_id"],
                    submission_id=current["consent"]["submission_id"], profile_id=current["profile_id"],
                    website=current["identity"]["website"])
    with pytest.raises(ValueError, match="completed original"):
        submit_versioned(db, follow, selector)
    submit_business(db, pilot, {**current, "report_version": "business-v3-experiment-v1"})
    update(db, pilot, property_id=9, audit_id=12, status="COMPLETED")
    before = get_job(db, pilot)
    assert submit_versioned(db, follow, selector)["status"] == "QUEUED"
    assert get_job(db, pilot) == before


def test_same_invitation_revision_does_not_consume_another_admission(db):
    original = profile()
    pilot = "outreach-v2:inv-a:business-v3-experiment-v1"
    follow = "outreach-v2:inv-a:business-v3-experiment-v2"
    versioned = {**original, "report_version": "business-v3-experiment-v1"}
    submit_business(db, pilot, versioned)
    update(db, pilot, property_id=9, audit_id=12, status="COMPLETED")
    binding = {"report_version": "business-v3-experiment-v2", "invitation_id": original["invitation_id"],
               "profile_id": original["profile_id"], "website": original["identity"]["website"],
               "submission_id": original["consent"]["submission_id"]}
    assert submit_versioned(db, follow, binding)["status"] == "QUEUED"
    with pytest.raises(ValueError, match="daily"):
        submit_business(db, "outreach-v2:inv-new:business-v3", profile("inv-new"))


def test_refinement_cannot_start_a_new_participant(db):
    with pytest.raises(ValueError, match="existing authorized incomplete"):
        submit_business(db, "outreach-v2:inv-a:business-v3-experiment-v4",
                        {**profile(), "report_version": "business-v3-experiment-v4"})


def test_refinement_inherits_once_and_only_reserves_missing_stages(db, monkeypatch):
    from types import SimpleNamespace
    from app.experiment.token_usage_profiler import OutreachProviderBudget, ProviderBudgetBlocked
    from app.integration.durable_outreach import DurableStore
    store = DurableStore(db)
    root = "outreach-v2:inv-a:business-v3"
    v1, v2, v3, v4 = [root + "-experiment-v" + str(n) for n in range(1, 5)]
    for key, cost in zip([root, v1, v2, v3], [1.52, .326, .0007, .001]):
        for event in ("reserve", "settle"):
            row={"record_id": f"outreach-budget:{key}:model:1:{event}", "job_key": key, "sequence": 1,
                 "model": "gpt-6-luna", "event":event + "_model", "business_stage":"analysis"}
            row["worst_case_cost_usd" if event == "reserve" else "actual_cost_usd"] = cost
            store.append("outreach_provider_budget", row)
    def load():
        budget=OutreachProviderBudget(store, v4)
        budget.inherit_business_checkpoint(v3, paired_source_key=v2, pilot_source_key=v1, legacy_source_key=root)
        budget.authorize_business_v3()
        return budget
    model="gpt-6-luna"
    source=("https://directory.example/inn/123", "outreach-grounded:synthetic:2")
    monkeypatch.setenv("GEO_OUTREACH_BUSINESS_V3_BUDGET_USD", "1.85")
    with pytest.raises(ProviderBudgetBlocked, match="exceeded"):
        load().reserve_identity_contents(*source)
    monkeypatch.setenv("GEO_OUTREACH_BUSINESS_V3_BUDGET_USD", "2.00")
    b=load()
    assert b.committed_and_reserved_cost==pytest.approx(1.8477)
    with pytest.raises(ProviderBudgetBlocked):
        b.inherit_business_checkpoint(v3, paired_source_key="unrelated")
    with pytest.raises(ProviderBudgetBlocked):
        b.reserve_model(model, [], 2800, business_stage="analysis_correction")
    with pytest.raises(ProviderBudgetBlocked):
        b.reserve_model(model, [], 1024, experiment_sample="a"*64)
    with pytest.raises(ProviderBudgetBlocked):
        b.reserve_search("exa",visibility_query_id="q",visibility_sequence=1)
    i=b.reserve_identity_contents(*source)
    assert load().identity_contents_pending(i, *source)
    assert load().has_unsettled_provider()
    with pytest.raises(ProviderBudgetBlocked):
        load().reserve_identity_contents(*source)
    with pytest.raises(ProviderBudgetBlocked):
        load().identity_contents_pending(i, source[0], "different")
    with pytest.raises(ProviderBudgetBlocked):
        load().settle_identity_contents(i, 1, 0.25)
    with pytest.raises(ProviderBudgetBlocked):
        load().reserve_model(model, [], 2800, business_stage="analysis")
    load().settle_identity_contents(i, 1, .001)
    assert not load().identity_contents_pending(i, *source)
    with pytest.raises(ProviderBudgetBlocked):
        load().reserve_identity_contents(*source)
    for stage in ("analysis","analysis_correction"):
        seq = load().reserve_model(model, [], 2800, business_stage=stage)
        load().settle_model(seq, model, SimpleNamespace(prompt_tokens=3000,completion_tokens=1000))
        with pytest.raises(ProviderBudgetBlocked):
            load().reserve_model(model, [], 2800, business_stage=stage)
    summary=load().public_spending_summary()
    assert summary["reserved_or_accounted_usd"] < 1.8726
    assert not summary["unresolved_provider_usage"]
    assert summary["surfaces"]["exa_contents"]["responses_settled"]==1
    assert summary["surfaces"]["exa_search"]["responses_settled"]==0
    assert summary["surfaces"]["openai_semantic"]["responses_settled"]==6


def test_extended_study_cannot_enter_as_routine_or_without_exact_v4(db):
    revision = "business-v3-experiment-v5"
    body = profile()
    key = "outreach-v2:inv-a:" + revision
    selector = {"report_version": revision, "invitation_id": body["invitation_id"],
                "submission_id": body["consent"]["submission_id"], "profile_id": body["profile_id"],
                "website": body["identity"]["website"]}
    with pytest.raises(ValueError, match="existing authorized"):
        submit_business(db, key, {**body, "report_version": revision})
    with pytest.raises(ValueError, match="completed original"):
        submit_versioned(db, key, selector)


def test_extended_study_inherits_every_settled_revision_once_and_bounds_new_work(db, monkeypatch):
    from app.experiment.token_usage_profiler import OutreachProviderBudget, ProviderBudgetBlocked
    from app.integration.durable_outreach import DurableStore
    from app.integration.research_depth import budget_projection

    store = DurableStore(db)
    legacy = "outreach-v2:inv-a:business-v3"
    v1, v2, v3, v4, v5 = [legacy + "-experiment-v" + str(n) for n in range(1, 6)]
    for key, cost in zip((legacy, v1, v2, v3, v4), (1.52, .326, .0007, .001, .0016)):
        for event in ("reserve", "settle"):
            row = {"record_id": f"outreach-budget:{key}:model:1:{event}", "job_key": key, "sequence": 1,
                   "model": "gpt-6-luna", "event": event + "_model", "business_stage": "analysis"}
            row["worst_case_cost_usd" if event == "reserve" else "actual_cost_usd"] = cost
            store.append("outreach_provider_budget", row)
    b = OutreachProviderBudget(store, v5)
    with pytest.raises(ProviderBudgetBlocked, match="exact earlier analysis"):
        b.inherit_business_checkpoint(v4, analysis_source_key=v2)
    b.inherit_business_checkpoint(v4, analysis_source_key=v3, paired_source_key=v2,
                                  pilot_source_key=v1, legacy_source_key=legacy)
    b.authorize_business_v3()
    assert b.committed_and_reserved_cost == pytest.approx(1.8493)
    p = budget_projection(b)
    assert p["scope_fits"] and p["optional_live_extra_allocation_usd"] > .2
    monkeypatch.setenv("GEO_OUTREACH_BUSINESS_V3_BUDGET_USD", "1.85")
    b.authorize_business_v3()
    assert not budget_projection(b)["scope_fits"]


def test_corrected_depth_has_exact_v5_predecessor_and_keeps_entire_prior_budget(db):
    from app.experiment.token_usage_profiler import OutreachProviderBudget, ProviderBudgetBlocked
    from app.integration.durable_outreach import DurableStore
    key = "outreach-v2:inv-a:business-v3"
    v1, v2, v3, v4, v5, v6 = [key + "-experiment-v" + str(i) for i in range(1, 7)]
    store = DurableStore(db)
    for previous, cost in zip((key, v1, v2, v3, v4, v5), (1.52,.326,.0007,.001,.0016,.015)):
        for event in ("reserve", "settle"):
            er = {"record_id": f"outreach-budget:{previous}:model:1:{event}", "job_key": previous,
                  "event": event + "_model", "sequence": 1, "model": "gpt-6-luna", "business_stage": "analysis"}
            er["worst_case_cost_usd" if event == "reserve" else "actual_cost_usd"] = cost
            store.append("outreach_provider_budget", er)
    budget = OutreachProviderBudget(store,v6)
    with pytest.raises(ProviderBudgetBlocked, match="exact extended"):
        budget.inherit_business_checkpoint(v4, refinement_source_key=v4)
    budget.inherit_business_checkpoint(v5, refinement_source_key=v4, analysis_source_key=v3,
                                       paired_source_key=v2, pilot_source_key=v1, legacy_source_key=key)
    budget.authorize_business_v3()
    assert budget.committed_and_reserved_cost == pytest.approx(1.8643)
    with pytest.raises(ValueError, match="existing authorized"):
        submit_business(db, v6, {**profile(), "report_version": "business-v3-experiment-v6"})


def test_source_locked_check_rejects_unrelated_lineage_and_keeps_every_settled_amount(db):
    from app.experiment.token_usage_profiler import OutreachProviderBudget, ProviderBudgetBlocked
    from app.integration.durable_outreach import DurableStore
    key = "outreach-v2:inv-a:business-v3"
    v1,v2,v3,v4,v5,v6,v7 = [key + "-experiment-v" + str(i) for i in range(1,8)]
    store = DurableStore(db)
    for version,cost in zip((key,v1,v2,v3,v4,v5,v6),(1.52,.326,.0007,.001,.0016,.0155,.002)):
        for event in ("reserve","settle"):
            er = {"record_id":f"outreach-budget:{version}:model:1:{event}","job_key":version,
                  "event":event+"_model","sequence":1,"model":"gpt-6-luna","business_stage":"analysis"}
            er["worst_case_cost_usd" if event=="reserve" else "actual_cost_usd"] = cost
            store.append("outreach_provider_budget",er)
    budget=OutreachProviderBudget(store,v7)
    with pytest.raises(ProviderBudgetBlocked,match="exact settled"):
        budget.inherit_business_checkpoint(v6,depth_source_key=v4)
    budget.inherit_business_checkpoint(v6,depth_source_key=v5,refinement_source_key=v4,analysis_source_key=v3,
                                       paired_source_key=v2,pilot_source_key=v1,legacy_source_key=key)
    budget.authorize_business_v3()
    assert budget.committed_and_reserved_cost == pytest.approx(1.8668)
    with pytest.raises(ValueError,match="existing authorized"):
        submit_business(db,v7,{**profile(),"report_version":"business-v3-experiment-v7"})


def test_reviewed_final_funding_is_exact_and_other_enrolments_keep_default(db):
    from app.experiment.token_usage_profiler import OutreachProviderBudget, ProviderBudgetBlocked
    from app.integration.durable_outreach import DurableStore
    root = "outreach-v2:inv-a:business-v3"
    store = DurableStore(db)
    versions = [root] + [root + "-experiment-v" + str(i) for i in range(1,8)]
    for key,cost in zip(versions,[1.52,.326,.0007,.001,.0016,.0155,.0006,.000626]):
        for event in ("reserve","settle"):
            entry = {"record_id":f"outreach-budget:{key}:model:1:{event}","job_key":key,"sequence":1,
                     "event":event+"_model","model":"gpt-6-luna","business_stage":"analysis"}
            entry["worst_case_cost_usd" if event=="reserve" else "actual_cost_usd"] = cost
            store.append("outreach_provider_budget",entry)
    final=OutreachProviderBudget(store,root+"-experiment-v8")
    with pytest.raises(ProviderBudgetBlocked):
        final.inherit_reviewed_study_chain(versions[:-1]+[versions[-2]])
    final.inherit_reviewed_study_chain(versions)
    final.authorize_exact_case_ceiling("3.00")
    final.authorize_business_v3()
    assert final.committed_and_reserved_cost == pytest.approx(1.866026)
    assert final.public_spending_summary()["configured_ceiling_usd"]==3.0
    other=OutreachProviderBudget(store,"outreach-v2:inv-other:business-v3-experiment-v3")
    other.authorize_business_v3()
    assert other.public_spending_summary()["configured_ceiling_usd"]==2.0
    with pytest.raises(ValueError,match="existing authorized"):
        submit_business(db,root+"-experiment-v8",{**profile(),"report_version":"business-v3-experiment-v8"})


def test_single_grounded_recheck_inherits_only_exact_parent_funding(db, monkeypatch):
    import json
    from sqlalchemy import select
    from app.integration import research_final
    from app.integration.business_versions import EXPERIMENT_DEPTH_FINAL_VERSION, EXPERIMENT_GROUNDED_RETRY_VERSION
    from app.integration.durable_outreach import _admit_v3, job_table

    original = profile()
    old, new = EXPERIMENT_DEPTH_FINAL_VERSION, EXPERIMENT_GROUNDED_RETRY_VERSION
    base = "outreach-v2:inv-a:"
    source_result = {"report_version": old, "record_id": "frozen-research"}
    calls = []
    monkeypatch.setattr(research_final, "validate_grounded_retry_source", calls.append)
    _admit_v3(db, base + old, {**original, "report_version": old,
                             "_case_budget_ceiling_usd": "3.00"}, mode="controlled")
    update(db, base + old, status="COMPLETED", property_id=12, result=json.dumps(source_result))
    original_job = get_job(db, base + old)
    selector = {"report_version": new, "invitation_id": original["invitation_id"],
                "profile_id": original["profile_id"], "submission_id": original["consent"]["submission_id"],
                "website": original["identity"]["website"]}
    with pytest.raises(ValueError, match="discretionary"):
        submit_versioned(db, base + new, {**selector, "case_budget_ceiling_usd": "3.01"})
    with pytest.raises(ValueError, match="existing authorized"):
        submit_business(db, base + new, {**original, "report_version": new})
    with pytest.raises(ValueError, match="does not match"):
        submit_versioned(db, base + new, {**selector, "submission_id": "different"})
    assert submit_versioned(db, base + new, selector)["status"] == "QUEUED"
    assert calls == [source_result]
    persisted = json.loads(db.scalar(select(job_table.c.profile).where(job_table.c.id == base + new)))
    assert persisted["_case_budget_ceiling_usd"] == "3.00"
    assert persisted["consent"] == original["consent"]
    assert get_job(db, base + old) == original_job
