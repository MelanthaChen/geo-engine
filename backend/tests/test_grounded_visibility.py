"""Targeted, offline tests of grounded recommendations and durable query bounds."""
from copy import deepcopy
import os
import unittest
from unittest.mock import patch

from app.experiment.token_usage_profiler import OutreachProviderBudget, ProviderBudgetBlocked
from app.integration.grounded_visibility import (
    PLATFORM_ID, _query_plan, measure_grounded, parse_response, unavailable,
)
from app.integration.visibility_quality import measure_report_visibility
from test_business_report_visibility import Exa, KEY, Records, doc, sample


def response(answer, citations, *, model="gpt-6-luna", status="completed", web=True, ident="resp_test"):
    annotations = []
    for needle, url, title in citations:
        i = answer.index(needle) + len(needle)
        annotations.append({"type": "url_citation", "url": url, "title": title, "start_index": i, "end_index": i})
    return {
        "id": ident, "created_at": 1797400000, "status": status, "model": model,
        "usage": {"input_tokens": 4300, "output_tokens": 320},
        "output": ([{"type": "web_search_call", "status": "completed"}] if web else []) + [{
            "role": "assistant", "type": "message", "status": "completed",
            "content": [{"type": "output_text", "text": answer, "annotations": annotations}],
        }],
    }


TRUSTED = response(
    "1. **Crow Point Inn** — Nearby option.\n2. **Owl House Inn** — Central location.",
    [("Nearby option.", "https://crow.example.net/stay", "Crow Point Inn, Maine"),
     ("Central location.", "https://www.owls.example.com/?campaign=private", "Owl House Inn")],
)


class Provider:
    def __init__(self, value=TRUSTED):
        self.value = value
        self.calls = []

    def run_grounded_recommendation(self, **request):
        self.calls.append(request)
        if isinstance(self.value, Exception):
            raise self.value
        value = deepcopy(self.value)
        value["id"] += f"-{len(self.calls)}"
        return value


