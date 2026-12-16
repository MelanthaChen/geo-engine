from copy import deepcopy
from unittest.mock import Mock, patch

from app.integration.deep_editorial import build_editorial_context, select_editorial_candidates
from test_business_report_visibility import Records


BODY_ONE = "Our instructors provide introductory pottery classes to adults in the Riverside studio."
BODY_TWO = "Introductory pottery classes include shared tools, studio clay, wheel instruction, and supervised glazing from our instructors."
BODY_THREE = "Beginners work in small pottery groups with demonstrations and practical advice from studio instructors."
BODY_WRONG = "Corporate groups receive complimentary catering and exclusive use of two pottery wheels."


def fixtures():
    host = "https://craft.example.org"
    identity = {"status": "VERIFIED", "business_name": "Riverside Craft Studio", "location": "Clayton",
                "category": "pottery studio", "website": host}
    dated = {"content_sha256": "a" * 64, "captured_at": "2026-12-16T15:08:02+00:00"}
    page = lambda ident, path, title, sections: {
        "id": ident, "url": host + path, "title": title, "headings": list(sections),
        "sections": [{"heading": h, "text": t} for h, t in sections.items()],
        "text": "\n\n".join(f"{h}\n{t}" for h, t in sections.items()), **dated,
    }
    # Put the usable section past an earlier projection cutoff.
    padding = "\n\n".join(f"Decorative engraving gallery production notes for visitors and hobbyists {n}."
                         for n in range(350))
    pages = [
        page("p1", "/pottery", "Classes", {"Gallery archive": padding, "Introductory pottery": BODY_ONE}),
        page("p2", "/studio-details", "Studio equipment", {"Materials and guidance": BODY_TWO + "\n\n" + BODY_THREE}),
        page("p3", "/corporate-events", "Corporate events", {"Team pottery events": BODY_WRONG}),
    ]
    q = {"id": "q1", "category": "service", "intent": "pottery for beginners and class materials",
         "text": "Where can I take beginner pottery classes near Clayton?"}
    obs = {"status": "MEASURED", "source_id": "openai:1", "platform_id": "openai_web_recommendations",
           "query_id": q["id"], "model": "gpt-6-luna", "measured_at": dated["captured_at"],
           "target_resolution": "VERIFIED_PRESENT", "target_position": 2}
    comparison = {"id": "cmp", "query_id": q["id"], "status": "VERIFIED", "provider_evidence_ids": ["openai:1:s"],
                  "url": "https://community-clay.example.org/classes", **dated,
                  "excerpt": "Community Clay Studio outlines what first-time students should bring before booking a beginner "
                             "session. Participants use their own apron but may borrow tools from the classroom storage cabinet."}
    return pages, [q], identity, [obs], [comparison]


def editorial_data():
    def generate(stage, payload, **kw):
        assert stage == "analysis"
        dest = next(o for o in payload["options"] if o["page_id"] == "p1")
        selected = [next(p for p in payload["facts"] if p["quote"] == text) for text in (BODY_TWO, BODY_THREE)]
        return {"proposals": [{"option": dest["id"], "anchor": dest["anchors"][0]["id"], "operation": "insert_after",
                              "facts": [p["id"] for p in selected], "copy": BODY_TWO + " " + BODY_THREE,
                              "measurement_facts": [
                                  {"fact": selected[0]["id"], "criterion": "studio clay, wheel instruction, and supervised glazing"},
                                  {"fact": selected[1]["id"], "criterion": "beginners work in small pottery groups"},
                              ],
                              "observation": "The introductory listing states the audience and class setting.",
                              "decision": "What do beginners receive in the class beyond the studio space?",
                              "rationale": "Explain the included materials and instruction at the point of choosing a class.",
                              "comparison_detail": "what first-time students should bring before booking",
                              "priority": "High", "effort": "Add one paragraph below the introduction",
                              "scores": {"intent": 3, "usefulness": 3, "placement": 3}}]}, None
    return generate


