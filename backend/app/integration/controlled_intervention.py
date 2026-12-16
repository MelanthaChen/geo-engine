"""Run small paired GEO interventions against a frozen, evidence-backed corpus."""
from copy import deepcopy
from datetime import datetime, timezone
from hashlib import sha256
import json
import re
from types import SimpleNamespace

from app.experiment.experiment_service import (
    CONTROLLED_INTERVENTION_DATASET, SOURCE_ONLY_INTERVENTION_DATASET, ExperimentService,
)
from app.experiment.new_website_validation import NewWebsiteValidationBuilder, NewWebsiteValidationError
from app.experiment.token_usage_profiler import ProviderBudgetBlocked
from app.ge.geo_rewriter import RewriteArtifact
from app.ge.prompt_builder import PromptBuilder

PROTOCOL = "outreach-controlled-intervention/v1"
MODEL = "gpt-6-luna"
SCHEDULE = ((1, "original"), (1, "treatment"), (2, "treatment"), (2, "original"))
SETTINGS = {"temperature": 0.2, "top_p": 1, "max_output_tokens": 1024,
            "repetitions_per_condition": 2, "paired_order": [list(row) for row in SCHEDULE],
            "provider_seed": None, "retrieval": "disabled_frozen_corpus"}


def _fingerprint(value):
    return _hash(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False))


def _hash(value):
    return sha256(value.encode()).hexdigest()


def _get(value, key, default=None):
    return value.get(key, default) if isinstance(value, dict) else getattr(value, key, default)


def _provider_time(value):
    try:
        return datetime.fromtimestamp(float(value), timezone.utc).isoformat() if value else None
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _artifact(source, edit, *, strict=False):
    quote = edit.get("original_quote") or ""
    replacement = edit.get("proposed_copy") or ""
    if not isinstance(quote, str) or not isinstance(replacement, str) or not 30 <= len(replacement.split()):
        return None
    if not 40 <= len(quote) <= 600 or len(replacement) > 2300:
        return None
    if " ".join(replacement.split()) in " ".join(source.split()):
        return None
    positions = list(re.finditer(r"\s+".join(re.escape(word) for word in quote.split()), source))
    if len(positions) != 1:
        return None
    match = positions[0]
    # Preserve exact text around the approved section. The same clipped window
    # applies to both arms, and the treatment never falls outside this window.
    left = max(0, match.start() - 1900)
    right = min(len(source), match.end() + 1900)
    original = source[left:right]
    first, last = match.start() - left, match.end() - left
    location = " ".join(str(edit.get(key) or "") for key in ("placement", "implementation"))
    action = "replace" if re.search(r"\breplac(?:e|ing|ement)\b", location, re.I) else "insert_after"
    if strict:
        # Prefer the declared placement itself; a separate instruction such as
        # "do not replace the current copy" must not invert an additive edit.
        placement = str(edit.get("placement") or "").strip()
        instruction = str(edit.get("implementation") or "").strip()
        opening = placement if re.match(
            r"(?i)^(?:(?:replace|rewrite|substitute|add|insert|append|place)\b|(?:immediately\s+)?(?:before|after|under|below)\b)",
            placement,
        ) else instruction
        if re.match(r"(?i)^(?:replace|rewrite|substitute)\b", opening):
            action = "replace"
        elif re.match(r"(?i)^(?:(?:add|insert|append|place)\b|(?:immediately\s+)?(?:before|after|under|below)\b)", opening):
            orientation = re.search(r"(?i)\b(before|after|under|below)\b", opening)
            action = "insert_before" if orientation and orientation[1].lower() == "before" else "insert_after"
        else:
            # Ambiguous location is not a reproducible intervention.
            return None
    if action == "replace":
        candidate = original[:first] + replacement + original[last:]
    elif action == "insert_before":
        candidate = original[:first] + replacement + "\n\n" + original[first:]
    else:
        candidate = original[:last] + "\n\n" + replacement + original[last:]
    if candidate == original:
        return None
    return original, RewriteArtifact(document=candidate, plan={
        "strategy": "validated_section_edit", "operation": action,
        "page_url": edit["page_url"], "section": edit["section"],
        "recommendation_id": edit["id"], "source_span": [left, right],
        "target_quote_sha256": _hash(match.group()), "proposed_copy_sha256": _hash(replacement),
    })


