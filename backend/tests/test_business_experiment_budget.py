"""Offline checks for the exact experiment revision and cumulative budget."""
from types import SimpleNamespace

import pytest

from app.experiment.token_usage_profiler import OutreachProviderBudget, ProviderBudgetBlocked
from test_business_report_visibility import Records

MODEL = "gpt-6-luna"
OLD = "outreach-v2:inv-same:business-v3"
NEW = OLD + "-experiment-v1"


def settle_web(budget, query, sequence):
    budget.settle_grounded_model(sequence, query, {
        "query_id": query, "provider_response_id": "resp_" + query, "model": MODEL,
        "web_tool_calls": 2, "provider_usage": {"input_tokens": 13000, "output_tokens": 300},
        "status": "UNAVAILABLE",
    })


def test_frozen_revision_carries_all_conservative_spend_and_preserves_sample_binding(monkeypatch):
    monkeypatch.setenv("GEO_OUTREACH_OPENAI_WEB_MODEL", MODEL)
    monkeypatch.setenv("GEO_OUTREACH_BUSINESS_V3_BUDGET_USD", "2")
    store = Records()
    old = OutreachProviderBudget(store, OLD)
    old.authorize_business_v3()
    for ordinal in range(1, 4):
        q = "old-" + str(ordinal)
        settle_web(old, q, old.reserve_model(MODEL, [], 1024, grounded_query_id=q, grounded_sequence=ordinal))

    budget = OutreachProviderBudget(store, NEW)
    budget.authorize_business_v3()
    budget.inherit_business_checkpoint(OLD)
    for ordinal in (2, 3):
        q = "gap-" + str(ordinal)
        settle_web(budget, q, budget.reserve_model(MODEL, [], 1024, grounded_query_id=q, grounded_sequence=ordinal))

    confirmed = budget.reserve_search("exa", visibility_query_id="gap-3", visibility_sequence=3)
    assert confirmed == 1
    assert budget.visibility_search_pending(confirmed, "gap-3")
    budget.settle_search("exa", 4)
    with pytest.raises(ProviderBudgetBlocked, match="unique planned query"):
        budget.reserve_search("exa", visibility_query_id="other", visibility_sequence=3)

    usage = SimpleNamespace(prompt_tokens=1000, completion_tokens=75)
    for ordinal in range(8):
        sample = f"{ordinal:064x}"
        sequence = budget.reserve_model(MODEL, [{"content": "frozen paired prompt"}], 1024, experiment_sample=sample)
        assert budget.experiment_sample_reservation(sample) == sequence
        assert budget.experiment_sample_pending(sequence, sample)
        budget.settle_model(sequence, MODEL, usage)
        assert not budget.experiment_sample_pending(sequence, sample)
    with pytest.raises(ProviderBudgetBlocked, match="authorized controlled plan"):
        budget.reserve_model(MODEL, [], 1024, experiment_sample="f" * 64)
    assert 1.827 < budget.committed_and_reserved_cost < 2.0
    summary = budget.public_spending_summary()
    assert summary["inherited_accounted_usd"] == 1.5
    assert summary["surfaces"]["openai_web_recommendations"]["responses_settled"] == 5
    assert summary["surfaces"]["openai_controlled_experiment"]["responses_settled"] == 8
    assert old.committed_and_reserved_cost == 1.5
    with pytest.raises(ProviderBudgetBlocked, match="invitation revision"):
        budget.inherit_business_checkpoint("outreach-v2:inv-different:business-v3")


def test_uncertain_prior_outcome_blocks_new_version(monkeypatch):
    monkeypatch.setenv("GEO_OUTREACH_OPENAI_WEB_MODEL", MODEL)
    store = Records()
    old = OutreachProviderBudget(store, OLD)
    old.authorize_business_v3()
    old.reserve_model(MODEL, [], 100, grounded_query_id="uncertain", grounded_sequence=1)
    with pytest.raises(ProviderBudgetBlocked, match="unresolved"):
        OutreachProviderBudget(store, NEW).inherit_business_checkpoint(OLD)


def test_second_experiment_revision_keeps_both_existing_ledgers(monkeypatch):
    monkeypatch.setenv("GEO_OUTREACH_OPENAI_WEB_MODEL", MODEL)
    store = Records()
    old = OutreachProviderBudget(store, OLD)
    old.authorize_business_v3()
    q = "old"
    settle_web(old, q, old.reserve_model(MODEL, [], 1024, grounded_query_id=q, grounded_sequence=1))
    pilot = OutreachProviderBudget(store, NEW)
    pilot.authorize_business_v3()
    pilot.inherit_business_checkpoint(OLD)
    q = "pilot"
    settle_web(pilot, q, pilot.reserve_model(MODEL, [], 1024, grounded_query_id=q, grounded_sequence=2))
    follow = OutreachProviderBudget(store, NEW.replace("-v1", "-v2"))
    follow.authorize_business_v3()
    follow.inherit_business_checkpoint(NEW, legacy_source_key=OLD)
    assert follow.committed_and_reserved_cost == 0.66
    assert follow.public_spending_summary()["surfaces"]["openai_web_recommendations"]["responses_settled"] == 2
    with pytest.raises(ProviderBudgetBlocked, match="invitation revision"):
        follow.inherit_business_checkpoint(NEW, legacy_source_key=OLD.replace("inv-same", "inv-other"))
