"""Focused offline checks of the normal automated v3 pipeline."""
from copy import deepcopy
from types import SimpleNamespace
import json
import os
import unittest
from unittest.mock import patch

from app.experiment.token_usage_profiler import OutreachProviderBudget, ProviderBudgetBlocked
from app.integration.semantic_research import run_business_research, validate_analysis, validate_understanding
from app.integration.visibility_quality import _scope_pages
from test_business_report_visibility import Exa, Records
from test_grounded_visibility import Provider, TRUSTED

KEY = "outreach-v2:inv-v3-test:business-v3"
ENV = {"GEO_OUTREACH_OPENAI_WEB_MODEL": "gpt-6-luna", "GEO_OUTREACH_VISIBILITY_JOB_KEY": ""}


def case():
    heading_1 = "Guest rooms"
    heading_2 = "Breakfast"
    original = {
        "p1": ("Choose one of our guest rooms for your visit. Owl House Inn offers guest rooms in Example Harbor, Maine. "
               "Guest rooms have private baths and quiet reading areas. Our quiet guest rooms provide private baths and "
               "reading areas. In Example Harbor, Maine, guest rooms at Owl House Inn provide private baths and quiet reading areas."),
        "p2": ("Breakfast is served every morning in the dining room. Every morning, breakfast is served in the "
               "dining room. Start your morning in the dining room with breakfast. Guests can start every morning "
               "with breakfast in the dining room. Breakfast in the dining room is served every morning."),
    }
    discovery = {
        "identity": {"status": "VERIFIED", "business_name": "Owl House Inn", "website": "https://owls.example.com/",
                     "location": "Example Harbor, Maine", "category": "stays", "evidence_ids": ["p1"]},
        "pages": [
            {"id": "p1", "url": "https://owls.example.com/rooms", "title": heading_1, "headings": [heading_1],
             "text": original["p1"], "content_sha256": "1" * 64},
            {"id": "p2", "url": "https://owls.example.com/breakfast", "title": heading_2, "headings": [heading_2],
             "text": original["p2"], "content_sha256": "2" * 64},
        ],
    }
    semantic = {
        "facts": [
            {"kind": "service", "value": "guest rooms", "page_id": "p1",
             "quote": "Owl House Inn offers guest rooms in Example Harbor, Maine."},
            {"kind": "location", "value": "Example Harbor, Maine", "page_id": "p1",
             "quote": "Owl House Inn offers guest rooms in Example Harbor, Maine."},
            {"kind": "feature", "value": "private baths", "page_id": "p1",
             "quote": "Guest rooms have private baths and quiet reading areas."},
        ],
        "queries": [
            {"text": "Where can I find guest rooms near Example Harbor, Maine?", "kind": "local discovery",
             "intent": "find places in walking or driving range of town", "page_id": "p1", "anchor": "guest rooms",
             "quote": "Owl House Inn offers guest rooms in Example Harbor, Maine."},
            {"text": "Which places to stay near Example Harbor, Maine have private baths?", "kind": "amenity",
             "intent": "find a private bathroom", "page_id": "p1", "anchor": "private baths",
             "quote": "Guest rooms have private baths and quiet reading areas."},
            {"text": "Which places to stay near Example Harbor, Maine serve breakfast?", "kind": "service",
             "intent": "pick a place that offers breakfast", "page_id": "p2", "anchor": "breakfast",
             "quote": "Breakfast is served every morning in the dining room."},
        ],
    }
    return discovery, semantic, original


def analysis(payload, original):
    queries, observations = payload["frozen_queries"], payload["provider_observations"]
    grounded = {row["query_id"]: row["source_id"] for row in observations
                if row["platform_id"] == "openai_web_recommendations"}
    findings, edits = [], []
    for ordinal, (target, label, q) in enumerate((("p1", "Guest rooms", queries[1]), ("p2", "Breakfast", queries[2]))):
        ident = f"f{ordinal}"
        findings.append({
            "id": ident, "page_id": target, "section": label,
            "observation": "Move the cited relevant fact into the opening so it is visible before booking decisions.",
            "evidence_refs": [target, grounded[q["id"]], "competitor-page:confirmed"], "query_ids": [q["id"]],
        })
        paraphrase = ("Owl House Inn in Example Harbor, Maine offers quiet guest rooms with private baths and reading areas. "
                      "Explore the guest rooms in Example Harbor, Maine to plan your visit with quiet reading areas and private baths."
                      if target == "p1" else
                      "Explore breakfast at Owl House Inn and start your morning in the dining room with breakfast. "
                      "In the dining room, breakfast is served every morning so guests can plan their visit.")
        anchors = [{"page_id": target, "quote": original[target][:400]}]
        if target == "p2":
            anchors.append({"page_id": "p1", "quote": "Owl House Inn offers guest rooms in Example Harbor, Maine."})
        edits.append({
            "finding_id": ident, "page_id": target, "section": label,
            "placement": "Replace the opening paragraph below the section heading.",
            "existing_quote": original[target].split(". ")[0] + ".",
            "problem": "Relevant facts are less visible than they could be in the opening.",
            "implementation": "Save the new paragraph below the heading; preserve the existing booking link.",
            "rationale": "The verified fact and measured question share an amenity or service.",
            "priority": "High", "effort": "Small, one CMS edit",
            "validation": "Repeat the same provider search on " + q["text"],
            "copy_blocks": [{"text": paraphrase, "supporting_quotes": anchors}],
        })
    return {"findings": findings, "improvements": edits}