def _linked_refs(report, query, observation_ids, target_host):
    from app.integration.visibility_quality import _host, _url
    linked = []
    for row in report.get("competitor_evidence") or []:
        link = _url(row.get("url"))
        if (row.get("status") != "VERIFIED" or row.get("query_id") != query["id"]
                or not link or _host(link) == target_host or not row.get("id")
                or not row.get("captured_at") or not row.get("content_sha256")):
            continue
        evidence_ids = row.get("provider_evidence_ids") or []
        if not any(isinstance(ref, str) and any(ref == obs or ref.startswith(obs + ":") for obs in observation_ids)
                   for ref in evidence_ids):
            continue
        excerpt = row.get("excerpt")
        if not isinstance(excerpt, str) or len(excerpt.split()) < 25:
            continue
        linked.append({"evidence_id": row["id"], "url": link, "title": row.get("title") or link,
                       "content": excerpt[:1500], "snapshot_sha256": row["content_sha256"],
                       "captured_at": row["captured_at"], "provider_evidence_ids": evidence_ids})
    unique = {}
    for row in sorted(linked, key=lambda obj: (obj["url"], obj["evidence_id"])):
        unique.setdefault(row["url"], row)
    return list(unique.values())[:4]


def _current_revision(job_key):
    from app.integration.business_versions import EXPERIMENT_BUSINESS_VERSION, EXPERIMENT_REPAIR_VERSION

    return any(job_key.endswith(":" + version)
               for version in (EXPERIMENT_REPAIR_VERSION, EXPERIMENT_BUSINESS_VERSION))


def _selectable_edits(report, *, alternates=False):
    recommendations = report.get("recommendations") or []
    yield from (edit for edit in recommendations if isinstance(edit, dict))
    if not alternates:
        return
    allowed_findings = {row.get("id"): row for key in ("findings", "experimental_findings")
                        for row in report.get(key) or [] if isinstance(row, dict) and row.get("id")}
    for edit in report.get("experimental_candidates") or []:
        if not isinstance(edit, dict):
            continue
        finding = allowed_findings.get(edit.get("finding_id"))
        if (finding and finding.get("page_url") == edit.get("page_url")
                and finding.get("section") == edit.get("section") and finding.get("observation")
                and not finding.get("owner_confirmation")):
            yield edit


def bind_selected_intervention(report, certificate):
    """Expose the exact independently validated edit without adding a second URL credit."""
    from app.integration.visibility_quality import _url

    if certificate.get("status") != "COMPLETE":
        return False
    target = _url(certificate.get("target_url"))
    digest = certificate.get("proposed_copy_sha256")
    selected = next((edit for edit in _selectable_edits(report, alternates=True)
                     if edit.get("id") == certificate.get("recommendation_id")
                     and _url(edit.get("page_url")) == target
                     and isinstance(edit.get("proposed_copy"), str)
                     and _hash(edit["proposed_copy"]) == digest), None)
    if not selected:
        return False
    recommendations = report.get("recommendations") or []
    updated = [item for item in recommendations if _url(item.get("page_url")) != target]
    if not any(item.get("id") == selected["id"] and item.get("proposed_copy") == selected["proposed_copy"]
               for item in recommendations):
        # This is still one edit for the same page, and its verified finding
        # remains the evidence behind the one tested copy. Do not change gate status.
        finding = next((row for row in [*(report.get("findings") or []),
                                       *(report.get("experimental_findings") or [])]
                        if row.get("id") == selected.get("finding_id")), None)
        if not finding:
            return False
        findings = list(report.get("findings") or [])
        if not any(row.get("id") == finding["id"] for row in findings):
            findings.append(finding)
        report["findings"] = findings
        index = next((i for i, item in enumerate(recommendations) if _url(item.get("page_url")) == target), len(updated))
        updated.insert(index, selected)
        report["recommendations"] = updated
    return True


