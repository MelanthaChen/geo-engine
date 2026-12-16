"""Focused offline tests for two-source revision and no-repeat baseline."""
from copy import deepcopy
import unittest

from app.integration.evidence_recovery import V2_RELEASE_VERSION, recover_business_evidence
from app.integration.focused_analysis import check_assignment_outputs, repair_assignments
from app.integration.grounded_visibility import _listing_snapshot, adjudicate_archived_observation
from app.integration.visibility_quality import _scope_pages
from test_business_evidence_recovery import NEW as PILOT, build_source, listing
from test_business_semantic_research import case


REPAIR = "outreach-v2:inv-fixture:" + V2_RELEASE_VERSION


class FocusedRepairTests(unittest.TestCase):
    def test_completed_v1_reuse_is_not_a_new_baseline_even_when_v1_added_no_provider_requests(self):
        store, discovery, legacy, rows = build_source()
        pilot = recover_business_evidence(discovery, store=store, job_key=PILOT,
                                         source_checkpoint=legacy, citation_fetcher=listing)
        pilot_result = {"record_id": "research-result:fixture:business-v3-experiment-v1",
                        "report_version": "business-v3-experiment-v1", "audit_id": legacy["audit_id"],
                        "consent_evidence": legacy["result"]["consent_evidence"], "report_evidence": pilot}
        store.append("research_result_export", pilot_result)
        source = {"job_key": PILOT, "result": pilot_result, "audit_id": legacy["audit_id"], "legacy_source": legacy}
        recovered = recover_business_evidence(discovery, store=store, job_key=REPAIR,
                                             source_checkpoint=source, citation_fetcher=listing)
        self.assertEqual(recovered["recovery"]["grounded_reused"], 3)
        self.assertEqual(recovered["recovery"]["grounded_resolved"], 3)
        self.assertEqual(len(store.records("outreach_provider_budget")), 8)
        self.assertEqual([row["target_position"] for row in rows], [None, None, None])
        self.assertEqual(recovered["analysis_repair"]["scope"], "PRESERVED_BASELINE_DISTINCT_FOCUS_PAGES")

    def test_focused_planner_binds_two_distinct_supported_pages_and_checks_model_assignment(self):
        discovery, _, _ = case()
        query = [
            {"id": "breakfast", "text": "Which stays offer breakfast?", "intent": "breakfast", "evidence_ids": ["p2"]},
            {"id": "private-baths", "text": "Which stays provide private baths?", "intent": "private baths", "evidence_ids": ["p1"]},
        ]
        observations = [{"query_id": item["id"], "status": "MEASURED", "source_id": "real-" + item["id"],
                         "target_resolution": "VERIFIED_PRESENT"} for item in query]
        competitors = [{"id": "proof", "query_id": "private-baths", "status": "VERIFIED",
                        "provider_evidence_ids": ["citation"]}]
        chosen = repair_assignments(_scope_pages(discovery), query, observations, competitors, discovery["identity"])
        self.assertEqual([item["page_id"] for item in chosen], ["p1", "p2"])
        self.assertTrue(all(item["original_quotes"] for item in chosen))
        current = chosen[0]
        valid_finding = {"id": "check", "query_ids": [current["query_id"]],
                         "evidence_refs": current["measured_observation_ids"] + current["competitor_evidence_ids"]}
        wrong = {"finding_id": "check", "page_id": current["page_id"], "section": "Homepage", "existing_quote": "none"}
        good = {**wrong, "section": current["section"], "existing_quote": current["original_quotes"][0]}
        result, diag = check_assignment_outputs({"findings": [valid_finding], "improvements": [wrong, good]}, chosen)
        self.assertEqual(result["improvements"], [good])
        self.assertEqual(diag[0]["code"], "NOT_ASSIGNED_FIRST_PARTY_SECTION")

    def test_linked_entity_failure_is_preserved_as_unresolved_with_explicit_diagnostic(self):
        store, discovery, _, rows = build_source()
        before = deepcopy(rows[0])
        item = adjudicate_archived_observation(rows[0], discovery["identity"], store=store, job_key=REPAIR,
                 citation_fetcher=lambda _: {"failure": "ROBOTS_POLICY_UNAVAILABLE_OR_RESTRICTED"})
        self.assertIsNone(item["target_position"])
        self.assertEqual(item["target_resolution"], "UNRESOLVED")
        self.assertEqual(item["identity_diagnostics"][0]["code"], "ROBOTS_POLICY_UNAVAILABLE_OR_RESTRICTED")
        self.assertEqual(rows[0], before)


if __name__ == "__main__":
    unittest.main()
