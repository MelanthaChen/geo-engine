from copy import deepcopy
from types import SimpleNamespace

from app.integration import deep_business_study, deep_editorial
from app.integration.research_depth import extend_business_study
from app.providers import ProviderManager


def test_exact_correction_reuses_discovery_and_archives_editorial_before_sampling(monkeypatch):
    frozen = {"status":"COMPLETE", "queries":[{"id":"new", "text":"Where can I stay with a dog?"}],
              "observations":[{"source_id":"exa:fixed", "status":"MEASURED"}]}
    page = {"id":"p", "title":"Rooms", "url":"https://harbor.example/stay", "captured_at":"2026-01-01",
            "content_sha256":"a"*64, "text":"One dog is allowed in the side cottage. Other stays are unchanged."}
    identity = {"status":"VERIFIED","business_name":"Harbor Inn","website":"https://harbor.example/",
                "location":"Bay, ME","address":"1 Coast Road, Bay, ME"}
    prior = {"record_id":"prior", "report_version":"business-v3-experiment-v5",
             "report_evidence":{"identity":identity,"pages":[page],"queries":[],"visibility":{"observations":[]},
                             "recommendations":[],"findings":[],"controlled_intervention":{"status":"COMPLETE","examples":[1,2,3,4]},
                             "quality":{"status":"READY_FOR_ADMIN_REVIEW"},
                             "deep_study":{"status":"PARTIAL","expanded_discovery":frozen,"new_candidate_ids":[],
                                           "evaluations":[],"editorial":{"plan_id":"p0","diagnostics":[{"code":"DUPLICATED_COPY"}]}}}}
    archive = {"prior":deepcopy(prior)}
    store = SimpleNamespace(get_record=lambda key: deepcopy(archive.get(key)),
                            append=lambda kind,item: archive.setdefault(item["record_id"],deepcopy(item)))
    budget = SimpleNamespace(MAX_INPUT_TOKENS_PER_CALL=48000, SEARCH_COST_USD={"exa":.007},
                             EXPERIMENT_REVISION_GROUNDED_RESERVATION_USD=.16,
                             has_unsettled_provider=lambda:False, only_unsettled_controlled_samples=lambda:False,
                             public_spending_summary=lambda:{"reserved_or_accounted_usd":1.8648,"configured_ceiling_usd":2.0})
    edit = {"id":"policy", "source_passages":[{"page_id":"p","quote":"One dog is allowed in the side cottage."}],
            "measurement_facts":[{"page_id":"p","quote":"One dog is allowed in the side cottage."}]}
    calls = []
    def forbidden(*args, **kwargs):
        raise AssertionError("Completed discovery may not be repeated")
    def editor(*args,**kwargs):
        calls.append("paid-eligible")
        assert kwargs["preferred_query_ids"]==["new"]
        assert kwargs["correction_diagnostics"]["plan_id"]=="p0"
        return [], [edit], {"status":"VALIDATED"}
    def evaluator(report,discovery,edits,expanded,**kwargs):
        assert expanded==frozen and edits==[edit]
        assert report["pages"][0]["exact_quotes"] == ["One dog is allowed in the side cottage."]
        return [{"status":"COMPLETE"}]
    monkeypatch.setattr(deep_business_study,"expand_discovery",forbidden)
    monkeypatch.setattr(deep_business_study,"evaluate_candidates",evaluator)
    monkeypatch.setattr(deep_editorial,"select_editorial_candidates",editor)
    monkeypatch.setattr(ProviderManager,"get_provider",lambda *_: object())
    key = "outreach-v2:inv-a:business-v3-experiment-v6"
    for _ in range(2):
        changed = extend_business_study(prior,{"identity":identity,"pages":[page]},
                                        db=None,audit=None,store=store,job_key=key,budget=budget)
        assert changed["deep_study"]["status"]=="COMPLETE"
        assert changed["deep_study"]["expanded_discovery"]==frozen
        assert changed["controlled_intervention"]==prior["report_evidence"]["controlled_intervention"]
        assert archive["prior"]==prior
    assert calls==["paid-eligible"]