def build_plan(report, audit, *, job_key, strict=False, source_only=False):
    """Freeze one exact tested edit and its same-query observed comparison corpus."""
    from app.integration.visibility_quality import _host, _url

    identity = report.get("identity") or {}
    if identity.get("status") != "VERIFIED":
        return None
    host = _host(identity.get("website"))
    pages = {_url(page.get("url")): page for page in report.get("pages") or []}
    eligible = {query.get("id"): query for query in report.get("queries") or [] if query.get("id") and query.get("text")}
    observations = [row for row in (report.get("visibility") or {}).get("observations") or []
                    if row.get("status") == "MEASURED" and row.get("source_id") and row.get("measured_at")]
    saved = {_url(page.url): page for page in audit.pages}
    current = strict or _current_revision(job_key)
    for edit in _selectable_edits(report, alternates=current):
        url = _url(edit.get("page_url"))
        snapshot, page = saved.get(url), pages.get(url)
        if (edit.get("method") != "evidence_bound_llm" or edit.get("owner_confirmation") or not edit.get("id")
                or not edit.get("section") or not host or _host(url) != host or not snapshot or not page
                or page.get("id") not in (edit.get("evidence_ids") or [])
                or page.get("id") != f"website-page:{snapshot.id}" or not page.get("captured_at")
                or not snapshot.content_sha256 or snapshot.content_sha256 != page.get("content_sha256")):
            continue
        source = ((snapshot.evidence_json or {}).get("content") or {}).get("body_text") or ""
        copy = _artifact(source, edit, strict=current)
        if not copy:
            continue
        for query_id in edit.get("related_query_ids") or []:
            query = eligible.get(query_id)
            if not query:
                continue
            exact_obs = {row["source_id"] for row in observations if row.get("query_id") == query_id}
            if not exact_obs.intersection(edit.get("related_observation_ids") or []):
                continue
            references = [] if source_only else _linked_refs(report, query, exact_obs, host)
            if not references and not source_only:
                continue
            original, treatment = copy
            target = {"evidence_id": page["id"], "url": url, "title": page.get("title") or url,
                      "content": original, "snapshot_sha256": page["content_sha256"],
                      "captured_at": page["captured_at"]}
            try:
                documents = NewWebsiteValidationBuilder.freeze_controlled_context(
                    target=target, references=references, audit_id=audit.id, source_only=source_only,
                )
            except NewWebsiteValidationError:
                continue
            plan = {"protocol": PROTOCOL, "job_key": job_key, "audit_id": audit.id,
                    "query_id": query_id, "query_text": query["text"], "observation_ids": sorted(exact_obs),
                    "model": MODEL, "settings": deepcopy(SETTINGS), "target_url": url,
                    "recommendation_id": edit["id"], "documents": documents,
                    "original_sha256": _hash(original), "treatment": treatment.document,
                    "treatment_sha256": _hash(treatment.document), "rewrite_plan": treatment.plan}
            if source_only:
                plan["source_only"] = True
            builder = PromptBuilder()
            retrieved = ExperimentService._documents_from_uploaded_entry({"documents": documents})
            plan["prompts"] = {condition: builder.build(
                query=query["text"], documents=retrieved, selected_rank=1, modified_document_text=text
            ) for condition, text in (("original", original), ("treatment", treatment.document))}
            return plan
    return None


def _persist(store, kind, record):
    store.append(kind, record)
    if store.get_record(record["record_id"]) != record:
        raise ProviderBudgetBlocked("Controlled experiment checkpoint did not persist exactly.")


def _response_record(response, *, record_id, sample_id, sequence, experiment_id):
    usage = _get(response, "usage")
    choices = _get(response, "choices", []) or []
    choice = choices[0] if len(choices) == 1 else None
    details = _get(usage, "prompt_tokens_details")
    return {"record_id": record_id, "sample_id": sample_id, "sequence": sequence,
            "experiment_id": experiment_id, "provider_response_id": _get(response, "id"),
            "model": _get(response, "model"), "captured_at": datetime.now(timezone.utc).isoformat(),
            "provider_created_at": _provider_time(_get(response, "created")),
            "answer": _get(_get(choice, "message"), "content"),
            "finish_reason": _get(choice, "finish_reason"),
            "usage": ({"prompt_tokens": _get(usage, "prompt_tokens"),
                       "completion_tokens": _get(usage, "completion_tokens"),
                       "prompt_tokens_details": {"cached_tokens": _get(details, "cached_tokens"),
                                                 "cache_write_tokens": _get(details, "cache_write_tokens")}}
                      if usage is not None else None)}


