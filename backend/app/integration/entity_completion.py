"""Reconcile a measured API annotation with an already indexed third-party listing.

No discovery query or crawl is run here. A cached copy used for identity only
is separately dated and never replaces any response, original rank or citation.
"""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
from hashlib import sha256
import json
import re

from app.experiment.token_usage_profiler import ProviderBudgetBlocked
from app.integration.grounded_visibility import (
    PLATFORM_ID, _address_phrase, _entity_heading, _occurrences, _same_name,
    _source_address_excerpt,
)
from app.integration.visibility_quality import _host, _url

METHOD = "CACHED_EXA_EXACT_LISTING_NAME_FULL_ADDRESS_LOCALITY"


def _snapshot_lookup():
    from app.core.config import settings
    from app.ge.exa_search_provider import ExaSearchProvider

    if settings.SEARCH_PROVIDER != "exa" or not settings.EXA_API_KEY:
        return None
    return ExaSearchProvider().identity_snapshot


def _bound_listing(row, search, identity):
    if (not search or row.get("status") != "MEASURED" or row.get("platform_id") != PLATFORM_ID
            or row.get("target_resolution") != "UNRESOLVED" or not row.get("provider_response_id")
            or not row.get("source_id") or not row.get("query_id")
            or search.get("platform_id") != "exa" or search.get("status") != "MEASURED"
            or not search.get("provider_request_id") or not search.get("source_id")
            or row["query_id"] != search.get("query_id") or identity.get("status") != "VERIFIED"):
        return None
    target = identity.get("business_name")
    entries = [e for e in row.get("recommendation_entries") or [] if _same_name(e.get("name"), target)]
    if len(entries) != 1 or entries[0].get("is_target") is not None:
        return None
    entry = entries[0]
    eligible = []
    for link in row.get("citation_evidence") or []:
        url = _url(link.get("url"))
        if (not url.startswith("https://") or not _host(url) or _host(url) == _host(identity.get("website"))
                or not link.get("id") or link["id"] not in (entry.get("evidence_ids") or [])
                or url not in (entry.get("citation_urls") or [])):
            continue
        hits = [hit for hit in search.get("results") or []
                if _url(hit.get("url")).rstrip("/") == url.rstrip("/")]
        if (len(hits) != 1 or hits[0].get("is_target") is not False or not hits[0].get("source_id")
                or not _entity_heading(hits[0].get("title"), target)):
            continue
        eligible.append((link, entry, hits[0]))
    return eligible[0] if len(eligible) == 1 else None


def _archive(store, key, binding, lookup, budget):
    url, source = binding["listing_url"], binding["openai_source_id"]
    record = store.get_record(key)
    if record is None:
        lookup = lookup or _snapshot_lookup()
        if not lookup:
            return None
        seq = budget.reserve_identity_contents(url, source)
        try:
            payload = lookup(url)
        except (TimeoutError, OSError, ValueError):
            # No proof or repeat call for unknown outcomes. Leave the hold in place.
            return None
        if not isinstance(payload, dict):
            return None
        record = {"record_id": key, "binding": binding, "reservation": seq,
                  "captured_at": datetime.now(timezone.utc).isoformat(), "payload": payload}
        store.append("outreach_entity_snapshot", record)
        if store.get_record(key) != record:
            raise ValueError("Cached identity capture changed before reconciliation")
    if record.get("binding") != binding:
        raise ValueError("Cached identity response belongs to a different observation")
    saved = record["payload"]
    if budget.identity_contents_pending(record["reservation"], url, source):
        results = saved.get("results")
        if (not saved.get("requestId") or not isinstance(results, list) or len(results) > 1):
            return None
        cost = (saved.get("costDollars") or {}).get("total")
        if cost is not None and (type(cost) not in (int, float) or not 0 <= cost <= .01):
            return None
        budget.settle_identity_contents(record["reservation"], len(results), cost)
    return record


