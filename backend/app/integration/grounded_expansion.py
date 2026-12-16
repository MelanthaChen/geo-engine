"""Additional web-grounded sample for the two exact previously measured Exa intents."""
from copy import deepcopy

from app.experiment.token_usage_profiler import ProviderBudgetBlocked
from app.integration.business_versions import EXPERIMENT_DEPTH_FINAL_VERSION, EXPERIMENT_DEPTH_VERSION
from app.integration.evidence_recovery import _settled_exact_exa
from app.integration.grounded_visibility import PLATFORM_ID, grounded_competitors, measure_grounded, _same_name
from app.integration.semantic_research import collect_competitor_pages
from app.integration.visibility_quality import _format_queries, _host


PROTOCOL = "same-intent-web-grounded-extension/v1"


def _exact_expanded_queries(report, *, store, job_key):
    depth = (report.get("deep_study") or {}).get("expanded_discovery") or {}
    identity = report.get("identity") or {}
    queries = depth.get("queries") or []
    observations = depth.get("observations") or []
    if (depth.get("protocol") != "bounded-geo-depth/v1" or depth.get("status") != "COMPLETE"
            or depth.get("platform_id") != "exa" or identity.get("status") != "VERIFIED"
            or not _host(identity.get("website")) or not identity.get("business_name")
            or not isinstance(queries, list) or len(queries) != 2 or len(observations) != 2
            or any(not isinstance(q, dict) or not isinstance(q.get("id"), str) or not q["id"] for q in queries)
            or len({q["id"] for q in queries}) != 2
            or not all(isinstance(row, dict) and row.get("platform_id") == "exa"
                       and row.get("status") == "MEASURED" for row in observations)):
        return []
    original_queries = {row["id"]: row for row in _format_queries(report)}
    base, _, _ = job_key.rpartition(":")
    source_keys = [base + ":" + EXPERIMENT_DEPTH_VERSION]
    baseline = (report.get("visibility") or {}).get("observations") or []
    for query, exa in zip(queries, observations):
        prior_grounded = [row for row in baseline if row.get("platform_id") == PLATFORM_ID
                          and row.get("query_id") == query["id"]]
        if (original_queries.get(query["id"]) != query or exa.get("query_id") != query["id"]
                or len(prior_grounded) != 1
                or prior_grounded[0].get("status") == "MEASURED"
                or prior_grounded[0].get("target_resolution") != "UNSAMPLED"
                or any(prior_grounded[0].get(k) for k in ("measured_at", "provider_response_id", "source_id"))
                or not _settled_exact_exa(store, source_keys, queries, identity, exa)):
            return []
    return deepcopy(queries)


def _configured_provider():
    from app.core.config import settings
    from app.providers import ProviderManager

    if not settings.OPENAI_API_KEY:
        raise ProviderBudgetBlocked("No authorized OpenAI project configuration")
    return ProviderManager.get_provider("chatgpt")


def expand_grounded(report, *, budget, store, job_key, provider_getter=None,
                    enable_new_work=True, crawler=None):
    """Keep this disjoint from historical visibility and all paired-study samples."""
    out = {"protocol": PROTOCOL, "status": "BLOCKED", "platform_id": PLATFORM_ID, "queries": [],
           "observations": [], "competitors": [], "competitor_evidence": [], "reason": None,
           "interpretation": "One OpenAI Responses API web-search answer per previously expanded intent. "
                             "Not an Exa position, consumer ChatGPT result, or treatment effect."}
    if (not isinstance(job_key, str) or not job_key.endswith(":" + EXPERIMENT_DEPTH_FINAL_VERSION)
            or budget is None or budget.job_key != job_key):
        return {**out, "reason": "No exact reviewed-study job budget was bound."}
    queries = _exact_expanded_queries(report, store=store, job_key=job_key)
    if not queries:
        return {**out, "reason": "The previous two settled Exa intents could not be verified against the frozen reports."}
    out["queries"] = queries
    try:
        budget.bind_final_grounded_queries(queries)
        projection = budget.final_study_projection()
    except ProviderBudgetBlocked:
        return {**out, "reason": "No authorized cumulative provider budget was bound."}
    out["budget_projection"] = projection
    observations, reason = measure_grounded(
        queries, report["identity"], budget=budget, store=store, job_key=job_key,
        provider_getter=provider_getter or _configured_provider,
        replay_only=not enable_new_work or not projection["within_ceiling"],
    )
    response_ids = set()
    earlier_ids = {r.get("provider_response_id") for r in report["visibility"]["observations"]
                   if r.get("provider_response_id")}
    for raw in observations:
        response_id = raw.get("provider_response_id")
        if response_id and (response_id in earlier_ids or response_id in response_ids):
            reason = "A provider response identity was reused; it cannot count as a distinct new measurement."
            continue
        if response_id:
            response_ids.add(response_id)
        row = deepcopy(raw)
        seen = row.get("target_appeared")
        row["target_resolution"] = (
            "FAILED" if row.get("status") != "MEASURED" else
            "VERIFIED_PRESENT" if seen is True else "VERIFIED_ABSENT" if seen is False else "UNRESOLVED"
        )
        out["observations"].append(row)
    if not projection["within_ceiling"] and not reason:
        reason = "The full two-intent and paired-sample scope would exceed the approved cumulative ceiling."
    out["reason"] = reason
    out["status"] = ("COMPLETE" if reason is None and len(out["observations"]) == 2
                     and all(row["status"] == "MEASURED" for row in out["observations"]) else
                     "PARTIAL" if out["observations"] else "BLOCKED")
    identity = report["identity"]
    target = _host(identity["website"])
    competitors = [
        c for c in grounded_competitors(out["observations"])
        if not _same_name(c["name"], identity["business_name"])
        and _host(c["url"]) != target and not _host(c["url"]).endswith("." + target)
        and not target.endswith("." + _host(c["url"]))
    ]
    # First verified finding per query gets first capture priority; remaining slots
    # may use the next provider-linked candidate. This never adds part of a response.
    by_intent = [next((c for c in competitors if c["query_id"] == q["id"]), None) for q in queries]
    prioritized = [c for c in by_intent if c] + [c for c in competitors if c not in by_intent]
    out["competitors"] = competitors
    if enable_new_work:
        out["competitor_evidence"] = collect_competitor_pages(
            prioritized, store=store, job_key=job_key, crawler=crawler,
        ) if prioritized else []
    return out
