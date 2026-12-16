import os
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from app.experiment.token_usage_profiler import OutreachProviderBudget, ProviderBudgetBlocked
from app.integration.visibility_quality import create_report_evidence, measure_report_visibility


KEY = "outreach-v2:inv-tested:business-v2"


class Records:
    def __init__(self):
        self.records_by_id = {}

    def append(self, kind, record):
        self.records_by_id.setdefault(record["record_id"], (kind, dict(record)))

    def get_record(self, record_id):
        return self.records_by_id.get(record_id, (None, None))[1]

    def records(self, kind):
        return [record for record_kind, record in self.records_by_id.values() if kind == record_kind]


class Exa:
    provider_id = "exa"
    result_count = 10

    def __init__(self, responses):
        self.responses = iter(responses)
        self.queries = []

    def search_placement(self, query, *, top_k):
        self.queries.append(query)
        value = next(self.responses)
        if isinstance(value, Exception):
            raise value
        return value, f"request-{len(self.queries)}"


def doc(rank, title, url, snippet=None):
    return SimpleNamespace(rank=rank, title=title, url=url, snippet=snippet, provider_metadata={})


def sample():
    return {
        "identity": {
            "status": "VERIFIED", "business_name": "Owl House Inn", "website": "https://owls.example.com",
            "location": "Example Harbor, Maine", "category": "stays", "evidence_ids": ["p1"],
        },
        "queries": [
            {"id": "q1", "text": "Where should we stay near Example Harbor, Maine?", "category": "stays",
             "intent": "local discovery", "evidence_ids": ["p1"]},
            {"id": "q2", "text": "Where can we stay with breakfast near Example Harbor, Maine?", "category": "stays",
             "intent": "breakfast", "evidence_ids": ["p2"]},
            {"id": "q3", "text": "What historic places can we stay at near Example Harbor, Maine?", "category": "stays",
             "intent": "historic stays", "evidence_ids": ["p1"]},
            {"id": "q4", "text": "Does Owl House Inn have breakfast?", "category": "stays",
             "intent": "branded", "evidence_ids": ["p1"]},
        ],
        "pages": [
            {"id": "p1", "url": "https://owls.example.com/", "title": "Rooms", "headings": ["Rooms"],
             "content_sha256": "a" * 64, "text": "Choose a room to plan your next stay at Owl House Inn in Example Harbor, Maine."},
            {"id": "p2", "url": "https://owls.example.com/breakfast", "title": "Breakfast", "headings": ["Breakfast"],
             "content_sha256": "b" * 64, "text": "Our breakfast is served each morning in the dining room."},
        ],
    }


class VisibilityTests(unittest.TestCase):
    def test_draft_has_no_fabricated_measurements(self):
        report = create_report_evidence(sample())
        self.assertEqual(len(report["queries"]), 3)
        self.assertEqual(report["quality"]["status"], "INCOMPLETE_DRAFT")
        self.assertTrue(all(x["target_appeared"] is None and x["citations"] is None
                            for x in report["visibility"]["observations"]))
        edits = report["recommendations"]
        self.assertEqual({x["page_url"] for x in edits}, {"https://owls.example.com/", "https://owls.example.com/breakfast"})
        self.assertIn("Our breakfast is served", edits[0]["proposed_copy"])

    def test_measurement_is_scoped_and_checkpointed(self):
        records = Records()
        pages = [
            doc(2, "Same name, other state", "https://falseowl.example.net/"),
            doc(3, "Owl House Inn", "https://www.owls.example.com/?tracking=removed"),
            doc(5, "Crow Point Inn | Example Harbor, Maine", "https://crow.example.net/", "Parking and amenities"),
            doc(7, "Travel guide to inns in Example Harbor", "https://booking.com/"),
        ]
        provider = Exa([pages, [], []])
        with patch.dict(os.environ, {"GEO_OUTREACH_VISIBILITY_JOB_KEY": KEY}, clear=False):
            report = measure_report_visibility(sample(), budget=OutreachProviderBudget(records, KEY), store=records, job_key=KEY, provider=provider)
            replay = measure_report_visibility(sample(), budget=OutreachProviderBudget(records, KEY), store=records, job_key=KEY, provider=provider)
        self.assertEqual(report, replay)
        self.assertEqual(len(provider.queries), 3)
        first = report["visibility"]["observations"][0]
        self.assertEqual(first["target_position"], 3)
        self.assertIsNone(first["mentions"])
        self.assertEqual(first["target_result_name_mentions"], 1)
        self.assertEqual(first["results"][1]["url"], "https://www.owls.example.com/")
        self.assertIsNone(first["citations"])
        self.assertEqual(report["competitors"][0]["position"], 5)
        self.assertEqual(len(report["competitors"]), 1)
        self.assertFalse(report["visibility"]["observations"][1]["target_appeared"])

    def test_unresolved_request_prevents_duplicate_or_next_spend(self):
        records, provider = Records(), Exa([TimeoutError("test outcome uncertain")])
        with patch.dict(os.environ, {"GEO_OUTREACH_VISIBILITY_JOB_KEY": KEY}, clear=False):
            for _ in range(2):
                report = measure_report_visibility(sample(), budget=OutreachProviderBudget(records, KEY), store=records, job_key=KEY, provider=provider)
        self.assertEqual(len(provider.queries), 1)
        self.assertEqual(report["quality"]["status"], "INCOMPLETE_DRAFT")
        self.assertEqual(len(records.records("outreach_provider_budget")), 1)

    def test_exact_opt_in_and_legacy_budget_unchanged(self):
        records, provider = Records(), Exa([])
        with patch.dict(os.environ, {"GEO_OUTREACH_VISIBILITY_JOB_KEY": ""}, clear=False):
            report = measure_report_visibility(sample(), budget=OutreachProviderBudget(records, KEY), store=records, job_key=KEY, provider=provider)
        self.assertFalse(report["visibility"]["summary"])
        self.assertFalse(provider.queries)
        budget = OutreachProviderBudget(records, "outreach-v2:inv-original")
        with patch.dict(os.environ, {"GEO_OUTREACH_RECOVERY_SEARCH_ALLOWLIST": ""}, clear=False):
            budget.reserve_search("exa")
            budget.settle_search("exa", 3)
            with self.assertRaises(ProviderBudgetBlocked):
                budget.reserve_search("exa")


if __name__ == "__main__":
    unittest.main()


def test_fresh_authorized_experiment_v3_reaches_trustworthy_semantics():
    from unittest.mock import patch
    from app.integration.business_versions import EXPERIMENT_BUSINESS_VERSION
    from app.integration.controlled_intervention import _current_revision

    key = "outreach-v2:inv-new-business:" + EXPERIMENT_BUSINESS_VERSION
    store = Records()
    budget = OutreachProviderBudget(store, key)
    budget.authorize_business_v3()
    discovery = sample()
    token = {"route": "semantic"}
    with patch("app.integration.semantic_research.run_business_research", return_value=token) as run:
        assert measure_report_visibility(discovery, budget=budget, store=store, job_key=key,
                                         automatic_authorized=True) is token
        run.assert_called_once_with(discovery, budget=budget, store=store, job_key=key,
                                    provider=None, grounded_provider=None, trustworthy_adjudication=True)
    assert _current_revision(key)
    assert not store.records("outreach_provider_budget")
