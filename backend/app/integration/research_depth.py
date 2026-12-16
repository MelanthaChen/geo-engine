"""An explicit extended study over a preserved, reviewed business checkpoint."""

from __future__ import annotations

from copy import deepcopy
from decimal import Decimal, ROUND_UP

from app.integration.business_versions import (EXPERIMENT_DEPTH_VERSION, EXPERIMENT_DEPTH_RETRY_VERSION,
                                               EXPERIMENT_DEPTH_LOCKED_VERSION, EXPERIMENT_REFINEMENT_VERSION,
                                               EXPERIMENT_BUSINESS_VERSION)
from app.integration.semantic_research import _exact, _fingerprint


def _money_up(amount: Decimal) -> float:
    return float(amount.quantize(Decimal("0.0001"), rounding=ROUND_UP))


def budget_projection(budget, *, discovery_count=2, candidates=2, live_queries=2, editorial=True):
    from app.experiment.token_usage_profiler import MODEL_TOKEN_PRICING

    summary = budget.public_spending_summary()
    priced = MODEL_TOKEN_PRICING["gpt-6-luna"]
    per_input = Decimal(str(max(priced["input"], priced["cache_write"]))) * Decimal(budget.MAX_INPUT_TOKENS_PER_CALL) / 1_000_000
    per_output = Decimal(str(priced["output"])) / 1_000_000
    # One editorial request + at most two candidates with two complete pairs each.
    added = (Decimal(str(budget.SEARCH_COST_USD["exa"])) * discovery_count
             + ((per_input + 2800 * per_output) if editorial else Decimal(0))
             + (per_input + 1024 * per_output) * (4 * candidates))
    ceiling = Decimal(str(summary["configured_ceiling_usd"]))
    current = Decimal(str(summary["reserved_or_accounted_usd"]))
    extra_grounded = Decimal(str(budget.EXPERIMENT_REVISION_GROUNDED_RESERVATION_USD))
    minimum_live_total = current + added + live_queries * extra_grounded
    return {
        "currency": "USD", "prior_accounted_usd": _money_up(current), "ceiling_usd": _money_up(ceiling),
        "new_scope_upper_bound_usd": _money_up(added),
        "planned_total_upper_bound_usd": _money_up(current + added),
        "scope_fits": current + added <= ceiling, "new_web_grounded_api_queries": 0,
        "optional_live_queries": live_queries,
        "optional_live_total_upper_bound_usd": _money_up(minimum_live_total),
        "optional_live_extra_allocation_usd": _money_up(max(Decimal(0), minimum_live_total - ceiling)),
    }


def _merge_by_id(*groups):
    rows = {}
    for group in groups:
        for row in group:
            ident = row.get("id", row.get("source_id"))
            if ident:
                rows.setdefault(ident, row)
    return list(rows.values())


def _publish_edit_evidence(report, captures, edits):
    """Keep original capture references and attach only independently checked excerpts."""
    available = {p["id"]: p for p in captures}
    listing = {p["id"]: p for p in report["pages"]}
    for edit in edits:
        for source in [*(edit.get("source_passages") or []), *(edit.get("measurement_facts") or [])]:
            page_id, quote = source.get("page_id"), source.get("quote")
            captured = available.get(page_id)
            if not captured or not quote or not _exact(captured["text"], quote):
                raise ValueError("Extended study cannot export unverifiable source wording")
            target = listing.get(page_id)
            if target is None:
                target = {k: captured[k] for k in ("id", "title", "url", "content_sha256", "captured_at")}
                target["excerpt"] = captured["text"][:650]
                listing[page_id] = target
                report["pages"].append(target)
            target["exact_quotes"] = sorted(set(target.get("exact_quotes") or []) | {quote})


