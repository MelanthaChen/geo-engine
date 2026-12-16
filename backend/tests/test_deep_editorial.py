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


def correction_fixture():
    pages, _, identity, obs, _ = fixtures()
    base = pages[0]
    old_text = "Select an available service package at the center and compare the standard classroom offering."
    policy = ("The center welcomes one assistance dog at the west entrance for this scheduled service. "
              "Assistance dogs must remain with their handlers for the entire visit, including during the scheduled lesson.")
    wrong = "Corporate guests can bring pets to the annual awards dinner in the private event area."
    pages = [
        {**base, "id": "p1", "headings": ["Services"], "title": "Services", "url": "https://craft.example.org/services",
         "text": old_text, "sections": [{"heading": "Services", "text": old_text}]},
        {**base, "id": "p2", "headings": ["Booking policy"], "title": "FAQ", "url": "https://craft.example.org/faq",
         "text": policy, "sections": [{"heading": "Booking policy", "text": policy}]},
        {**base, "id": "p3", "headings": ["Corporate events"], "title": "Events",
         "url": "https://craft.example.org/corporate-events",
         "text": wrong, "sections": [{"heading": "Corporate events", "text": wrong}]},
    ]
    q = {"id": "q1", "category": "service", "intent": "find classes that welcome assistance dogs",
         "text": "Which places nearby offer services for visitors with assistance dogs?"}
    return (pages, [q], identity, obs, []), old_text, policy


def test_diagnostic_repair_moves_exact_policy_to_relevant_section_without_keyword_match():
    args, anchor, policy = correction_fixture()
    archive = {"diagnostics": [{"proposal": 0, "code": "UNBOUND_OR_QUERY_MISMATCHED_FACT"}]}
    context = build_editorial_context(*args, correction_diagnostics=archive, preferred_query_ids=["q1"])
    assert context["prior_diagnostics"][0]["code"] == "UNBOUND_OR_QUERY_MISMATCHED_FACT"
    assert [o["page_id"] for o in context["options"]] == ["p1"]
    option = context["options"][0]
    assert option["anchors"][0]["quote"] == anchor
    assert option["decision_touchpoint"] == "offer selection"
    assert set(option["allowed_fact_ids"]) == {f["id"] for f in context["facts"]}
    assert all(f["page_id"] == "p2" for f in context["facts"])
    packet = next(f for f in context["facts"] if f["quote"] == policy)
    def model(stage, payload, **kwargs):
        assert "targeted correction" in kwargs["instructions"]
        assert payload["options"][0]["allowed_fact_ids"]
        return {"proposals": [{"option": option["id"], "anchor": "A0", "operation": "insert_after",
            "facts": [packet["id"]], "copy": "This hallucinated text must not be copied.",
            "source_sentences": [{"fact": packet["id"], "index": 0}, {"fact": packet["id"], "index": 1}],
            "measurement_facts": [
                {"fact": packet["id"], "criterion": "one assistance dog at the west entrance"},
                {"fact": packet["id"], "criterion": "must remain with their handlers for the entire visit"},
            ], "observation": "The services section lists a package, not the assistance-dog conditions.",
            "decision": "Tell visitors which entrance applies and whether their dog must remain with them.",
            "rationale": "Put the exact policy at the point of choosing services without changing its scope.",
            "comparison_detail": "", "priority": "High", "effort": "One paragraph",
            "scores": {"intent": 3, "usefulness": 3, "placement": 3}}]}, None
    (_, edits, trace), stage = run(model, *args, correction_diagnostics=archive, preferred_query_ids=["q1"])
    assert stage.call_count == 1
    assert edits, trace
    assert not edits[0]["controlled_candidate_eligible"]
    assert edits[0]["proposed_copy"] == policy
    assert edits[0]["source_passages"][0]["page_id"] == "p2"
    assert len(edits[0]["measurement_facts"]) == 2


def test_no_repair_when_policy_is_already_in_destination_body():
    (pages, queries, identity, obs, comps), _, policy = correction_fixture()
    pages[0]["text"] += "\n\n" + policy
    # Full-body duplicate must block even when absent from the originally suggested section.
    assert not build_editorial_context(pages, queries, identity, obs, comps, correction_diagnostics={})["options"]


def test_generic_arrival_destination_draws_from_access_information_without_claiming_compliance():
    (pages, queries, identity, obs, comps), _, _ = correction_fixture()
    info = ("The south entrance has a step-free approach from the loading area. "
            "There are two steps before the reception desk and no designated accessible parking spaces.")
    pages[0].update(url="https://craft.example.org/contact", title="Getting here", headings=["Directions"],
                    text="Follow Charter Road west and turn into the loading area beside the red building.",
                    sections=[{"heading": "Directions",
                               "text": "Follow Charter Road west and turn into the loading area beside the red building."}])
    pages[1].update(url="https://craft.example.org/accessibility", title="Accessibility statement",
                    headings=["Access information"], text=info,
                    sections=[{"heading": "Access information", "text": info}])
    queries[0].update(text="Which places around Clayton have clear wheelchair access information?",
                      intent="wheelchair access information")
    result = build_editorial_context(pages, queries, identity, obs, comps, correction_diagnostics={})
    assert result["options"][0]["decision_touchpoint"] == "arrival"
    assert result["options"][0]["page_id"] == "p1"
    assert any(f["quote"] == info for f in result["facts"])


