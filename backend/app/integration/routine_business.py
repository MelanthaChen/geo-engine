"""A single consent-bound research job, from first-party capture to bounded evaluation."""
from copy import deepcopy
from decimal import Decimal

from app.experiment.token_usage_profiler import MODEL_TOKEN_PRICING, ProviderBudgetBlocked
from app.integration.controlled_intervention import _hash, _persist
from app.integration.semantic_research import _norm

ROUTINE_PROTOCOL = "business-routine-research/v1"
FOUNDATION = "outreach-routine-foundation:"
SAMPLES_PER_COMPARISON = 4


def _model_hold(budget, output):
    rates = MODEL_TOKEN_PRICING["gpt-6-luna"]
    return (Decimal(budget.MAX_INPUT_TOKENS_PER_CALL) * Decimal(str(max(rates["input"], rates["cache_write"])))
            + Decimal(output) * Decimal(str(rates["output"]))) / Decimal(1_000_000)


def _remaining(budget):
    summary = budget.public_spending_summary()
    return Decimal(str(summary["configured_ceiling_usd"])) - Decimal(str(summary["reserved_or_accounted_usd"]))


def freeze_discovery_plan(*, store, job_key, budget, identity, pages, original, proposed):
    """Additional discovery is selected for evidenced intent coverage, before results."""
    record_id = "outreach-routine-discovery:" + _hash(job_key)[:24]
    binding = {"protocol": ROUTINE_PROTOCOL, "identity": identity, "original": original,
               "proposed": proposed, "page_ids": [page["id"] for page in pages]}
    previous = store.get_record(record_id)
    if previous is not None:
        if previous.get("binding") != binding:
            raise ProviderBudgetBlocked("The frozen routine discovery scope changed")
        return original + previous["expanded"], previous.get("reason")

    eligible = {p["id"] for p in pages}
    used_ids = {r["id"] for r in original}
    used_intents = {_norm(r["intent"]) for r in original}
    expanded = []
    reason = "No additional distinct website-supported discovery intent qualified."
    if identity.get("status") == "VERIFIED" and len(original) == 3 and len(used_intents) >= 2:
        per_query = (Decimal(str(budget.SEARCH_COST_USD["exa"]))
                     + Decimal(str(budget.EXPERIMENT_REVISION_GROUNDED_RESERVATION_USD)))
        # Reserve the opportunity to perform analysis and at least one paired
        # study, rather than spending the entire allowance on covering queries.
        residual = _remaining(budget) - len(original) * per_query - _model_hold(budget, 2800)
        residual -= SAMPLES_PER_COMPARISON * _model_hold(budget, 1024)
        for query in proposed:
            intent = _norm(query["intent"])
            if (query["id"] in used_ids or not intent or intent in used_intents or not query.get("evidence_ids")
                    or not set(query["evidence_ids"]) <= eligible):
                continue
            if residual < per_query:
                reason = "The approved allocation left no room for further discovery after core research."
                break
            expanded.append(query)
            residual -= per_query
            used_intents.add(intent)
            if len(expanded) >= 2:
                break
    if expanded and len(expanded) == 2:
        reason = None
    elif expanded and not reason.startswith("The approved"):
        reason = "Only one additional distinct website-supported discovery intent qualified."
    row = {"record_id": record_id, "binding": binding, "expanded": expanded, "reason": reason}
    _persist(store, "outreach_routine_discovery", row)
    return original + expanded, reason


def discovery_extension(queries, all_rows, platform, reason):
    selected = {q["id"] for q in queries}
    rows = [r for r in all_rows if r.get("query_id") in selected and r.get("platform_id") == platform]
    live = [r for r in rows if r.get("status") == "MEASURED"]
    protocol = "bounded-geo-depth/v1" if platform == "exa" else "same-intent-web-grounded-extension/v1"
    return {"protocol": protocol, "status": "NOT_RUN" if not queries else "COMPLETE" if len(live) == len(queries)
            else "PARTIAL" if rows else "UNAVAILABLE",
            "queries": queries, "platform_id": platform, "observations": rows,
            "reason": reason or (None if len(live) == len(queries) else "The configured provider did not return a usable expanded observation.")}


