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



GROUNDED_RETRY_PROTOCOL = "reviewed-settled-grounded-retry/v1"


def validate_grounded_retry_source(prior):
    """Return the single retry candidate, without treating the failed row as absence."""
    from app.integration.grounded_visibility import PLATFORM_ID, PROTOCOL

    report = prior.get("report_evidence") or {}
    live = (report.get("final_study") or {}).get("expanded_grounded") or {}
    rows, queries = live.get("observations") or [], live.get("queries") or []
    if (prior.get("report_version") != EXPERIMENT_DEPTH_FINAL_VERSION
            or (report.get("quality") or {}).get("status") != "READY_FOR_ADMIN_REVIEW"
            or live.get("platform_id") != PLATFORM_ID or live.get("status") != "PARTIAL"
            or live.get("attempt_history")
            or len(rows) != 2 or len(queries) != 2
            or any(not isinstance(q, dict) or not isinstance(q.get("id"), str) or not q["id"]
                   or not isinstance(q.get("text"), str) or not q["text"] for q in queries)
            or len({q["id"] for q in queries}) != 2
            or any(not isinstance(r, dict) or r.get("query_id") != q["id"] or r.get("platform_id") != PLATFORM_ID
                   or r.get("protocol") != PROTOCOL or not r.get("provider_response_id") or not r.get("record_id")
                   for r, q in zip(rows, queries))
            or len({r["provider_response_id"] for r in rows}) != len(rows)):
        raise ValueError("The reviewed report has no unique settled failed grounded attempt to retry")
    failed = [(q, r) for q, r in zip(queries, rows)
              if r.get("status") == "UNAVAILABLE" and r.get("target_resolution") == "FAILED"
              and r.get("target_appeared") is None and isinstance(r.get("reason"), str) and r["reason"]]
    if len(failed) != 1 or sum(row.get("status") == "MEASURED" for row in rows) != 1:
        raise ValueError("Exactly one failed and one measured grounded response are required")
    return failed[0]


def _retry_diagnostics(response):
    """Persist bounded structural diagnostics, not raw reasoning or arbitrary provider errors."""
    from app.integration.grounded_visibility import _get

    output = _get(response, "output") or []
    tools = [item for item in output if _get(item, "type") == "web_search_call"]
    messages = [item for item in output if _get(item, "type") == "message" and _get(item, "role") == "assistant"]
    blocks = [part for item in messages if _get(item, "status") == "completed"
              for part in _get(item, "content", []) or [] if _get(part, "type") == "output_text"]
    status = _get(response, "status")
    incomplete = _get(_get(response, "incomplete_details"), "reason")
    return {"response_status": status if status in {"completed", "incomplete", "failed", "cancelled"} else "other",
            "incomplete_reason": incomplete if incomplete in {"max_output_tokens", "content_filter"} else None,
            "completed_web_actions": sum(_get(item, "status") == "completed" for item in tools),
            "completed_text_blocks": len(blocks)}


