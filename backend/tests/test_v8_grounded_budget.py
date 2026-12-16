import hashlib
import unittest
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock, patch

from app.experiment.token_usage_profiler import OutreachProviderBudget, ProviderBudgetBlocked
from app.integration.business_versions import EXPERIMENT_DEPTH_FINAL_VERSION, EXPERIMENT_DEPTH_VERSION
from app.integration.grounded_expansion import expand_grounded
from app.integration.grounded_visibility import MODEL, PLATFORM_ID, _INSTRUCTIONS
from app.integration.visibility_quality import REPORT_SCHEMA, _digest


BASE = "outreach-v2:inv-fixture:revision"
KEY = BASE + ":" + EXPERIMENT_DEPTH_FINAL_VERSION
EXA_KEY = BASE + ":" + EXPERIMENT_DEPTH_VERSION
QUERIES = [{"id": "pet", "text": "Which inns allow dogs?", "category": "policy", "intent": "dogs",
            "evidence_ids": ["p1"]},
           {"id": "access", "text": "Which inns have accessible entry?", "category": "policy", "intent": "access",
            "evidence_ids": ["p2"]}]
IDENTITY = {"business_name": "Owl House", "website": "https://owl.example.org/", "status": "VERIFIED"}


class Store:
    def __init__(self):
        self.by_id = {}
        self.by_kind = {}

    def append(self, kind, record):
        if record["record_id"] not in self.by_id:
            snapshot = deepcopy(record)
            self.by_id[record["record_id"]] = snapshot
            self.by_kind.setdefault(kind, []).append(snapshot)

    def records(self, kind):
        return deepcopy(self.by_kind.get(kind, []))

    def get_record(self, key):
        return deepcopy(self.by_id.get(key))


def approved_budget(store, ceiling=None, key=KEY):
    budget = OutreachProviderBudget(store, key)
    if ceiling is not None:
        budget.authorize_exact_case_ceiling(ceiling)
    budget.authorize_business_v3()
    # The root pipeline owns the v7 lineage loader; model the inherited spend
    # independently from the two observed provider responses in this test.
    budget._inherited_provider_summary = {"reserved_or_accounted_usd": 1.90, "surfaces": {}}
    return budget


def frozen_report(store):
    prefix = "outreach-visibility:" + _digest(EXA_KEY)[:24]
    store.append("outreach_visibility_plan", {"record_id": prefix + ":plan", "queries": QUERIES,
                 "schema_version": REPORT_SCHEMA, "website": IDENTITY["website"]})
    rows = []
    for seq, query in enumerate(QUERIES, 1):
        sid = f"{prefix}:{seq}"
        record = {"record_id": sid, "source_id": sid, "query_id": query["id"], "platform_id": "exa",
                  "measurement_type": "search_result_placement", "provider_request_id": f"exa-{seq}",
                  "status": "MEASURED", "top_k": 5, "measured_at": "2026-12-17T12:00:00+00:00",
                  "results": [{"url": IDENTITY["website"]}], "reservation_sequence": seq}
        rows.append(record)
        store.append("observation", record)
        for event in ("reserve_search", "settle_search"):
            store.append("outreach_provider_budget", {"record_id": f"{sid}:{event}", "job_key": EXA_KEY,
                         "event": event, "sequence": seq, "visibility_query_id": query["id"], "provider": "exa"})
    return {"identity": IDENTITY, "queries": QUERIES, "visibility": {"observations": [
        {"query_id": q["id"], "platform_id": PLATFORM_ID, "target_resolution": "UNSAMPLED",
         "status": "UNAVAILABLE"} for q in QUERIES]}, "deep_study": {"expanded_discovery": {
        "protocol": "bounded-geo-depth/v1", "platform_id": "exa", "status": "COMPLETE",
        "queries": QUERIES, "observations": rows}}}


def grounded_fixture(seq):
    answer = "1. Owl House — Suitable lodging"
    return {"id": f"response-{seq}", "model": MODEL, "status": "completed", "created_at": 1797508800,
            "usage": {"input_tokens": 100, "output_tokens": 60}, "output": [
        {"type": "web_search_call", "status": "completed"},
        {"type": "message", "role": "assistant", "status": "completed",
         "content": [{"type": "output_text", "text": answer, "annotations": [{
             "type": "url_citation", "url": IDENTITY["website"], "start_index": 10, "end_index": len(answer)
         }]}]}]}


