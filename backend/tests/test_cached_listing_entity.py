import unittest
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock

from app.integration.entity_completion import complete_entity
from app.integration.grounded_visibility import PLATFORM_ID

URL = "https://town.example.org/stay/owl-house"
TARGET = "https://owl.example.org/"
ID = dict(status="VERIFIED", business_name="Owl House", address="10 River Rd, South Town, ME, 01234",
          location="South Town, ME", website=TARGET, evidence_ids=["page:2"])
PAGES = [{"url": TARGET, "id": "page:2"}]
ENTRY = dict(position=2, name="Owl House", is_target=None, evidence_ids=["a"], citation_urls=[URL + "/"])
ROW = dict(status="MEASURED", platform_id=PLATFORM_ID, target_resolution="UNRESOLVED",
           provider_response_id="response", source_id="obs", query_id="q", recommendation_entries=[ENTRY],
           citation_evidence=[{"id":"a", "url": URL + "/"}])
EXA = dict(status="MEASURED", platform_id="exa", query_id="q", source_id="archive", provider_request_id="s1",
           results=[dict(is_target=False, title="Owl House Bed & Breakfast | Town", source_id="arch4", url=URL)])
DOC = {"title":"Owl House Bed & Breakfast | Town", "url":URL,
       "text":"Address: 10 River Road, South Town, Maine, 01234. Details."}


class TestCachedListing(unittest.TestCase):
    def setUp(self):
        self.saved = {}
        self.db = SimpleNamespace(get_record=self.saved.get,
            append=lambda kind, data: self.saved.setdefault(data["record_id"], deepcopy(data)))
        self.budget = Mock(job_key="current")
        self.budget.reserve_identity_contents.return_value = 1
        self.budget.identity_contents_pending.side_effect = [True, False]
        self.fetch = Mock(return_value={"requestId":"c2", "results":[DOC], "costDollars":{"total":.001}})

    def run_one(self, row=ROW, search=EXA, identity=ID):
        return complete_entity(row, search, identity, PAGES, store=self.db, job_key="current",
                               budget=self.budget, lookup=self.fetch)

    def test_same_original_row_and_rank_no_replay(self):
        resolved = self.run_one()
        self.assertEqual(resolved["target_position"], 2)
        self.assertEqual(resolved["target_resolution"], "VERIFIED_PRESENT")
        self.assertEqual(resolved["identity_evidence"][0]["address_evidence"],"10 River Road, South Town, Maine, 01234")
        self.assertEqual(self.run_one(),resolved)
        self.fetch.assert_called_once_with(URL)
        self.budget.reserve_identity_contents.assert_called_once_with(URL,"obs")
        self.budget.settle_identity_contents.assert_called_once_with(1,1,.001)
        self.assertIsNone(ENTRY["is_target"])

    def test_no_link_no_search_or_ownership_no_request(self):
        for bad in (dict(EXA,query_id="wrong"),dict(EXA,provider_request_id=None),dict(EXA,results=[])):
            self.assertEqual(self.run_one(search=bad)["target_resolution"],"UNRESOLVED")
        self.assertEqual(self.run_one(identity=dict(ID,address="10 River Rd"))["target_resolution"],"UNRESOLVED")
        self.assertEqual(self.run_one(row=dict(ROW,citation_evidence=[]))["target_resolution"],"UNRESOLVED")
        self.fetch.assert_not_called()

    def test_cache_failures_do_not_validate(self):
        for result in ([], [dict(DOC, text="100 River Road, South Town, ME, 01234")],
                       [dict(DOC, url=URL+"2")], [dict(DOC,title="Several places in South Town")]):
            self.setUp()
            self.fetch.return_value["results"]=result
            self.assertEqual(self.run_one()["target_resolution"],"UNRESOLVED")
            self.budget.settle_identity_contents.assert_called_once()

    def test_unknown_outcome_not_settled(self):
        self.fetch.side_effect=TimeoutError()
        self.assertEqual(self.run_one()["target_resolution"],"UNRESOLVED")
        self.budget.settle_identity_contents.assert_not_called()