def extend_business_study(prior, discovery, *, db, audit, store, job_key, budget):
    """Do not rerun the original public measurements or mutate the original neutral experiment."""
    from app.integration.deep_business_study import expand_discovery, evaluate_candidates
    from app.integration.deep_editorial import select_editorial_candidates
    from app.providers import ProviderManager

    report = deepcopy(prior.get("report_evidence") or {})
    locked = job_key.endswith(":" + EXPERIMENT_DEPTH_LOCKED_VERSION)
    correcting = locked or job_key.endswith(":" + EXPERIMENT_DEPTH_RETRY_VERSION)
    predecessor = (EXPERIMENT_DEPTH_RETRY_VERSION if locked else
                   EXPERIMENT_DEPTH_VERSION if correcting else EXPERIMENT_REFINEMENT_VERSION)
    version = (EXPERIMENT_DEPTH_LOCKED_VERSION if locked else
               EXPERIMENT_DEPTH_RETRY_VERSION if correcting else EXPERIMENT_DEPTH_VERSION)
    if (not job_key.endswith(":" + version)
            or (prior.get("report_version") != predecessor and not (
                version == EXPERIMENT_DEPTH_VERSION and prior.get("report_version") == EXPERIMENT_BUSINESS_VERSION))
            or not prior.get("record_id") or store.get_record(prior["record_id"]) != prior
            or report.get("controlled_intervention", {}).get("status") != "COMPLETE"
            or report.get("quality", {}).get("status") != "READY_FOR_ADMIN_REVIEW"):
        raise ValueError("Extended study requires an intact verified source report")
    identity = discovery.get("identity") or {}
    if identity.get("status") != "VERIFIED" or any(
        identity.get(k) != report.get("identity", {}).get(k)
        for k in ("business_name", "website", "location", "address")
    ):
        raise ValueError("Extended study identity is not the same verified business")
    captures = discovery.get("pages") or []
    indexes = {page["id"]: page for page in captures}
    if (not indexes or len(indexes) != len(captures) or any(
        old.get("content_sha256") != indexes.get(old["id"], {}).get("content_sha256")
        or old.get("url") != indexes.get(old["id"], {}).get("url") for old in report["pages"]
    )):
        raise ValueError("A prior website capture changed; extended study did not run")
    previous_depth = deepcopy(report.get("deep_study") or {})
    if correcting and (previous_depth.get("status") != "PARTIAL" or previous_depth.get("new_candidate_ids")
            or previous_depth.get("evaluations") or not previous_depth.get("editorial", {}).get("plan_id")
            or previous_depth.get("expanded_discovery", {}).get("status") != "COMPLETE"):
        raise ValueError("Correction requires previously measured intents but no accepted or tested new candidate")
    existing = report.get("recommendations") or []
    projection_id = "outreach-depth-budget:" + job_key
    checkpoint = store.get_record(projection_id)
    if checkpoint is None:
        projection = budget_projection(budget, discovery_count=0 if correcting else 2, editorial=not locked)
        checkpoint = {"record_id": projection_id, "source": prior["record_id"], "projection": projection}
        store.append("outreach_depth_budget", checkpoint)
        if store.get_record(projection_id) != checkpoint:
            raise ValueError("Extended study budget plan was not persisted")
    if checkpoint.get("source") != prior["record_id"]:
        raise ValueError("Extended study budget plan belongs to a different checkpoint")
    projection = checkpoint["projection"]
    depth = report["deep_study"] = {
        "protocol": "bounded_business_study/v1", "status": "PARTIAL",
        "budget_projection": projection, "captured_pages_reviewed": len(captures),
        "captured_characters_available": sum(len(page["text"]) for page in captures),
        "new_candidate_ids": [], "evaluations": [],
        "limitations": ["New search placements and controlled answer samples are separate from public-platform ranking."],
        **({"editorial_predecessor": previous_depth["editorial"],
            "expanded_discovery": previous_depth["expanded_discovery"],
            "corrected_consumer_touchpoints": True} if correcting else {}),
    }
    if not projection["scope_fits"]:
        depth["limitations"].append("The complete proposed study did not fit the approved cumulative ceiling; no new calls were issued.")
        return report

    # The API placeholders and original measurements remain byte-for-byte intact in the report.
    expanded = (previous_depth["expanded_discovery"] if correcting else
                expand_discovery(deepcopy(report), discovery, store=store, job_key=job_key, budget=budget))
    depth["expanded_discovery"] = expanded
    raw_queries = _merge_by_id(report["queries"], expanded.get("queries") or [])
    extra_observations = expanded.get("observations") or []
    observations = deepcopy(report["visibility"]["observations"]) + extra_observations
    compared_pages = _merge_by_id(report.get("competitor_evidence") or [], expanded.get("competitor_evidence") or [])
    editorial_id = "outreach-depth-editorial-selected:" + _fingerprint(job_key)[:24]
    editorial_binding = _fingerprint([prior["record_id"], raw_queries, extra_observations, compared_pages])
    archived = store.get_record(editorial_id)
    if archived is not None:
        if archived.get("binding") != editorial_binding:
            raise ValueError("The frozen editorial selection does not match the captured research inputs")
        findings, edits, editorial = deepcopy(archived["selection"])
    else:
        archived_response_id = "outreach-semantic:" + _fingerprint(job_key)[:24] + ":analysis"
        if budget.has_unsettled_provider() and store.get_record(archived_response_id) is None:
            depth["limitations"].append("A provider request is unreconciled; no unrelated paid stages were started.")
            return report
        if locked:
            from app.integration.deep_editorial import compile_archived_editorial

            source_job_key = job_key.rpartition(":")[0] + ":" + EXPERIMENT_DEPTH_RETRY_VERSION
            findings, edits, editorial = compile_archived_editorial(
                captures, raw_queries, identity, observations, compared_pages, store=store,
                source_job_key=source_job_key, prior_edits=existing,
                correction_diagnostics=previous_depth.get("editorial_predecessor"),
                preferred_query_ids=[q["id"] for q in expanded.get("queries") or []],
            )
        else:
            findings, edits, editorial = select_editorial_candidates(
                captures, raw_queries, identity, observations, compared_pages,
                provider=ProviderManager.get_provider("chatgpt"), budget=budget, store=store, job_key=job_key,
                prior_edits=existing,
                **({"correction_diagnostics": previous_depth["editorial"],
                    "preferred_query_ids": [q["id"] for q in expanded.get("queries") or []]} if correcting else {}),
            )
        if not budget.has_unsettled_provider():
            selection = {"record_id": editorial_id, "binding": editorial_binding,
                         "selection": [findings, edits, editorial]}
            store.append("outreach_depth_editorial_selected", selection)
            if store.get_record(editorial_id) != selection:
                raise ValueError("The validated editorial selection was not sealed")
    depth["editorial"] = editorial
    _publish_edit_evidence(report, captures, edits)
    report["recommendations"] = existing + edits
    report["findings"] = (report.get("findings") or []) + findings
    depth["new_candidate_ids"] = [edit["id"] for edit in edits]
    if budget.has_unsettled_provider() and not budget.only_unsettled_controlled_samples():
        depth["limitations"].append("A provider request is unreconciled; testing of new copy was not started.")
        return report

    evaluations = evaluate_candidates(report, discovery, edits, expanded, db=db, audit=audit,
                                      store=store, job_key=job_key, budget=budget)
    depth["evaluations"] = evaluations
    complete = [item for item in evaluations if item.get("status") == "COMPLETE"]
    if not edits:
        depth["limitations"].append("No additional edit met the evidence and editorial requirements; none was invented.")
    elif not complete:
        depth["limitations"].append("No new intervention had a complete comparable controlled evaluation.")
    if expanded.get("status") == "COMPLETE" and complete:
        depth["status"] = "COMPLETE" if len(complete) == len(edits) else "PARTIAL"
    return report
