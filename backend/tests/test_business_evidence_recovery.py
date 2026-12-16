"""Offline evidence-recovery tests; no GEO providers or public HTTP are called."""
from copy import deepcopy
import hashlib
import json
import unittest

from app.integration.evidence_recovery import RELEASE_VERSION, recover_business_evidence
from app.integration.grounded_visibility import (
    PLATFORM_ID, PROTOCOL, adjudicate_archived_observation, parse_response,
)
from app.integration.semantic_research import (
    PROTOCOL as SEMANTIC_PROTOCOL, _UNDERSTAND_INSTRUCTIONS, _fingerprint, compact_pages,
    validate_understanding,
)
from app.integration.visibility_quality import _format_queries, _scope_pages, create_report_evidence
from test_business_report_visibility import Records
from test_business_semantic_research import case
from test_grounded_visibility import response

OLD = "outreach-v2:inv-fixture:business-v3"
NEW = "outreach-v2:inv-fixture:" + RELEASE_VERSION
LISTING = "https://regional-tourism.example.org/stays/owl-house"
ADDRESS = "10 River Rd, Example Harbor, ME 01234"


def source_response():
    return response("1. Owl House Inn — A place to stay.", [
        ("A place to stay.", LISTING, "Owl House Inn | Regional Tourism"),
    ])


def listing(url, *, address="10 River Road, Example Harbor, Maine 01234",
            site="https://www.owls.example.com/"):
    return {"url": url, "title": "Owl House Inn | Regional Tourism", "labels": ["Owl House Inn"],
            "text": f"Plan a visit. Owl House Inn is located at {address}.",
            "captured_at": "2026-12-16T16:00:00+00:00", "links": [site]}


def build_source():
    db = Records()
    discovery, semantic_payload, _ = case()
    discovery["identity"]["address"] = ADDRESS
    pages = _scope_pages(discovery)
    accepted = validate_understanding(semantic_payload, discovery["identity"], pages)
    queries = _format_queries({**discovery, "queries": accepted["queries"]})
    prefix = "outreach-grounded:" + hashlib.sha256(OLD.encode()).hexdigest()[:24]
    db.append("outreach_grounded_plan", {"record_id": prefix + ":plan", "protocol": PROTOCOL,
              "model": "gpt-6-luna", "queries": queries, "target_website": discovery["identity"]["website"], "top_k": 5})
    old_rows = []
    for i, query in enumerate(queries, 2):
        source_id = f"{prefix}:{i-1}"
        provider_response = source_response()
        provider_response["id"] = f"fixtures-{i}"
        item = parse_response(provider_response, query=query, identity=discovery["identity"], source_id=source_id)
        item.update(record_id=source_id, reservation_sequence=i)
        db.append("outreach_grounded_observation", item)
        db.append("outreach_provider_budget", {"record_id": f"res-{i}", "event": "reserve_model",
                   "job_key": OLD, "sequence": i, "grounded_query_id": query["id"]})
        db.append("outreach_provider_budget", {"record_id": f"set-{i}", "event": "settle_model",
                   "job_key": OLD, "sequence": i, "provider_response_id": item["provider_response_id"]})
        old_rows.append(item)
    sp = "outreach-semantic:" + _fingerprint(OLD)[:24] + ":understanding"
    context = {"identity": discovery["identity"], "pages": compact_pages(pages)}
    prompt_hash = _fingerprint([_UNDERSTAND_INSTRUCTIONS, json.dumps(context, ensure_ascii=False, sort_keys=True)])
    db.append("outreach_semantic_plan", {"record_id": sp + ":plan", "stage": "understanding",
              "protocol": SEMANTIC_PROTOCOL, "model": "gpt-6-luna", "prompt_sha256": prompt_hash})
    db.append("outreach_semantic_response", {"record_id": sp, "stage": "understanding",
              "protocol": SEMANTIC_PROTOCOL, "model": "gpt-6-luna", "prompt_sha256": prompt_hash, "reservation": 1,
              "provider_response_id": "sem-test", "finish_reason": "stop", "text": json.dumps(semantic_payload),
              "usage": {"prompt_tokens": 100, "completion_tokens": 200}})
    db.append("outreach_provider_budget", {"record_id": "sem-res", "event": "reserve_model",
               "job_key": OLD, "sequence": 1, "business_stage": "understanding"})
    db.append("outreach_provider_budget", {"record_id": "sem-set", "event": "settle_model",
               "job_key": OLD, "sequence": 1, "prompt_tokens": 100, "completion_tokens": 200})
    old_evidence = create_report_evidence({**discovery, "queries": queries}, old_rows,
                                          include_legacy_edits=False)
    result = {"record_id": "research-result:example:business-v3", "report_version": "business-v3",
              "audit_id": 1, "audit_reference": {"audit_id": 1}, "report_evidence": old_evidence,
              "consent_evidence": {"invitation_id": "inv-fixture", "scope_website": discovery["identity"]["website"]}}
    db.append("research_result_export", result)
    return db, discovery, {"job_key": OLD, "result": result, "audit_id": 1}, old_rows