class GroundedTests(unittest.TestCase):
    def test_exact_target_identity_position_and_provider_citations(self):
        data = sample()
        row = parse_response(TRUSTED, query=data["queries"][0], identity=data["identity"], source_id="sample")
        self.assertEqual(row["target_position"], 2)
        self.assertEqual(row["citations"], 2)
        self.assertEqual(row["target_citation_urls"], ["https://www.owls.example.com/"])
        self.assertEqual(row["mentions"], 1)
        self.assertEqual(row["recommendations"], 2)
        self.assertTrue(row["target_recommended"])
        self.assertEqual(row["recommendation_entries"][0]["is_target"], False)

    def test_name_alone_is_unresolved_not_absent(self):
        data = sample()
        answer = response("1. Owl House Inn — Somewhere else.", [
            ("Somewhere else.", "https://example.net", "Owl House Inn in another city"),
        ])
        row = parse_response(answer, query=data["queries"][0], identity=data["identity"], source_id="sample")
        self.assertEqual(row["status"], "MEASURED")
        self.assertIsNone(row["target_appeared"])
        self.assertIsNone(row["target_position"])
        self.assertIsNone(row["mentions"])

    def test_real_negative_and_missing_tool_are_distinct(self):
        data = sample()
        args = dict(query=data["queries"][0], identity=data["identity"], source_id="sample")
        cited = [("Nearby option.", "https://crow.example.net", "Crow Point Inn, Maine")]
        result = parse_response(response("1. Crow Point Inn — Nearby option.", cited), **args)
        self.assertIs(result["target_appeared"], False)
        self.assertEqual(result["mentions"], 0)
        model_only = parse_response(response("1. Crow Point Inn — Nearby option.", cited, web=False), **args)
        self.assertEqual(model_only["status"], "UNAVAILABLE")
        self.assertIsNone(model_only["citations"])
        self.assertIsNone(model_only["target_appeared"])
        no_annotation = parse_response(response("1. Crow Point Inn — see https://crow.example.net.", []), **args)
        self.assertEqual(no_annotation["status"], "UNAVAILABLE")

    def test_v3_bounded_typed_web_actions_preserve_citation_proof(self):
        data = sample()
        args = dict(query=data["queries"][0], identity=data["identity"], source_id="sample")
        response = deepcopy(TRUSTED)
        response["output"][0].update(id="ws_one", action={"type": "search"})
        response["output"].insert(1, {"type": "web_search_call", "status": "completed",
                                      "id": "ws_two", "action": {"type": "open_page"}})
        self.assertEqual(parse_response(response, **args)["status"], "UNAVAILABLE")
        row = parse_response(response, **args, web_action_limit=2)
        self.assertEqual(row["target_position"], 2)
        self.assertEqual(row["citations"], 2)
        response["output"][1]["id"] = "ws_one"
        self.assertEqual(parse_response(response, **args, web_action_limit=2)["status"], "UNAVAILABLE")
        response["output"][1]["id"] = "ws_two"
        response["output"][-1]["content"][0]["annotations"] = []
        self.assertEqual(parse_response(response, **args, web_action_limit=2)["status"], "UNAVAILABLE")

    def test_v3_saved_unavailable_two_action_checkpoint_settles_without_resend(self):
        records, data = Records(), sample()
        key = "outreach-v2:inv-saved:business-v3"
        queries = data["queries"][:1]
        query = queries[0]
        with patch.dict(os.environ, {"GEO_OUTREACH_OPENAI_WEB_MODEL": "gpt-6-luna"}):
            budget = OutreachProviderBudget(records, key)
            budget.authorize_business_v3()
            sequence = budget.reserve_model("gpt-6-luna", [{"content": query["text"]}], 1024,
                                            grounded_query_id=query["id"], grounded_sequence=1)
            record_id = _query_plan(records, key, queries, data["identity"]) + ":1"
            saved = unavailable(query, "Previous observation had two web actions.",
                                record_id=record_id, source_id=record_id, reservation_sequence=sequence,
                                protocol="openai-grounded-discovery/v1", provider_response_id="resp_prior",
                                model="gpt-6-luna", web_tool_calls=2,
                                provider_usage={"input_tokens": 12971, "output_tokens": 308})
            records.append("outreach_grounded_observation", saved)
            with self.assertRaises(ProviderBudgetBlocked):
                budget.settle_grounded_model(sequence, query["id"], {**saved, "web_tool_calls": 3})
            for _ in range(2):
                replay_budget = OutreachProviderBudget(records, key)
                replay_budget.authorize_business_v3()
                observations, reason = measure_grounded(
                    queries, data["identity"], budget=replay_budget, store=records, job_key=key,
                    provider_getter=lambda: self.fail("Settling persisted evidence must not call the provider"),
                )
                self.assertIsNone(reason)
                self.assertEqual(observations, [saved])
                self.assertFalse(replay_budget.has_unsettled_provider())
            self.assertEqual(records.get_record(record_id), saved)
            ledger = records.records("outreach_provider_budget")
            self.assertEqual([row["event"] for row in ledger], ["reserve_model", "settle_model"])
            self.assertEqual(ledger[-1]["actual_cost_usd"], 0.50)
            self.assertEqual(ledger[-1]["web_tool_calls"], 2)

    def test_two_distinct_platforms_and_no_duplicate_requests(self):
        records, grounded = Records(), Provider()
        exa = Exa([[doc(1, "Owl House Inn", "https://owls.example.com/")], [], []])
        env = {"GEO_OUTREACH_VISIBILITY_JOB_KEY": KEY, "GEO_OUTREACH_OPENAI_WEB_MODEL": "gpt-6-luna"}
        with patch.dict(os.environ, env):
            for _ in range(2):
                report = measure_report_visibility(sample(), budget=OutreachProviderBudget(records, KEY),
                    store=records, job_key=KEY, provider=exa, grounded_provider=grounded)
        self.assertEqual(len(grounded.calls), 3)
        self.assertEqual(len(exa.queries), 3)
        self.assertTrue(all("Owl House Inn" not in call["discovery_query"] and
                            "owls.example.com" not in call["discovery_query"] for call in grounded.calls))
        self.assertEqual({row["platform_id"] for row in report["visibility"]["observations"]}, {"exa", PLATFORM_ID})
        self.assertEqual(report["competitors"][0]["platform_id"], PLATFORM_ID)
        summary = next(row for row in report["visibility"]["summary"]
                       if row["platform_id"] == PLATFORM_ID and row["category"] == "All measured queries")
        self.assertEqual(summary["target_recommendation_frequency"], 1.0)
        self.assertTrue(all(row.get("related_observation_ids") for row in report["recommendations"]))
        self.assertLess(OutreachProviderBudget(records, KEY).committed_and_reserved_cost, 5)

    def test_uncertain_web_outcome_prevents_all_retries_and_further_paid_queries(self):
        records, grounded, exa = Records(), Provider(TimeoutError()), Exa([])
        env = {"GEO_OUTREACH_VISIBILITY_JOB_KEY": KEY, "GEO_OUTREACH_OPENAI_WEB_MODEL": "gpt-6-luna"}
        with patch.dict(os.environ, env):
            for _ in range(2):
                report = measure_report_visibility(sample(), budget=OutreachProviderBudget(records, KEY),
                    store=records, job_key=KEY, provider=exa, grounded_provider=grounded)
        self.assertEqual(len(grounded.calls), 1)
        self.assertEqual(len(exa.queries), 0)
        self.assertEqual(report["quality"]["status"], "INCOMPLETE_DRAFT")
        self.assertEqual(len(records.records("outreach_provider_budget")), 1)


if __name__ == "__main__":
    unittest.main()