def run(mock_stage, *args, **kwargs):
    budget = Mock()
    budget.has_unsettled_provider.return_value = False
    with patch("app.integration.deep_editorial.run_stage", side_effect=mock_stage) as stage:
        result = select_editorial_candidates(*args, provider=object(), budget=budget, store=Records(),
                                             job_key="test-depth", **kwargs)
    return result, stage


def test_reads_deep_body_and_filters_unrelated_audience():
    args = fixtures()
    context = build_editorial_context(*args)
    option = next(o for o in context["options"] if o["page_id"] == "p1")
    assert option["section_span"][0] > 14000
    assert option["destination"]["text"] == BODY_ONE
    assert context["coverage"][0]["captured_text_chars"] == len(args[0][0]["text"])
    assert not any(f["page_id"] == "p3" for f in context["facts"])


def test_one_durable_call_makes_verified_exportable_edit():
    args = fixtures()
    before = deepcopy(args)
    (findings, edits, trace), stage = run(editorial_data(), *args)
    assert stage.call_count == 1
    assert trace["status"] == "VALIDATED", trace
    assert len(findings) == len(edits) == 1
    assert edits[0]["original_quote"] == BODY_ONE
    assert {f["quote"] for f in edits[0]["source_passages"]} == {BODY_TWO, BODY_THREE}
    assert len(edits[0]["measurement_facts"]) == 2
    assert edits[0]["experimental_support"] == "UNTESTED_HYPOTHESIS"
    assert args == before


def test_missing_linked_comparator_allows_only_strong_untested_editorial_candidate():
    pages, queries, identity, obs, comps = fixtures()
    comps[0]["provider_evidence_ids"] = ["openai:different-query"]
    def without_claim(*args, **kw):
        val, reason = editorial_data()(*args, **kw)
        val["proposals"][0]["comparison_detail"] = ""
        return val, reason
    (findings, edits, trace), stage = run(without_claim, pages, queries, identity, obs, comps)
    assert stage.call_count == 1
    assert len(edits) == 1 and findings, trace
    assert edits[0]["controlled_candidate_eligible"] is False
    assert edits[0]["editorial_comparison"] is None
    assert not edits[0]["competitor_evidence_ids"]
    (_, edits, trace), _ = run(editorial_data(), pages, queries, identity, obs, comps)
    assert not edits and trace["diagnostics"][0]["code"] == "NO_VERIFIED_COMPARATOR_FOR_CLAIM"


def test_reject_repeated_and_cross_fact_claims():
    args = fixtures()
    (_, edits, _), _ = run(editorial_data(), *args)
    assert edits
    (_, retry, trace), _ = run(editorial_data(), *args, prior_edits=edits)
    assert not retry
    assert trace["diagnostics"][0]["code"] == "REPEATS_PREVIOUS_INTERVENTION"
    def mixed(*a, **kwargs):
        recommendation, reason = editorial_data()(*a, **kwargs)
        recommendation["proposals"][0]["copy"] = (
            "Beginners receive small wheel tools and supervised clay. " + BODY_TWO + " " + BODY_THREE)
        return recommendation, reason
    (_, retry, trace), _ = run(mixed, *args)
    assert not retry
    assert trace["diagnostics"][0]["code"] == "COPY_MERGES_UNPROVEN_RELATIONSHIPS"


def test_adjacent_policy_is_not_lost_when_copying_service_to_another_page():
    pages, queries, identity, obs, comps = fixtures()
    qualifier = "Pottery tools and studio clay are available by request only for introductory classes."
    pages[1]["text"] = pages[1]["text"].replace(BODY_TWO, BODY_TWO + "\n\n" + qualifier)
    pages[1]["sections"][0]["text"] = pages[1]["sections"][0]["text"].replace(
        BODY_TWO, BODY_TWO + "\n\n" + qualifier)
    (_, edits, trace), _ = run(editorial_data(), pages, queries, identity, obs, comps)
    assert not edits
    assert trace["diagnostics"][0]["code"] == "OMITS_FIRST_PARTY_POLICY_QUALIFIER"