@patch.dict("os.environ", GEO_OUTREACH_OPENAI_WEB_MODEL=MODEL, GEO_OUTREACH_BUSINESS_V3_BUDGET_USD="2.00")
class TestFinalBudget(unittest.TestCase):
    def test_case_ceiling_does_not_change_default_or_earlier_revisions(self):
        store = Store()
        exact = approved_budget(store, "3.00")
        other = approved_budget(store, key=KEY.replace("inv-fixture", "inv-other"))
        self.assertTrue(exact.final_study_projection()["within_ceiling"])
        self.assertFalse(other.final_study_projection()["within_ceiling"])
        for amount in ("5.01", "0", "NaN", 3.00, "3e0", "3.001"):
            with self.assertRaises(ProviderBudgetBlocked):
                approved_budget(store, amount)
        with self.assertRaises(ProviderBudgetBlocked):
            approved_budget(store, "3.00", key=EXA_KEY)
        with self.assertRaises(ProviderBudgetBlocked):
            exact.authorize_exact_case_ceiling("4.00")

    def test_final_stage_rejects_extra_search_semantic_or_unbound_web_request(self):
        budget = approved_budget(Store(), "3.00")
        with self.assertRaises(ProviderBudgetBlocked):
            budget.reserve_search("exa", visibility_query_id="pet", visibility_sequence=1)
        with self.assertRaises(ProviderBudgetBlocked):
            budget.reserve_model(MODEL, [], 100, business_stage="analysis")
        with self.assertRaises(ProviderBudgetBlocked):
            budget.reserve_model(MODEL, [], 100, grounded_query_id="pet", grounded_sequence=1)
        budget.bind_final_grounded_queries(QUERIES)
        with self.assertRaises(ProviderBudgetBlocked):
            budget.reserve_model(MODEL, [{"content": _INSTRUCTIONS}, {"content": "paraphrased question"}], 100,
                                 grounded_query_id="pet", grounded_sequence=1)
        with self.assertRaises(ProviderBudgetBlocked):
            budget.bind_final_grounded_queries(list(reversed(QUERIES)))

    def test_exact_grounded_pair_and_controlled_rails(self):
        store = Store()
        report = frozen_report(store)
        original = deepcopy(report)
        budget = approved_budget(store, "3.00")
        provider = Mock()
        provider.run_grounded_recommendation.side_effect = [grounded_fixture(1), grounded_fixture(2)]
        call = lambda budget: expand_grounded(report, store=store, budget=budget, job_key=KEY,
                                             provider_getter=lambda: provider)
        self.assertEqual(call(approved_budget(store))["status"], "BLOCKED")
        first = call(budget)
        self.assertEqual(first["status"], "COMPLETE")
        self.assertEqual(first["queries"], QUERIES)
        self.assertEqual([r["target_resolution"] for r in first["observations"]],
                         ["VERIFIED_PRESENT", "VERIFIED_PRESENT"])
        self.assertEqual([c.kwargs["discovery_query"] for c in provider.run_grounded_recommendation.call_args_list],
                         [q["text"] for q in QUERIES])
        self.assertEqual(call(approved_budget(store, "3.00"))["observations"], first["observations"])
        self.assertEqual(provider.run_grounded_recommendation.call_count, 2)
        self.assertEqual(report, original)
        for i in range(4):
            sample = hashlib.sha256(str(i).encode()).hexdigest()
            seq = budget.reserve_model(MODEL, [{"content": "prompt"}], 1024, experiment_sample=sample)
            budget.settle_model(seq, MODEL, SimpleNamespace(prompt_tokens=100, completion_tokens=52))
        with self.assertRaises(ProviderBudgetBlocked):
            budget.reserve_model(MODEL, [], 100, experiment_sample="0" * 64)

    def test_drift_missing_source_and_unsettled_provider_do_not_replay(self):
        store = Store()
        report = frozen_report(store)
        bad = deepcopy(report)
        bad["deep_study"]["expanded_discovery"]["queries"][0]["text"] = "Different query?"
        # Caller cannot fix the altered expanded plan by rewriting the baseline.
        bad["queries"][0]["text"] = "Different query?"
        budget = approved_budget(store, "3.00")
        getter = Mock()
        invalid = expand_grounded(bad, store=store, budget=budget, job_key=KEY, provider_getter=getter)
        self.assertEqual(invalid["status"], "BLOCKED")
        getter.assert_not_called()
        provider = Mock()
        provider.run_grounded_recommendation.side_effect = TimeoutError
        activation = lambda: expand_grounded(report, store=store, budget=approved_budget(store, "3.00"),
                                              job_key=KEY, provider_getter=lambda: provider)
        self.assertEqual(activation()["status"], "PARTIAL")
        self.assertTrue(approved_budget(store, "3.00").has_unsettled_provider())
        self.assertEqual(activation()["status"], "BLOCKED")
        provider.run_grounded_recommendation.assert_called_once()


if __name__ == "__main__":
    unittest.main()