def _new_source_evidence(report, captures, edits):
    from app.integration.research_depth import _publish_edit_evidence

    _publish_edit_evidence(report, captures, edits)
    # Attach verified edit anchors too. They may be separate from supporting
    # passages used to substantiate the replacement copy.
    from app.integration.semantic_research import _exact
    captured = {row["id"]: row for row in captures}
    for edit in edits:
        for row in report["pages"]:
            if row["url"] == edit["page_url"]:
                quote = edit["original_quote"]
                if not _exact(captured.get(row["id"], {}).get("text", ""), quote):
                    raise ValueError("Routine editorial anchor was not in the frozen first-party capture")
                row["exact_quotes"] = sorted(set(row.get("exact_quotes") or []) | {quote})
                break


def _narrow_edits(report, discovery, observations, extra, *, budget, store, job_key, provider):
    from app.integration.deep_editorial import select_editorial_candidates
    from app.integration.semantic_research import _fingerprint

    existing = report.get("recommendations") or []
    archive = store.get_record("outreach-semantic:" + _fingerprint(job_key)[:24] + ":analysis")
    correction_stage = "analysis_correction" if archive else "analysis"
    known = store.get_record("outreach-semantic:" + _fingerprint(job_key)[:24] + ":" + correction_stage)
    choice_id = "outreach-routine-editorial:" + _hash(job_key)[:24]
    choice = store.get_record(choice_id)
    if choice is not None:
        return deepcopy(choice["selection"])
    hold = _model_hold(budget, 2800)
    existing_intents = {q for edit in existing for q in edit.get("related_query_ids") or []}
    expanded_opportunity = any(q["id"] not in existing_intents for q in extra.get("queries") or [])
    if (not known and (len(existing) >= 2 and not expanded_opportunity
                       or _remaining(budget) < hold or budget.has_unsettled_provider())):
        # This is an optional refinement, not a required automatic job or an excuse
        # to claim an analysis that wasn't done. The actual baseline analysis remains.
        result = [], [], {"status": "NOT_RUN", "reason": "Sufficient first-pass copy or no eligible additional analysis allocation."}
    else:
        result = select_editorial_candidates(
            discovery["pages"], report["queries"], discovery["identity"], observations,
            (report.get("competitor_evidence") or []) + (extra.get("competitor_evidence") or []),
            provider=provider, budget=budget, store=store, job_key=job_key, prior_edits=existing,
            semantic_stage=correction_stage,
        )
    if not budget.has_unsettled_provider():
        result = list(result)
        _persist(store, "outreach_routine_editorial", {"record_id": choice_id, "selection": result})
    return result