class RecoveryTests(unittest.TestCase):
    def test_unresolved_same_name_gets_dated_independent_proof_without_mutating_source(self):
        db, discovery, _, old_rows = build_source()
        raw = deepcopy(old_rows[0])
        result = adjudicate_archived_observation(old_rows[0], discovery["identity"], store=db, job_key=NEW,
                                                  citation_fetcher=listing)
        self.assertEqual(old_rows[0], raw)
        self.assertEqual(db.get_record(raw["record_id"]), raw)
        self.assertIsNone(raw["target_appeared"])
        self.assertEqual(result["target_resolution"], "VERIFIED_PRESENT")
        self.assertEqual(result["target_position"], 1)
        self.assertEqual(result["identity_evidence"][0]["citation_id"], raw["citation_evidence"][0]["id"])
        self.assertEqual(result["identity_evidence"][0]["source_observation_id"], raw["source_id"])

    def test_wrong_address_or_wrong_site_cannot_resolve_same_name(self):
        for fetched in (lambda url: listing(url, address="90 River Road, Example Harbor, ME 01234"),
                        lambda url: listing(url, site="https://wrong-owl.example.net")):
            db, discovery, _, rows = build_source()
            result = adjudicate_archived_observation(rows[0], discovery["identity"], store=db, job_key=NEW,
                                                      citation_fetcher=fetched)
            self.assertEqual(result["target_resolution"], "UNRESOLVED")
            self.assertIsNone(result["target_appeared"])
            self.assertEqual(result["identity_evidence"], [])

    def test_exact_orchestration_revalidates_archived_facts_without_new_measurements(self):
        db, discovery, parent, rows = build_source()
        report = recover_business_evidence(discovery, store=db, job_key=NEW, source_checkpoint=parent,
                                            citation_fetcher=listing)
        self.assertEqual(report["recovery"]["grounded_reused"], 3)
        self.assertEqual(report["recovery"]["grounded_resolved"], 3)
        self.assertEqual(report["business_understanding"]["status"], "VALIDATED")
        self.assertEqual(report["frozen_query_validation"]["status"], "VALIDATED")
        self.assertEqual(report["semantic_analysis"]["status"], "INCOMPLETE")
        self.assertEqual(report["quality"]["status"], "INCOMPLETE_DRAFT")
        self.assertEqual([item["target_appeared"] for item in rows], [None, None, None])
        # Replay returns stored proof and makes no additional public lookups.
        replay = recover_business_evidence(discovery, store=db, job_key=NEW, source_checkpoint=parent,
                  citation_fetcher=lambda _: self.fail("unexpected refetch"))
        self.assertEqual(report, replay)

    def test_audit_and_query_drift_fail_before_new_work(self):
        db, discovery, parent, _ = build_source()
        discovery["pages"][0]["content_sha256"] = "f" * 64
        with self.assertRaisesRegex(ValueError, "fingerprints changed"):
            recover_business_evidence(discovery, store=db, job_key=NEW, source_checkpoint=parent,
                                      citation_fetcher=lambda _: self.fail("network should not be reached"))


if __name__ == "__main__":
    unittest.main()


