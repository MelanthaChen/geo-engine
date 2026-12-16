import unittest
from copy import deepcopy
from unittest.mock import Mock, patch

from app.experiment.token_usage_profiler import OutreachProviderBudget, ProviderBudgetBlocked
from app.integration.business_versions import EXPERIMENT_DEPTH_FINAL_VERSION, EXPERIMENT_GROUNDED_RETRY_VERSION
from app.integration.grounded_expansion import expand_grounded
from app.integration.grounded_visibility import MODEL
from app.integration.research_final import retry_failed_grounded, validate_grounded_retry_source
from test_v8_grounded_budget import BASE, KEY, QUERIES, Store, approved_budget, frozen_report, grounded_fixture

RETRY_KEY = BASE + ":" + EXPERIMENT_GROUNDED_RETRY_VERSION


@patch.dict("os.environ", GEO_OUTREACH_OPENAI_WEB_MODEL=MODEL, GEO_OUTREACH_BUSINESS_V3_BUDGET_USD="2.00")
class TestGroundedRetry(unittest.TestCase):
    def setUp(self):
        env = patch.dict("os.environ", GEO_OUTREACH_OPENAI_WEB_MODEL=MODEL, GEO_OUTREACH_BUSINESS_V3_BUDGET_USD="2.00")
        env.start()
        self.addCleanup(env.stop)
        self.store = Store()
        report = frozen_report(self.store)
        report.update(quality={"status": "READY_FOR_ADMIN_REVIEW"}, pages=[])
        failed = grounded_fixture(2)
        failed.update(status="incomplete", incomplete_details={"reason": "max_output_tokens"})
        old_provider = Mock()
        old_provider.run_grounded_recommendation.side_effect = [grounded_fixture(1), failed]
        live = expand_grounded(report, budget=approved_budget(self.store, "3.00"),
                               store=self.store, job_key=KEY, provider_getter=lambda: old_provider)
        self.assertEqual(live["status"], "PARTIAL", live.get("reason"))
        report["final_study"] = {"status": live["status"], "expanded_grounded": live,
                                 "competitive_evaluation": {"status": "NOT_RUN"}}
        self.prior = {"record_id": "prior-result", "report_version": EXPERIMENT_DEPTH_FINAL_VERSION,
                      "report_evidence": report}
        self.store.append("research_result", self.prior)
        self.discovery = {"identity": report["identity"], "pages": []}
        self.provider = Mock()
        self.provider.run_grounded_recommendation.return_value = grounded_fixture(3)

    def budget(self, cap="3.00"):
        budget = OutreachProviderBudget(self.store, RETRY_KEY)
        if cap is not None:
            budget.authorize_exact_case_ceiling(cap)
        budget.authorize_business_v3()
        budget._inherited_provider_summary = {"reserved_or_accounted_usd": 2.186026, "surfaces": {}}
        return budget

    def run_retry(self, budget=None, prior=None):
        return retry_failed_grounded(prior or self.prior, self.discovery, db=None, audit=None, store=self.store,
                                     job_key=RETRY_KEY, budget=budget or self.budget(),
                                     provider_getter=lambda: self.provider)

    def test_only_failed_exact_query_becomes_active_original_attempt_is_retained(self):
        original = deepcopy(self.prior)
        old = original["report_evidence"]["final_study"]["expanded_grounded"]["observations"]
        final = self.run_retry()["final_study"]
        live = final["expanded_grounded"]
        self.assertEqual(live["status"], "COMPLETE")
        self.assertEqual(live["observations"][0], old[0])
        self.assertEqual(live["attempt_history"], [old[1]])
        self.assertEqual(live["observations"][1]["prior_attempt_id"], old[1]["record_id"])
        self.assertNotEqual(live["observations"][1]["record_id"], old[1]["record_id"])
        self.assertEqual(self.prior, original)
        call = self.provider.run_grounded_recommendation.call_args
        self.assertEqual(call.kwargs["discovery_query"], QUERIES[1]["text"])
        self.assertEqual(call.kwargs["max_tokens"], 1536)
        self.assertEqual(self.run_retry()["final_study"], final)
        self.provider.run_grounded_recommendation.assert_called_once()
        self.assertAlmostEqual(self.budget().committed_and_reserved_cost, 2.346026)

    def test_incomplete_is_failed_with_diagnostics_not_absence(self):
        fail = grounded_fixture(3)
        fail.update(status="incomplete", incomplete_details={"reason": "max_output_tokens"})
        self.provider.run_grounded_recommendation.return_value = fail
        live = self.run_retry()["final_study"]["expanded_grounded"]
        self.assertEqual(live["status"], "PARTIAL", live.get("reason"))
        row = live["observations"][1]
        self.assertIsNone(row["target_appeared"])
        self.assertEqual(row["target_resolution"], "FAILED")
        self.assertEqual(row["response_diagnostics"]["incomplete_reason"], "max_output_tokens")
        self.assertEqual(len(live["attempt_history"]), 1)
        self.assertFalse(self.budget().has_unsettled_provider())

    def test_wrong_failure_and_provider_settlement_do_not_qualify(self):
        bad = deepcopy(self.prior)
        bad["report_evidence"]["final_study"]["expanded_grounded"]["observations"][1]["status"] = "MEASURED"
        with self.assertRaisesRegex(ValueError, "one failed"):
            validate_grounded_retry_source(bad)
        _, row = validate_grounded_retry_source(self.prior)
        self.store.by_id[row["record_id"]]["provider_response_id"] = "mismatched"
        with self.assertRaisesRegex(ValueError, "not corroborated"):
            self.run_retry()
        self.provider.run_grounded_recommendation.assert_not_called()

    def test_budget_denial_preserves_original_no_artificial_attempt(self):
        final = self.run_retry(self.budget(cap=None))["final_study"]
        self.assertEqual(final["expanded_grounded"], self.prior["report_evidence"]["final_study"]["expanded_grounded"])
        self.assertEqual(final["grounded_retry"]["status"], "BLOCKED")
        self.provider.run_grounded_recommendation.assert_not_called()

    def test_timeout_leaves_full_hold_and_cannot_be_retried_automatically(self):
        self.provider.run_grounded_recommendation.side_effect = TimeoutError
        self.assertEqual(self.run_retry()["final_study"]["grounded_retry"]["status"], "BLOCKED")
        self.assertTrue(self.budget().has_unsettled_provider())
        self.assertEqual(self.run_retry()["final_study"]["grounded_retry"]["status"], "BLOCKED")
        self.provider.run_grounded_recommendation.assert_called_once()

    def test_other_operations_are_denied_on_the_retry_ledger(self):
        budget = self.budget()
        with self.assertRaises(ProviderBudgetBlocked):
            budget.reserve_search("exa")
        budget.bind_grounded_retry(QUERIES[1], "short", "prior-attempt")
        with self.assertRaises(ProviderBudgetBlocked):
            budget.reserve_model(MODEL, [], 500, business_stage="analysis")
        with self.assertRaises(ProviderBudgetBlocked):
            budget.reserve_model(MODEL, [], 500, experiment_sample="a" * 64)
        with self.assertRaises(ProviderBudgetBlocked):
            budget.reserve_model(MODEL, [{"content": "short"}, {"content": QUERIES[0]["text"]}], 1536,
                                 grounded_query_id=QUERIES[0]["id"], grounded_sequence=1)


if __name__ == "__main__":
    unittest.main()
