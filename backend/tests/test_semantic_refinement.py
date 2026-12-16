"""Exercise only frozen data and mocked, bounded editor responses."""
from copy import deepcopy
from unittest.mock import Mock, patch

from app.integration.semantic_refinement import _assignments, _destination, editorial_windows
from app.integration.evidence_recovery import recover_business_evidence
from app.integration.business_versions import EXPERIMENT_REFINEMENT_VERSION, EXPERIMENT_BUSINESS_VERSION
from test_business_evidence_recovery import build_source, NEW, listing


def sample():
    db, discovery, parent, rows = build_source()
    report = recover_business_evidence(discovery, store=db, job_key=NEW, source_checkpoint=parent,
                                       citation_fetcher=listing)
    trial = {"experiment_id": 101, "status": "COMPLETE", "samples": [], "recommendation_id": "tested"}
    tested = {"id": "tested", "page_url": discovery["pages"][0]["url"], "proposed_copy": "Keep this exact text."}
    report.update(controlled_intervention=trial, recommendations=[tested], competitor_evidence=[{
        "id": "reviewed", "query_id": report["queries"][2]["id"], "provider_evidence_ids": ["c1"],
        "status": "VERIFIED", "url": "https://example.org", "excerpt": "A separate breakfast area."}])
    source = dict(parent["result"], report_version=EXPERIMENT_BUSINESS_VERSION,
                  report_evidence=deepcopy(report), record_id="saved-research:paired")
    db.append("research_result_export", source)
    source_checkpoint = dict(parent, result=source, experiment_id=101,
                             job_key="outreach-v2:inv-fixture:" + EXPERIMENT_BUSINESS_VERSION)
    key = "outreach-v2:inv-fixture:" + EXPERIMENT_REFINEMENT_VERSION
    budget = Mock(job_key=key)
    budget.has_unsettled_provider.return_value = False
    return db, discovery, source_checkpoint, key, budget


def editor(stage, payload, **kwargs):
    task = payload["assignments"][0]
    anchors = task["original_quotes"]
    assert task["page_id"] == "p2"
    assert all(a in task["destination"]["section_context"] for a in anchors)
    assert task["destination"]["heading"] == task["section"]
    assert task["destination"]["query_intent"]
    index = anchors.index("Breakfast is served every morning in the dining room.")
    facts = [next(f["id"] for f in payload["facts"] if phrase in f["quote"]) for phrase in (
        "Owl House Inn offers guest rooms", "Guest rooms have private baths and quiet reading areas.")]
    return {"proposals": [{"task": 0, "anchor": index, "facts": facts,
            "copy": "Owl House Inn offers guest rooms in Example Harbor, Maine. Guest rooms have private baths "
                    "and quiet reading areas. For your visit, breakfast is served every morning in the dining room.",
            "observation": "The breakfast section repeats its opening.", "problem": "The location is unclear.",
            "rationale": "Tie the meal to its guest rooms to help diners plan their stay.",
            "priority": "Medium", "effort": "Low", "accuracy_check": "Check room and breakfast details."}]}, None


def run(stage):
    db, discovery, checkpoint, key, budget = sample()
    with patch("app.integration.semantic_refinement.run_stage", side_effect=stage) as invoked, \
         patch("app.integration.evidence_recovery.measure_grounded", side_effect=AssertionError):
        result = recover_business_evidence(discovery, store=db, job_key=key, source_checkpoint=checkpoint,
                    budget=budget, enable_new_work=True, semantic_provider=object(),
                    citation_fetcher=lambda _: (_ for _ in ()).throw(AssertionError("Unexpected re-fetch")))
    before = checkpoint["result"]["report_evidence"]
    assert result["controlled_intervention"] == before["controlled_intervention"]
    assert result["recommendations"][0] == before["recommendations"][0]
    assert len(before["recommendations"]) == 1
    return result, invoked


def test_target_anchor_and_other_first_party_facts_kept_separate():
    result, invoked = run(editor)
    assert invoked.call_count == 1, result["proposal_refinement"]
    assert result["semantic_analysis"]["status"] == "VALIDATED"
    edit = result["recommendations"][1]
    assert edit["experimental_support"] == "UNTESTED_HYPOTHESIS"
    assert edit["source_passages"][0]["quote"] == edit["original_quote"]
    assert edit["source_passages"][1]["page_id"] != edit["source_passages"][0]["page_id"]
    assert "OpenAI Responses API" in edit["validation"]


def test_unsupported_inclusion_needs_substantive_correction():
    def invalid(stage, payload, **kw):
        obj, _ = editor(stage, payload, **kw)
        obj["proposals"][0]["copy"] += " Breakfast is included in every booking."
        return obj, None
    result, invoked = run(invalid)
    assert invoked.call_count == 2
    assert invoked.call_args.args[0] == "analysis_correction"
    assert result["semantic_analysis"]["status"] == "INCOMPLETE"
    assert len(result["recommendations"]) == 1


def test_correction_only_if_an_actual_invalid_proposal_exists():
    result, invoked = run(lambda *a, **kw: (None, "Prior ledger blocked"))
    assert invoked.call_count == 1
    assert result["semantic_analysis"]["reason"] == "Prior ledger blocked"


def test_group_restrictions_not_assigned_to_ordinary_queries():
    db, d, parent, _, _ = sample()
    report = parent["result"]["report_evidence"]
    pages = d["pages"]
    pages[1]["url"] += "/weddings-buyouts"
    assert not _assignments(report, pages, report["queries"])


def test_windows_use_real_surrounding_section_and_preserve_qualifications():
    _, discovery, parent, _, _ = sample()
    query = parent["result"]["report_evidence"]["queries"][2]
    page = discovery["pages"][1]
    policy = "Reservations are required for parties of ten or more, subject to availability."
    page["text"] = "A visit to the harbor. " + page["text"] + " " + policy
    page["sections"] = [{"heading": "Breakfast", "text": page["text"].split(". ", 1)[1]}]
    windows = editorial_windows([page], [query], discovery["identity"], 6000)
    dst = windows[0]["destination"]
    assert policy in dst["policy_qualifiers"]
    assert dst["section_context"] == page["sections"][0]["text"]
    assert dst["surrounding_content"]["before_first_anchor"].startswith("A visit to the harbor.")
    assert not editorial_windows([page], [query], discovery["identity"], 100)


def test_reject_recombined_number_even_if_vocabulary_known():
    def swapped(stage, payload, **kwargs):
        obj, _ = editor(stage, payload, **kwargs)
        first = obj["proposals"][0]
        source = next(f for f in payload["facts"] if f["id"] == first["facts"][0])
        source["quote"] += " There are 3 guest rooms."
        first["copy"] += " There are 3 private baths."
        return obj, None
    result, _ = run(swapped)
    assert result["proposal_refinement"]["diagnostics"][0]["code"] == "USE_VERBATIM_SENTENCE_FOR_NUMBERS_OR_RESTRICTIONS"
    assert len(result["recommendations"]) == 1


def test_unbound_destination_fails_closed_before_editorial_call():
    _, discovery, parent, _, _ = sample()
    page, query = discovery["pages"][1], parent["result"]["report_evidence"]["queries"][2]
    assert _destination(page, "Breakfast", [], query) is None
    assert _destination(page, "Breakfast", ["Not in the stored page text."], query) is None