def test_semantic_completion_keeps_exact_trial_and_does_not_remeasure():
    from app.integration.business_versions import EXPERIMENT_BUSINESS_VERSION, EXPERIMENT_REPAIR_VERSION
    from unittest.mock import patch, Mock
    db, discovery, parent, rows = build_source()
    report = recover_business_evidence(discovery, store=db, job_key=NEW, source_checkpoint=parent,
                                       citation_fetcher=lambda url: None)
    trial = {"experiment_id": 101, "status": "COMPLETE", "samples": [], "recommendation_id": "tested"}
    tested = {"id": "tested", "page_url": discovery["pages"][0]["url"], "proposed_copy": "Do not change."}
    report.update(controlled_intervention=trial, recommendations=[tested], competitor_evidence=[{
        "id": "reviewed", "query_id": report["queries"][2]["id"], "provider_evidence_ids": ["c1"],
        "status": "VERIFIED", "url": "https://example.org", "excerpt": "A separate breakfast area."}])
    source = dict(parent["result"], report_version=EXPERIMENT_REPAIR_VERSION,
                  report_evidence=deepcopy(report), record_id="saved-research:paired")
    db.append("research_result_export", source)
    source_checkpoint = dict(parent, result=source, experiment_id=101,
                             job_key="outreach-v2:inv-fixture:" + EXPERIMENT_REPAIR_VERSION)
    key = "outreach-v2:inv-fixture:" + EXPERIMENT_BUSINESS_VERSION
    budget = Mock(job_key=key)
    budget.has_unsettled_provider.return_value = False
    def final_stage(stage, payload, **kwargs):
        assert stage == "analysis"
        assignment = payload["assignments"][0]
        assert assignment["page_id"] == "p2"
        quotes = payload["sources"]
        source = next(i for i, quote in enumerate(quotes) if "Owl House Inn offers guest rooms" in quote["quote"])
        return {"proposals": [{
            "assignment": 0, "anchor": 0, "support": [0, source],
            "copy": "Owl House Inn offers guest rooms in Example Harbor, Maine. Breakfast is served every morning in the dining room. Start your morning in the dining room with breakfast at Owl House Inn.",
            "placement": "Replace this paragraph.", "implementation": "Update the opening text.",
            "rationale": "The breakfast query concerns where to dine.", "priority": "Medium", "effort": "Low",
            "problem": "Repetitive opening.", "observation": "Diners have to read repeated descriptions.",
            "validation": "Repeat on OpenAI API: " + assignment["exact_query"]}]}, None
    with patch("app.integration.evidence_recovery.run_stage", side_effect=final_stage), \
         patch("app.integration.evidence_recovery.measure_grounded", side_effect=AssertionError):
        result = recover_business_evidence(discovery, store=db, job_key=key, source_checkpoint=source_checkpoint,
                                            citation_fetcher=listing, budget=budget, enable_new_work=True,
                                            semantic_provider=object())
    assert result["recovery"]["grounded_resolved"] == 3
    assert result["controlled_intervention"] == trial
    assert result["recommendations"][0] == tested
    assert result["recommendations"][1]["experimental_support"] == "UNTESTED_HYPOTHESIS"
    assert result["semantic_analysis"]["status"] == "VALIDATED"
    assert source["report_evidence"] == report


def test_exa_exact_archived_snippet_is_entity_evidence_not_a_second_discovery_result():
    from app.integration.grounded_visibility import adjudicate_with_archived_exa
    from app.integration.evidence_recovery import _settled_exact_exa
    from app.integration.visibility_quality import _observation, _digest, _format_queries, REPORT_SCHEMA
    from test_business_report_visibility import doc

    db, discovery, _, rows = build_source()
    observed = adjudicate_archived_observation(rows[0], discovery["identity"], store=db, job_key=NEW,
                                                citation_fetcher=lambda url: {"failure": "SCOPED_FETCH_UNAVAILABLE"})
    raw_plan = db.get_record(rows[0]["source_id"].rsplit(":", 1)[0] + ":plan")
    queries = _format_queries({**discovery, "queries": raw_plan["queries"]})
    prefix = "outreach-visibility:" + _digest(OLD)[:24]
    db.append("outreach_visibility_plan", {"record_id": prefix + ":plan", "queries": queries,
                                          "website": discovery["identity"]["website"],
                                          "schema_version": REPORT_SCHEMA, "top_k": 10})
    listing = doc(1, "Owl House Inn | Tourism Office", LISTING, "Address: 10 River Road, Example Harbor, ME 01234.")
    exa = _observation(queries[0], [listing], discovery["identity"], prefix + ":1", "exa-test")
    exa.update(record_id=prefix + ":1", reservation_sequence=1)
    db.append("outreach_visibility_observation", deepcopy(exa))
    db.append("outreach_provider_budget", {"record_id": "exa-reserve", "job_key": OLD, "event": "reserve_search",
                                           "sequence": 1, "visibility_query_id": queries[0]["id"]})
    db.append("outreach_provider_budget", {"record_id": "exa-settle", "job_key": OLD, "event": "settle_search",
                                           "sequence": 1, "provider": "exa"})
    assert _settled_exact_exa(db, [OLD], queries, discovery["identity"], exa)
    result = adjudicate_with_archived_exa(observed, exa, discovery["identity"], store=db, job_key=NEW)
    assert result["target_resolution"] == "VERIFIED_PRESENT"
    assert result["provider_response_id"] == observed["provider_response_id"]
    assert result["citation_evidence"] == observed["citation_evidence"]
    assert result["identity_evidence"][0]["exa_request_id"] == "exa-test"
    assert result["identity_evidence"][0]["official_website"] is None
    assert observed["target_resolution"] == "UNRESOLVED"
    for field, bad in [("title", "Inns With Great Breakfasts"), ("url", LISTING + "-other"),
                       ("snippet", "Premier Choice in Example Harbor, Maine.")]:
        drifted = deepcopy(exa)
        drifted["results"][0][field] = bad
        assert not _settled_exact_exa(db, [OLD], queries, discovery["identity"], drifted)
        assert adjudicate_with_archived_exa(observed, drifted, discovery["identity"], store=db, job_key=NEW) == observed
