"""Complete separately identified live baselines and an optional competitive follow-up."""

from copy import deepcopy

from app.integration.business_versions import EXPERIMENT_DEPTH_FINAL_VERSION, allowed_reviewed_sources


def finalize_study(prior, discovery, *, db, audit, store, job_key, budget):
    from app.integration.competitive_followup import evaluate_competitive_followup
    from app.integration.grounded_expansion import expand_grounded

    if (not job_key.endswith(":" + EXPERIMENT_DEPTH_FINAL_VERSION)
            or prior.get("report_version") not in allowed_reviewed_sources(EXPERIMENT_DEPTH_FINAL_VERSION)
            or not prior.get("record_id") or store.get_record(prior["record_id"]) != prior):
        raise ValueError("Final study must adopt an exact persisted reviewed report")
    report = deepcopy(prior["report_evidence"])
    depth = report.get("deep_study") or {}
    expanded = depth.get("expanded_discovery") or {}
    if (expanded.get("status") != "COMPLETE" or (report.get("quality") or {}).get("status") != "READY_FOR_ADMIN_REVIEW"):
        raise ValueError("Final study needs a completed, verified expanded Exa cohort")
    identity = report.get("identity") or {}
    captures = {p["id"]: p for p in discovery.get("pages") or []}
    if (identity.get("status") != "VERIFIED" or any(
        identity.get(k) != (discovery.get("identity") or {}).get(k) for k in ("business_name", "website", "location", "address")
    ) or any(p["id"] not in captures or p["url"] != captures[p["id"]]["url"]
             or p["content_sha256"] != captures[p["id"]]["content_sha256"] for p in report["pages"])):
        raise ValueError("The verified business identity or website captures changed")
    # Never add results into the original frozen rows. The extended cohort has independent provenance.
    live = expand_grounded(deepcopy(report), budget=budget, store=store, job_key=job_key)
    final = report["final_study"] = {
        "protocol": "approved-business-baseline-extension/v1",
        "status": live.get("status", "NOT_RUN"),
        "expanded_grounded": live,
        "competitive_evaluation": {"status": "NOT_RUN", "reason": "No completed source-only intervention was eligible for a separate competitive study."},
        "scope": "Expanded web-grounded answers are not consumer-platform measurements. Original tests and observations were kept unchanged.",
    }
    if budget.has_unsettled_provider() and not budget.only_unsettled_controlled_samples():
        final["competitive_evaluation"] = {"status": "NOT_RUN", "reason": "A provider outcome was unreconciled; additional paid sampling was not permitted."}
        return report

    recs = {row["id"]: row for row in report.get("recommendations") or [] if row.get("id")}
    eligible = [item for item in depth.get("evaluations") or []
                if item.get("mode") == "source_only_fact_extraction" and item.get("status") == "COMPLETE"
                and item.get("recommendation_id") in recs]
    if not eligible:
        return report
    # Select the first previously reviewed intervention, before any competitive outcome.
    first = eligible[0]
    candidate = recs[first["recommendation_id"]]
    query_id = first.get("query_id")
    fresh = [row for row in live.get("observations") or []
             if row.get("query_id") == query_id and row.get("status") == "MEASURED"]
    candidates = [row for row in live.get("competitors") or [] if row.get("query_id") == query_id]
    snapshots = [row for row in live.get("competitor_evidence") or [] if row.get("query_id") == query_id]
    old_rows = [row for row in expanded.get("observations") or [] if row.get("query_id") == query_id]
    old_candidates = [row for row in expanded.get("competitors") or [] if row.get("query_id") == query_id]
    old_snapshots = [row for row in expanded.get("competitor_evidence") or [] if row.get("query_id") == query_id]
    extension = {
        "observations": old_rows + fresh,
        "competitors": old_candidates + candidates,
        "competitor_evidence": old_snapshots + snapshots,
    }
    final["competitive_evaluation"] = evaluate_competitive_followup(
        report, discovery, candidate, first, extension, db=db, audit=audit, store=store,
        job_key=job_key, budget=budget,
    )
    # Retain the qualified public comparison sources separately; do not change prior competitor evidence.
    final["competitive_sources"] = snapshots
    return report