class SemanticProvider:
    def __init__(self, understanding, original):
        self.understanding, self.original, self.calls = understanding, original, []

    def run_business_semantic_stage(self, *, system_prompt, evidence_input, model, max_tokens):
        payload = json.loads(evidence_input)
        self.calls.append(payload)
        value = analysis(payload, self.original) if "frozen_queries" in payload else self.understanding
        return SimpleNamespace(id=f"test-semantic-{len(self.calls)}", model=model,
            choices=[SimpleNamespace(finish_reason="stop", message=SimpleNamespace(content=json.dumps(value)))],
            usage=SimpleNamespace(prompt_tokens=2048, completion_tokens=600))


class SemanticTests(unittest.TestCase):
    def test_auto_v3_uses_both_model_stages_once_and_keeps_exact_observations(self):
        discovery, understood, original = case()
        provider, web, exa, store = SemanticProvider(understood, original), Provider(TRUSTED), Exa([[], [], []]), Records()
        competitor = {"id": "competitor-page:confirmed", "query_id": "synthetic-fixture", "status": "VERIFIED",
                      "provider_evidence_ids": [], "url": "https://crow.example.net", "excerpt": "Crow Point Inn confirms breakfast."}
        with patch.dict(os.environ, ENV), patch(
                "app.integration.semantic_research.collect_competitor_pages", return_value=[competitor]):
            budget = OutreachProviderBudget(store, KEY)
            report = run_business_research(discovery, budget=budget, store=store, job_key=KEY, provider=exa,
                                           grounded_provider=web, semantic_provider=provider)
            replay = run_business_research(discovery, budget=OutreachProviderBudget(store, KEY), store=store,
                                           job_key=KEY, provider=exa, grounded_provider=web, semantic_provider=provider)
        self.assertEqual(report, replay)
        self.assertEqual(len(provider.calls), 2)
        self.assertEqual(len(web.calls), 3)
        self.assertEqual(len(exa.queries), 3)
        self.assertEqual(report["business_understanding"]["status"], "VALIDATED")
        self.assertEqual(report["provider_budget"]["surfaces"]["openai_semantic"]["responses_settled"], 2)
        self.assertEqual(report["provider_budget"]["surfaces"]["openai_web_recommendations"]["responses_settled"], 3)
        self.assertTrue(all(row.get("exact_quotes") for row in report["pages"]))
        self.assertEqual(len(report["recommendations"]), 2, report["quality"]["issues"])

    def test_one_page_can_measure_but_cannot_make_report_ready(self):
        discovery, understood, original = case()
        discovery["pages"] = discovery["pages"][:1]
        third = understood["queries"][2]
        third.update(text="Which inn near Example Harbor, Maine has reading areas?",
                     kind="decision criteria", intent="reading during a stay", page_id="p1",
                     anchor="reading areas", quote="Guest rooms have private baths and quiet reading areas.")
        provider, web, exa, store = SemanticProvider(understood, original), Provider(TRUSTED), Exa([[], [], []]), Records()
        with patch.dict(os.environ, ENV), patch(
                "app.integration.semantic_research.collect_competitor_pages", return_value=[]):
            report = run_business_research(discovery, budget=OutreachProviderBudget(store, KEY), store=store,
                                           job_key=KEY, provider=exa, grounded_provider=web, semantic_provider=provider)
        self.assertEqual(len(web.calls), 3)
        self.assertEqual(report["quality"]["status"], "INCOMPLETE_DRAFT")
        self.assertEqual(report["research_progress"]["visibility"], "OBSERVED")
        self.assertTrue(any("multiple" in issue for issue in report["quality"]["issues"]))

    def test_fact_and_question_validation_cannot_invent_or_leak_brand(self):
        discovery, understood, _ = case()
        understood["facts"][1]["value"] = "Free deluxe suite"
        understood["queries"][2]["text"] = "Which Owl House Inn guest rooms near Example Harbor, Maine offer breakfast?"
        final = validate_understanding(understood, discovery["identity"], _scope_pages(discovery))
        self.assertEqual(len(final["facts"]), 2)
        self.assertEqual(len(final["queries"]), 2)

    def test_v3_budget_does_not_allow_untrusted_or_unbounded_calls(self):
        store = Records()
        with patch.dict(os.environ, {**ENV, "GEO_OUTREACH_BUSINESS_V3_BUDGET_USD": "0.001"}):
            budget = OutreachProviderBudget(store, KEY)
            with self.assertRaises(ProviderBudgetBlocked):
                budget.reserve_model("gpt-6-luna", [{"content": "input"}], 2800, business_stage="understanding")
            budget.authorize_business_v3()
            with self.assertRaises(ProviderBudgetBlocked):
                budget.reserve_model("gpt-6-luna", [{"content": "input"}], 2800, business_stage="understanding")
        self.assertFalse(store.records("outreach_provider_budget"))


if __name__ == "__main__":
    unittest.main()