def retry_failed_grounded(prior, discovery, *, db, audit, store, job_key, budget, provider_getter=None):
    """Only one new attempt, on the archived failed query with the same text and measurement."""
    import hashlib

    from app.experiment.token_usage_profiler import ProviderBudgetBlocked
    from app.integration.business_versions import EXPERIMENT_GROUNDED_RETRY_VERSION
    from app.integration.evidence_recovery import _exact_timestamp, _prior_ledger
    from app.integration.grounded_expansion import _configured_provider, _exact_expanded_queries
    from app.integration.grounded_visibility import MODEL, PROTOCOL, TOP_K, _INSTRUCTIONS, _get, parse_response

    query, previous = validate_grounded_retry_source(prior)
    if (not job_key.endswith(":" + EXPERIMENT_GROUNDED_RETRY_VERSION)
            or budget.job_key != job_key or not prior.get("record_id")
            or store.get_record(prior["record_id"]) != prior):
        raise ValueError("The retry must use the exact persisted reviewed report")
    report = deepcopy(prior["report_evidence"])
    final = report["final_study"]
    expanded = final["expanded_grounded"]
    identity = report.get("identity") or {}
    captures = {p["id"]: p for p in discovery.get("pages") or []}
    if (identity.get("status") != "VERIFIED" or any(
        identity.get(k) != (discovery.get("identity") or {}).get(k) for k in ("business_name", "website", "location", "address")
    ) or any(p["id"] not in captures or p["url"] != captures[p["id"]]["url"]
             or p["content_sha256"] != captures[p["id"]]["content_sha256"] for p in report["pages"])):
        raise ValueError("The verified business identity or website captures changed")
    queries = _exact_expanded_queries(report, store=store, job_key=job_key)
    if not queries or expanded["queries"] != queries:
        raise ValueError("Grounded retry requires the exact earlier expanded Exa query plan")
    old_key = job_key.rpartition(":")[0] + ":" + EXPERIMENT_DEPTH_FINAL_VERSION
    old_prefix = "outreach-grounded:" + hashlib.sha256(old_key.encode()).hexdigest()[:24]
    ex_plan = store.get_record(old_prefix + ":plan") or {}
    ledger, closed = _prior_ledger(store, old_key)
    if (not closed or ex_plan.get("queries") != queries or ex_plan.get("protocol") != PROTOCOL
            or ex_plan.get("model") != MODEL or ex_plan.get("target_website") != identity["website"]
            or ex_plan.get("top_k") != TOP_K):
        raise ValueError("Prior grounded plan or ledger did not match the exact reviewed query cohort")
    for ordinal, row in enumerate(expanded["observations"], 1):
        row_id = f"{old_prefix}:{ordinal}"
        archived = store.get_record(row_id) or {}
        seq = row.get("reservation_sequence")
        reserved = ledger["reserve_model"].get(seq) or {}
        settled = ledger["settle_model"].get(seq) or {}
        if (row.get("record_id") != row_id or row.get("source_id") != row_id
                or not _exact_timestamp(row.get("measured_at"))
                or archived != {k: v for k, v in row.items() if k != "target_resolution"}
                or reserved.get("grounded_sequence") != ordinal
                or reserved.get("grounded_query_id") != row.get("query_id")
                or settled.get("grounded_query_id") != row.get("query_id")
                or settled.get("provider_response_id") != row.get("provider_response_id")):
            raise ValueError("A prior grounded attempt is not corroborated by its archived response and usage")

    # Keep the exact query, the same tool, attribution gate and up-to-five
    # recommendation limit. The new instructions constrain verbosity only.
    instructions = (_INSTRUCTIONS + " Answer with just the numbered lines or the required no-result marker. "
                    "No intro, heading, summary, follow-up, or code block. Use one short sentence per entry, "
                    "with its provider citation beside the claim on the same line. Keep the answer under 160 words. "
                    "Do not infer amenities or accessibility features from unrelated descriptions.")
    output_cap = budget.GROUNDED_RETRY_MAX_OUTPUT_TOKENS
    prefix = "outreach-grounded:" + hashlib.sha256(job_key.encode()).hexdigest()[:24]
    plan_id = prefix + ":retry-plan"
    first_id = previous["record_id"]
    attempt_id = prefix + ":1"
    plan = {"record_id": plan_id, "protocol": GROUNDED_RETRY_PROTOCOL, "job_key": job_key,
            "reviewed_result_id": prior["record_id"], "prior_attempt_id": first_id,
            "target_website": identity["website"], "query": query, "model": MODEL, "top_k": TOP_K,
            "instructions_sha256": hashlib.sha256(instructions.encode()).hexdigest(), "max_output_tokens": output_cap}

    def metadata(status, reason=None):
        final["grounded_retry"] = {"protocol": GROUNDED_RETRY_PROTOCOL, "status": status,
                                    "query_id": query["id"], "prior_attempt_id": first_id,
                                    "plan_id": plan_id, "reason": reason}

    if store.get_record(plan_id) is None:
        store.append("outreach_grounded_retry_plan", plan)
    if store.get_record(plan_id) != plan:
        raise ValueError("Persisted grounded retry plan drifted; no replacement request was made")
    budget.bind_grounded_retry(query, instructions, first_id)
    result = store.get_record(attempt_id)
    if result is None:
        try:
            provider = (provider_getter or _configured_provider)()
            seq = budget.reserve_model(MODEL, [{"content": instructions}, {"content": query["text"]}],
                                       output_cap, grounded_query_id=query["id"], grounded_sequence=1)
        except ProviderBudgetBlocked:
            metadata("BLOCKED", "No usable retry reservation; the original observations remain unchanged.")
            return report
        try:
            response = provider.run_grounded_recommendation(
                system_prompt=instructions, discovery_query=query["text"], model=MODEL, max_tokens=output_cap,
            )
        except Exception:
            metadata("BLOCKED", "The single provider call did not return a response; no automatic retry was made.")
            return report
        result = parse_response(response, query=query, identity=identity, source_id=attempt_id,
                                web_action_limit=budget.grounded_web_action_limit)
        usage = _get(response, "usage")
        result.update(record_id=attempt_id, reservation_sequence=seq, prior_attempt_id=first_id,
                      provider_usage={"input_tokens": _get(usage, "input_tokens"),
                                      "output_tokens": _get(usage, "output_tokens")},
                      response_diagnostics=_retry_diagnostics(response), retry_protocol=GROUNDED_RETRY_PROTOCOL)
        store.append("outreach_grounded_observation", result)
        if store.get_record(attempt_id) != result:
            raise ProviderBudgetBlocked("Grounded retry observation could not be archived before usage settlement")
    if (result.get("record_id") != attempt_id or result.get("source_id") != attempt_id
            or result.get("query_id") != query["id"] or result.get("protocol") != PROTOCOL
            or result.get("prior_attempt_id") != first_id or result.get("retry_protocol") != GROUNDED_RETRY_PROTOCOL):
        raise ValueError("Saved grounded retry does not match the exact failed-query plan")
    try:
        if budget.grounded_model_pending(result.get("reservation_sequence"), query["id"]):
            budget.settle_grounded_model(result["reservation_sequence"], query["id"], result)
    except ProviderBudgetBlocked:
        metadata("BLOCKED", "The response was archived but its usage could not be settled; no additional call was made.")
        return report
    if result.get("provider_response_id") in {r.get("provider_response_id") for r in expanded["observations"]}:
        metadata("BLOCKED", "The provider response duplicated a prior response; it cannot count as a new observation.")
        return report

    seen = result.get("target_appeared")
    status = result.get("status")
    result["target_resolution"] = ("FAILED" if status != "MEASURED" else
                                   "VERIFIED_PRESENT" if seen is True else "VERIFIED_ABSENT" if seen is False else
                                   "UNRESOLVED")
    expanded["observations"] = [deepcopy(result) if row["record_id"] == first_id else row
                                for row in expanded["observations"]]
    expanded["attempt_history"] = [deepcopy(previous)]
    expanded["status"] = final["status"] = "COMPLETE" if status == "MEASURED" else "PARTIAL"
    expanded["reason"] = None if status == "MEASURED" else result["reason"]
    metadata("COMPLETE" if status == "MEASURED" else "FAILED", expanded["reason"])
    final["grounded_retry"]["attempt_id"] = attempt_id
    return report