def test_locally_compile_original_rejected_proposal_from_exact_saved_and_settled_protocol():
    import json
    from app.integration.business_versions import EXPERIMENT_DEPTH_RETRY_VERSION
    from app.integration.deep_editorial import _INSTRUCTIONS, _CORRECTION_PROMPT, compile_archived_editorial
    from app.integration.semantic_research import MODEL, PROTOCOL, _fingerprint

    args, anchor, _ = correction_fixture()
    pages = args[0]
    first = "Our Ceramics Skills Lab is the only classroom in the center that accepts one assistance dog."
    second = "We ask that all dogs be fully housebroken and well-behaved around other guests."
    third = "A separate fee of $10 per visit applies in the presence of animals."
    caveat = "Assistance dogs must remain with their handlers during the entire scheduled ceramics lesson."
    pages[1]["text"] = pages[1]["sections"][0]["text"] = f"{first} {second} {third} {caveat}"
    diagnostics = {"diagnostics": [{"proposal": 0, "code": "UNBOUND_OR_QUERY_MISMATCHED_FACT"}]}
    payload = build_editorial_context(*args, correction_diagnostics=diagnostics, preferred_query_ids=["q1"])
    option = payload["options"][0]
    fact = next(f for f in payload["facts"] if f["quote"] == f"{first} {second} {third}")
    assert fact["nearby_qualifiers"] == [caveat]
    row = {"option": option["id"], "anchor": "A0", "operation": "insert_after",
           "facts": [fact["id"]],
           "copy": ("We welcome one assistance dog only in one designated classroom, the Ceramics Skills Lab. "
                    + second + " " + third + " " + caveat),
           "measurement_facts": [
               {"fact": fact["id"], "criterion": "one designated classroom, the Ceramics Skills Lab"},
               {"fact": fact["id"], "criterion": third},
           ], "observation": "The services page doesn't show the assistance dog policy near the offer.",
           "decision": "Visitors need to know which classroom allows assistance dogs and at what fee.",
           "rationale": "Put the exact room, conditions and policy limits next to the service offer.",
           "comparison_detail": "", "priority": "High", "effort": "One paragraph",
           "scores": {"intent": 3, "usefulness": 3, "placement": 3}}
    key = "outreach-v2:inv-offline:" + EXPERIMENT_DEPTH_RETRY_VERSION
    short = _fingerprint(key)[:24]
    prefix = "outreach-semantic:" + short + ":analysis"
    db = Records()
    prompt_sha = _fingerprint([_INSTRUCTIONS + _CORRECTION_PROMPT, json.dumps(payload, ensure_ascii=False, sort_keys=True)])
    db.append("outreach_semantic_plan", {"record_id": prefix + ":plan", "protocol": PROTOCOL,
        "stage": "analysis", "model": MODEL, "prompt_sha256": prompt_sha})
    usage = {"prompt_tokens": 224, "completion_tokens": 275}
    db.append("outreach_semantic_response", {"record_id": prefix, "protocol": PROTOCOL, "stage": "analysis",
         "model": MODEL, "prompt_sha256": prompt_sha, "provider_response_id": "saved-archival-provider-a",
         "reservation": 1, "finish_reason": "stop", "text": json.dumps({"proposals": [row]}), "usage": usage})
    db.append("outreach_provider_budget", {"record_id": "reserve", "job_key": key, "event": "reserve_model",
                                         "sequence": 1, "model": MODEL, "business_stage": "analysis"})
    db.append("outreach_depth_editorial_selected", {"record_id": "outreach-depth-editorial-selected:" + short,
             "selection": [[], [], {"status": "INCOMPLETE", "plan_id": prefix + ":plan", "payload_sha256": _fingerprint(payload),
                "diagnostics": [{"proposal": 0, "option": option["id"], "code": "NUMBERS_OR_POLICIES_REQUIRE_VERBATIM_SOURCE"}]}]})
    def compile_selected():
        return compile_archived_editorial(*args, store=db, source_job_key=key, correction_diagnostics=diagnostics,
                                          preferred_query_ids=["q1"])
    assert compile_selected()[2]["reason"] == "ORIGINAL_EDITORIAL_API_USAGE_NOT_EXACTLY_SETTLED"
    db.append("outreach_provider_budget", {"record_id": "settle", "job_key": key, "event": "settle_model",
                                         "sequence": 1, "model": MODEL, **usage})
    with patch("app.integration.deep_editorial.run_stage", side_effect=AssertionError("Forbidden new model execution")):
        findings, edits, trace = compile_selected()
    assert findings and edits, trace
    assert trace["canonical_sentences_replaced"] == 1 and trace["new_editorial_calls"] == 0
    assert edits[0]["proposed_copy"] == f"{first} {second} {third} {caveat}"
    assert edits[0]["measurement_facts"][0]["criterion"] == first
    assert edits[0]["measurement_facts"][1]["criterion"] == third
    assert {s["quote"] for s in edits[0]["source_passages"]} == {fact["quote"], caveat}
    pages[1]["text"] = first + " Updated evidence invalidates archival bindings."
    assert compile_selected()[2]["reason"] == "EXACT_ARCHIVED_PLAN_OR_RESPONSE_DID_NOT_MATCH"