def complete_entity(observation, exa, identity, pages, *, store, job_key, budget, lookup=None):
    """Called only after validation of the original, settled same-query Exa placement."""
    row = deepcopy(observation)
    def unresolved(code):
        row.setdefault("identity_diagnostics", []).append({"code": code})
        return row

    if not budget or budget.job_key != job_key:
        raise ValueError("No bound budget for entity corroboration")
    matched = _bound_listing(row, exa, identity)
    if not matched:
        return unresolved("NO_UNIQUE_SAME_QUERY_LISTING")
    link, entry, hit = matched
    address = _address_phrase(identity.get("address"))
    locality = str(identity.get("location") or "").split(",")[0]
    if (not _occurrences(locality, address) or not re.match(r"^\d+\b", address)
            or not re.search(r"\b\d{5}(?: \d{4})?\b", address)
            or not any(p.get("id") in (identity.get("evidence_ids") or [])
                       and _host(p.get("url")) == _host(identity.get("website")) for p in pages)):
        return unresolved("FIRST_PARTY_ADDRESS_NOT_VERIFIED")
    binding = {"mode": "cache_only", "query_id": row["query_id"],
               "openai_source_id": row["source_id"], "response": row["provider_response_id"],
               "exa_source_id": exa["source_id"], "exa_request_id": exa["provider_request_id"],
               "result": hit["source_id"], "listing_url": _url(hit["url"]), "citation_id": link["id"],
               "target": identity["business_name"], "official": _host(identity["website"]), "address": address}
    digest = sha256(json.dumps([job_key, METHOD, binding], sort_keys=True).encode()).hexdigest()[:32]
    snapshot_id = "outreach-entity-snapshot:" + digest
    try:
        stored = _archive(store, snapshot_id, binding, lookup, budget)
    except ProviderBudgetBlocked:
        return unresolved("ENTITY_BUDGET_OR_RECONCILIATION_BLOCKED")
    if not stored:
        return unresolved("EXA_CACHE_UNAVAILABLE_OR_UNSETTLED")
    payload = stored["payload"]
    if not payload.get("results"):
        return unresolved("EXA_CACHE_MISS")
    item = payload["results"][0]
    url = binding["listing_url"]
    if (not isinstance(item, dict) or _url(item.get("url")).rstrip("/") != url.rstrip("/")
            or not _entity_heading(item.get("title"), identity["business_name"])
            or not isinstance(item.get("text"), str)):
        return unresolved("EXA_CACHE_ENTITY_OR_URL_UNVERIFIED")
    content = " ".join(item["text"].split())[:22000]
    witness = _source_address_excerpt(content, address)
    if not witness or not _occurrences(locality, witness):
        return unresolved("EXA_CACHE_ADDRESS_UNVERIFIED")
    start = content.index(witness)
    quote = content[max(0,start-60):start+len(witness)+60]
    proof = {"id": "outreach-entity-proof:" + digest, "verification": METHOD,
             "content_scope": "EXA_CONTENTS_CACHE_ONLY", "url": url,
             "name_evidence": item["title"][:240], "observed_name": identity["business_name"],
             "observed_address": identity["address"], "address_evidence": witness,
             "observed_locality": locality, "official_website": None, "excerpt": quote,
             "excerpt_sha256": sha256(quote.encode()).hexdigest(),
             "content_sha256": sha256(content.encode()).hexdigest(),
             "source_observation_id": row["source_id"], "citation_id": link["id"],
             "exa_observation_id": exa["source_id"], "exa_result_id": hit["source_id"],
             "exa_request_id": exa["provider_request_id"], "snapshot_record_id": snapshot_id,
             "contents_request_id": payload["requestId"], "captured_at": stored["captured_at"]}
    evidence = {"record_id": proof["id"], "binding": binding, "evidence": proof}
    if store.get_record(proof["id"]) is None:
        store.append("outreach_entity_proof", evidence)
    if store.get_record(proof["id"]) != evidence:
        raise ValueError("Identity evidence conflicts with an archived proof")
    entry.update(is_target=True, identity_resolution={
        "basis": "CORROBORATED_THIRD_PARTY_ENTITY", "evidence_ids": [proof["id"]]})
    row.update(target_appeared=True, target_recommended=True, target_resolution="VERIFIED_PRESENT",
               target_position=entry["position"], mentions=_occurrences(identity["business_name"], entry["name"]),
               source_observation_id=row["source_id"], mention_scope="verified_ranked_entry_name_only",
               identity_evidence=[proof], reason=None)
    return row