def run_routine_business_research(discovery, *, db, audit, store, job_key, budget,
                                  search_provider=None, grounded_provider=None, semantic_provider=None,
                                  competitor_crawler=None, citation_fetcher=None, sample_provider=None):
    """Use the existing durable provider/experiment services without any review-triggered revision."""
    from app.integration.business_versions import ROUTINE_BUSINESS_VERSION
    from app.integration.deep_business_study import evaluate_candidates
    from app.integration.semantic_research import run_business_research

    if not job_key.endswith(":" + ROUTINE_BUSINESS_VERSION) or not budget or budget.job_key != job_key:
        raise ValueError("Routine execution requires the exact consent-bound job and provider budget")
    budget.authorize_business_v3()
    cp_id = FOUNDATION + _hash(job_key)[:24]
    foundation = store.get_record(cp_id)
    if foundation:
        if foundation.get("audit_id") != audit.id:
            raise ValueError("The stored routine foundation does not match the website audit")
        report = deepcopy(foundation["report"])
    else:
        report = run_business_research(
            discovery, budget=budget, store=store, job_key=job_key, provider=search_provider,
            grounded_provider=grounded_provider, semantic_provider=semantic_provider,
            competitor_crawler=competitor_crawler, citation_fetcher=citation_fetcher,
            trustworthy_adjudication=True, routine=True,
        )
        if not budget.has_unsettled_provider():
            _persist(store, "outreach_routine_foundation", {"record_id": cp_id, "audit_id": audit.id, "report": deepcopy(report)})

    deep = report["deep_study"]
    deep.update(captured_pages_reviewed=len(discovery.get("pages") or []),
                captured_characters_available=sum(len(p.get("text") or "") for p in discovery.get("pages") or []))
    extra = deep["expanded_discovery"]
    final = report["final_study"]
    expanded_ground = final["expanded_grounded"]
    final.update(protocol="approved-business-baseline-extension/v1", competitive_evaluation={
        "status": "NOT_RUN",
        "reason": "Any eligible fixed-context tests are reported separately below; no additional follow-up test duplicated them.",
    })
    if not budget.has_unsettled_provider() or foundation:
        if semantic_provider is None and not budget.only_unsettled_controlled_samples():
            from app.core.config import settings
            if settings.OPENAI_API_KEY:
                from app.providers import ProviderManager
                semantic_provider = ProviderManager.get_provider("chatgpt")
        all_extra = (extra.get("observations") or []) + (expanded_ground.get("observations") or [])
        observations = (report.get("visibility") or {}).get("observations", []) + all_extra
        findings, additional, editorial = _narrow_edits(report, discovery, observations, extra, budget=budget,
                                                       store=store, job_key=job_key, provider=semantic_provider)
        deep.update(editorial=editorial, new_candidate_ids=[row["id"] for row in additional])
        if additional:
            _new_source_evidence(report, discovery["pages"], additional)
            report["recommendations"] = (report.get("recommendations") or []) + additional
            report["findings"] = (report.get("findings") or []) + findings
        enough_edits = len({_norm(edit["page_url"]) for edit in report.get("recommendations") or []}) >= 2
        if enough_edits:
            report["semantic_analysis"]["status"] = "VALIDATED"
            report["quality"]["issues"] = [issue for issue in report["quality"]["issues"]
                                           if issue != "Two distinct pages need fully supported, implementable edits."]
        report["research_progress"]["semantic_analysis"] = report["semantic_analysis"]["status"]

        selection_id = "outreach-routine-test-selection:" + _hash(job_key)[:24]
        snapshot = store.get_record(selection_id)
        if snapshot is None and not budget.has_unsettled_provider():
            candidates = [*additional, *[row for row in report.get("recommendations") or [] if row not in additional]]
            max_trials = min(2, int(max(0, _remaining(budget)) // (SAMPLES_PER_COMPARISON * _model_hold(budget, 1024))))
            snapshot = {"record_id": selection_id, "candidate_ids": list(dict.fromkeys(
                item["id"] for item in candidates
            )) if max_trials else [], "max_trials": max_trials}
            _persist(store, "outreach_routine_test_selection", snapshot)
        if snapshot and snapshot["candidate_ids"] and (
                not budget.has_unsettled_provider() or budget.only_unsettled_controlled_samples()):
            edits_by_id = {item["id"]: item for item in report["recommendations"]}
            if not set(snapshot["candidate_ids"]) <= edits_by_id.keys():
                raise ValueError("A previously selected routine candidate is no longer valid")
            deep["evaluations"] = evaluate_candidates(
                report, discovery, [edits_by_id[key] for key in snapshot["candidate_ids"]],
                {**extra, "observations": all_extra}, db=db, audit=audit, store=store, job_key=job_key,
                budget=budget, provider=sample_provider, max_candidates=snapshot["max_trials"],
            )
        elif snapshot and not snapshot["max_trials"]:
            deep["limitations"] = ["No complete four-sample comparison fit the remaining approved budget."]

    evaluations = deep.setdefault("evaluations", [])
    complete = [row for row in evaluations if row.get("status") == "COMPLETE"]
    is_pending = budget.has_unsettled_provider()
    coverage = extra["status"] in {"COMPLETE", "NOT_RUN"} and expanded_ground["status"] in {"COMPLETE", "NOT_RUN"}
    deep["status"] = "COMPLETE" if coverage and not is_pending and all(
        row.get("status") in {"COMPLETE", "NOT_RUN"} for row in evaluations) else "PARTIAL"
    if not complete:
        limitation = "No exact eligible edit completed a controlled comparison; editorial proposals remain untested."
        deep.setdefault("limitations", []).append(limitation)
        report["quality"]["issues"].append(limitation)
    report["research_progress"].update(
        unsettled_provider=is_pending, controlled_intervention="COMPLETE" if complete else "NOT_RUN",
    )
    report["quality"]["status"] = (
        "READY_FOR_ADMIN_REVIEW" if not report["quality"]["issues"] and not is_pending else "INCOMPLETE_DRAFT"
    )
    report["provider_budget"] = budget.public_spending_summary()
    report["routine_study"] = {
        "protocol": ROUTINE_PROTOCOL, "status": "BLOCKED" if is_pending else "COMPLETE",
        "scope": "One independently verified invitation, one immutable website audit and one cumulative allocation.",
        "tested_count": len(complete),
    }
    return report