def _collect_sample(*, provider, budget, store, experiment_id, plan_sha, pair, arm, prompt):
    sample_id = _fingerprint([plan_sha, pair, arm, _hash(prompt)])
    record_id = "outreach-controlled-sample:" + sample_id
    checkpoint = store.get_record(record_id)
    sequence = budget.experiment_sample_reservation(sample_id)
    if checkpoint is None:
        if sequence is not None:
            raise ProviderBudgetBlocked("A controlled sample has unresolved usage; it was not resent.")
        if provider is None:
            from app.core.config import settings
            from app.providers.chatgpt_provider import ChatGPTProvider

            if not settings.OPENAI_API_KEY:
                raise ProviderBudgetBlocked("The approved controlled model provider is not configured.")
            provider = ChatGPTProvider()
        if not callable(getattr(provider, "run_controlled_experiment_sample", None)):
            raise ProviderBudgetBlocked("The provider does not support controlled sampling.")
        sequence = budget.reserve_model(MODEL, [{"content": prompt}], SETTINGS["max_output_tokens"],
                                        experiment_sample=sample_id)
        try:
            response = provider.run_controlled_experiment_sample(
                prompt=prompt, model=MODEL, max_tokens=SETTINGS["max_output_tokens"],
                temperature=SETTINGS["temperature"],
            )
        except Exception as exc:
            raise ProviderBudgetBlocked("A controlled sample returned no attributable usage and was not retried.") from exc
        checkpoint = _response_record(response, record_id=record_id, sample_id=sample_id,
                                      sequence=sequence, experiment_id=experiment_id)
        _persist(store, "outreach_controlled_sample", checkpoint)
    if (sequence is None or checkpoint.get("sample_id") != sample_id
            or checkpoint.get("sequence") != sequence or checkpoint.get("experiment_id") != experiment_id):
        raise ProviderBudgetBlocked("Controlled sample is detached from its exact plan or reservation.")
    response_id, usage, model = checkpoint.get("provider_response_id"), checkpoint.get("usage"), checkpoint.get("model")
    if (not isinstance(response_id, str) or not response_id
            or not isinstance(model, str) or not (model == MODEL or model.startswith(MODEL + "-"))
            or not isinstance(usage, dict) or any(
                type(usage.get(key)) is not int or usage[key] < 0 for key in ("prompt_tokens", "completion_tokens")
            )):
        raise ProviderBudgetBlocked("Controlled provider identity or usage is unresolved.")
    if budget.experiment_sample_pending(sequence, sample_id):
        budget.settle_model(sequence, model, SimpleNamespace(**usage))
    return checkpoint


def _experiment(service, plan, plan_sha, audit):
    from app.models.experiment import Experiment

    name = "Outreach controlled GEO " + plan_sha
    dataset = SOURCE_ONLY_INTERVENTION_DATASET if plan.get("source_only") is True else CONTROLLED_INTERVENTION_DATASET
    repository = service.repository
    candidates = repository.db.query(Experiment).filter(Experiment.property_id == audit.property_id,
                        Experiment.name == name, Experiment.dataset_name == dataset).all()
    if len(candidates) > 1:
        raise ValueError("Duplicate controlled experiment bindings, no provider call made.")
    if candidates:
        result = candidates[0]
        if (result.llm_model != MODEL or result.provider != "chatgpt" or result.temperature != SETTINGS["temperature"]
                or json.loads(result.strategies_json or "[]") != ["original", "controlled_edit"]
                or ExperimentService._repetitions_per_context(result) != 2):
            raise ValueError("Stored experimental settings differ from the frozen plan.")
        return result
    return service.create_experiment(
        property_id=audit.property_id, name=name, description=f"Immutable evidence plan {plan_sha}.",
        provider="chatgpt", llm_model=MODEL, dataset_name=dataset,
        dataset_documents=[{"query": plan["query_text"], **doc} for doc in plan["documents"]],
        strategies=["original", "controlled_edit"], metrics=["citation_count", "pawc", "visibility_score"],
        number_of_queries=1, random_seed=42, temperature=SETTINGS["temperature"], repetitions_per_context=2,
    )


def run_controlled_intervention(db, report, audit, *, store, job_key, budget, provider=None,
                                frozen_plan=None, candidate_slot=None):
    """Validate, reserve and persist genuine independent samples; never retry uncertain work."""
    evidence = {"protocol": PROTOCOL, "status": "NOT_RUN", "environment": "controlled_fixed_document_context",
                "reason": None, "samples": [], "paired_deltas": [], "limitations": [
        "One discovery query, two samples per condition, counterbalanced order; descriptive case evidence only.",
        "Only the approved target text changed; all other retrieved documents and settings were frozen.",
        "A complete answer with no citations counts as zero citation visibility in this controlled corpus.",
        "Results do not measure public placement, deployment effects, or generalizable causal improvement.",
    ]}
    if frozen_plan is not None:
        if (not candidate_slot or frozen_plan.get("job_key") != job_key or frozen_plan.get("audit_id") != audit.id
                or frozen_plan.get("recommendation_id") != candidate_slot
                or frozen_plan.get("model") != MODEL or frozen_plan.get("settings") != SETTINGS
                or (frozen_plan.get("source_only") is True and len(frozen_plan.get("documents") or []) != 1)):
            raise ProviderBudgetBlocked("The candidate is not part of its exact controlled study.")
        plan = frozen_plan
    else:
        plan = build_plan(report, audit, job_key=job_key)
    if plan is None:
        return {**evidence, "reason": "No validated edit with a uniquely anchored target excerpt and independently verified same-query comparison evidence."}
    plan_sha = _fingerprint(plan)
    plan_id = "outreach-controlled-plan:" + _hash(
        job_key if candidate_slot is None else job_key + ":candidate:" + candidate_slot
    )[:24]
    saved = {"record_id": plan_id, "plan_sha256": plan_sha, "plan": plan}
    evidence.update(query_id=plan["query_id"], query_text=plan["query_text"], plan_sha256=plan_sha,
                    model=MODEL, settings=plan["settings"], target_url=plan["target_url"],
                    recommendation_id=plan["recommendation_id"], original_sha256=plan["original_sha256"],
                    treatment_sha256=plan["treatment_sha256"], proposed_copy_sha256=plan["rewrite_plan"]["proposed_copy_sha256"],
                    references=[{key: row[key] for key in ("evidence_id", "url", "content_sha256",
                                                           "snapshot_sha256", "captured_at")} for row in plan["documents"][1:]])
    if (prior := store.get_record(plan_id)) is not None and prior != saved:
        return {**evidence, "status": "BLOCKED", "reason": "Frozen intervention plan changed; no provider call was made."}
    if budget is None:
        return {**evidence, "status": "BLOCKED", "reason": "No authorized experiment budget was bound."}
    try:
        _persist(store, "outreach_controlled_plan", saved)
        from app.storage.experiment_repository import ExperimentRepository
        service = ExperimentService(ExperimentRepository(db), ge_service=SimpleNamespace(prompt_builder=PromptBuilder()))
        experiment = _experiment(service, plan, plan_sha, audit)
        evidence["experiment_id"] = experiment.id
        query, docs = plan["query_text"], service._documents_from_uploaded_entry({"documents": plan["documents"]})
        if experiment.status not in {"completed", "running"}:
            service.repository.mark_running(experiment)
        seen_provider_ids, actual_models = set(), set()
        for pair, arm in SCHEDULE:
            prompts = (plan.get("paired_prompts") or {}).get(str(pair), plan["prompts"])
            prompt = prompts[arm]
            stored = _collect_sample(
                provider=provider, budget=budget, store=store, experiment_id=experiment.id,
                plan_sha=plan_sha, pair=pair, arm=arm, prompt=prompt,
            )
            answer, response_id = stored.get("answer"), stored["provider_response_id"]
            citations = re.findall(r"\[(\d+)\]", answer) if isinstance(answer, str) else []
            actual_models.add(stored["model"])
            if (stored.get("finish_reason") != "stop" or not isinstance(answer, str) or not answer.strip()
                    or len(answer) > 16_000 or len(actual_models) != 1
                    or any(len(cited) > 2 or not 1 <= int(cited) <= len(docs) for cited in citations)
                    or response_id in seen_provider_ids):
                return {**evidence, "status": "BLOCKED",
                        "reason": "A paid controlled response was incomplete or inconsistent with the fixed provider/citation protocol; it was preserved, not retried."}
            seen_provider_ids.add(response_id)
            output = {"strategy": "original" if arm == "original" else "controlled_edit", "query": query,
                      "sample_index": pair - 1, "modified_document_text": (
                          docs[0].plain_text if arm == "original" else plan["treatment"]),
                      "rewrite_plan": ({"operation": "none"} if arm == "original" else plan["rewrite_plan"]),
                      "prompt": prompt, "answer": answer, "latency_ms": None}
            service.repository.store_query_run(experiment, query=query, seed_value=42, documents=docs,
                                               selected_document_rank=1, strategy_outputs=[output])
            evaluation = output["evaluation_record"]["metrics"]
            evidence["samples"].append({"condition": arm, "pair_index": pair, "answer": answer,
                                        "provider_response_id": response_id, "model": stored["model"],
                                        "captured_at": stored["captured_at"],
                                        "provider_created_at": stored.get("provider_created_at"), **{
                                            metric: evaluation[metric] for metric in ("citation_count", "pawc", "visibility_score")
                                        }})
        if experiment.status != "completed":
            service.repository.mark_completed(experiment, collect_training_samples=False)
        for index in (1, 2):
            rows = {row["condition"]: row for row in evidence["samples"] if row["pair_index"] == index}
            evidence["paired_deltas"].append({"pair_index": index, **{metric: round(
                rows["treatment"][metric] - rows["original"][metric], 6
            ) for metric in ("citation_count", "pawc", "visibility_score")}})
        return {**evidence, "status": "COMPLETE"}
    except ProviderBudgetBlocked as exc:
        return {**evidence, "status": "BLOCKED", "reason": str(exc)}
