"""Measured web placements and fact-preserving GEO report evidence.

The v2 contract deliberately admits incomplete drafts. It never treats a web
result list, a model simulation, or a proposed edit as consumer AI visibility.
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import re
from datetime import datetime, timezone
from urllib.parse import urlsplit, urlunsplit

REPORT_VERSION = "business-v2"
BUSINESS_REPORT_VERSION = "business-v3"
EXPERIMENT_PILOT_VERSION = "business-v3-experiment-v1"
EXPERIMENT_BUSINESS_VERSION = "business-v3-experiment-v2"
EXPERIMENT_BUSINESS_VERSIONS = {EXPERIMENT_PILOT_VERSION, EXPERIMENT_BUSINESS_VERSION}
EXPERIMENT_REPORT_VERSION = EXPERIMENT_PILOT_VERSION
REPORT_SCHEMA = "geo-business-report/v2"
MAX_QUERIES = 3
TOP_K = 10

# Exclude common aggregators from first-party competitor classification.
_DIRECTORIES = (
    "tripadvisor.com", "booking.com", "expedia.com", "hotels.com", "airbnb.com",
    "yelp.com", "facebook.com", "instagram.com", "google.com", "vrbo.com",
    "hotelscombined.com", "priceline.com", "kayak.com", "trivago.com",
    "wikipedia.org", "bing.com", "lonelyplanet.com", "theknot.com",
)
_TOPICS = {
    "Location and directions": ("directions", "parking", "address", "location", "nearby", "getting here"),
    "Services or rooms": ("rooms", "service", "rooms & suites", "suites", "accommodation", "menus", "treatments"),
    "Amenities and policies": ("amenities", "policies", "check-in", "accessibility", "hours", "cancellation"),
    "Booking or contact": ("book now", "reservation", "contact", "availability", "request a quote"),
}
_LODGING = ("inn", "hotel", "motel", "lodging", "resort", "bed and breakfast", "guesthouse", "cottages")
_EVIDENCE_KIND = "outreach_visibility_observation"


def _clean(value, limit=240) -> str:
    return " ".join(str(value or "").split())[:limit]


def _tokens(value) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", str(value or "").lower()))


def _has(value, term) -> bool:
    left, right = _tokens(value), _tokens(term)
    return bool(right and f" {right} " in f" {left} ")


def _url(value) -> str:
    """Only public-looking HTTP URLs; do not publish tracking or token query strings."""
    try:
        parts = urlsplit(str(value or "").strip())
        host = (parts.hostname or "").lower().rstrip(".")
        if (parts.scheme not in {"http", "https"} or "." not in host or parts.username or parts.password
                or parts.port not in {None, 80, 443}
                or host.endswith((".localhost", ".internal", ".local", ".invalid"))):
            return ""
        try:
            ipaddress.ip_address(host)
            return ""  # retain domain evidence only
        except ValueError:
            pass
        return urlunsplit((parts.scheme, parts.netloc, parts.path or "/", "", ""))
    except ValueError:
        return ""


def _host(value) -> str:
    return (urlsplit(_url(value)).hostname or "").removeprefix("www.")


def _digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _topics(value) -> list[str]:
    return [name for name, terms in _TOPICS.items() if any(_has(value, word) for word in terms)]


def _format_queries(discovery) -> list[dict]:
    identity = discovery.get("identity") or {}
    brand = identity.get("business_name") or identity.get("name")
    host = _host(identity.get("website"))
    valid, seen, seen_ids = [], set(), set()
    for query in discovery.get("queries") or []:
        text = _clean(query.get("text"), 240)
        query_id = str(query.get("id") or "")
        if (not text or not query_id or query_id in seen_ids or _tokens(text) in seen or _has(text, brand)
                or (host and host in text.lower())):
            continue
        seen.add(_tokens(text))
        seen_ids.add(query_id)
        valid.append({
            "id": str(query["id"]), "text": text, "category": _clean(query.get("category"), 80),
            "intent": _clean(query.get("intent"), 100), "evidence_ids": list(query.get("evidence_ids") or []),
        })
    # Prefer coverage of distinct intents when the budget is smaller than the generated query set.
    ordered, used = [], set()
    for query in valid:
        group = (query["category"], query["intent"])
        if group not in used:
            ordered.append(query)
            used.add(group)
    return ordered + [query for query in valid if query not in ordered]


def _scope_pages(discovery) -> list[dict]:
    identity = discovery.get("identity") or {}
    target_host = _host(identity.get("website"))
    pages = []
    for page in discovery.get("pages") or []:
        url = _url(page.get("url"))
        if not target_host or _host(url) != target_host or not page.get("id"):
            continue
        content = str(page.get("text") or page.get("excerpt") or "").strip()
        if not content:
            continue
        headings = [_clean(value, 120) for value in (page.get("headings") or []) if isinstance(value, str)]
        pages.append({
            "id": str(page["id"]), "title": _clean(page.get("title")) or urlsplit(url).path,
            "url": url, "headings": headings[:12], "excerpt": _clean(content, 400),
            "content_sha256": page.get("content_sha256") or page.get("sha256"),
            "captured_at": page.get("captured_at") or page.get("retrieved_at"),
            "text": content[:16_000], "intents": list(page.get("intents") or []),
            "sections": [dict(section) for section in page.get("sections") or [] if isinstance(section, dict)][:20],
            "extraction_status": page.get("extraction_status"),
            "business_facts": [dict(item) for item in page.get("business_facts") or [] if isinstance(item, dict)][:6],
        })
    return pages[:10]


def _finding_and_edit(identity: dict, page: dict, pages: list[dict], queries: list[dict]) -> tuple[dict, dict] | None:
    """Choose copy from exact first-party facts and observed site-page links only."""
    name, location = _clean(identity.get("business_name")), _clean(identity.get("location"))
    if not name or not location or identity.get("status") != "VERIFIED":
        return None
    section = next(iter(page["headings"]), page["title"]) or "Main content"
    topics = _topics(page["title"] + " " + " ".join(page["headings"]))
    content = page["text"]
    opening = content[:650]
    if _has(opening, location) and _has(opening, name):
        return _first_party_detail_edit(identity, page, pages, queries)
    # Only a limited sample is stored: never claim the entire page or site lacks a fact.
    safe_id = "finding:" + _digest([page["id"], "business_location_context"])[:16]
    evidence_ids = list(dict.fromkeys([page["id"], *identity.get("evidence_ids", [])]))
    link_candidates = [other for other in pages if other["id"] != page["id"] and
                       "Location and directions" in _topics(other["title"] + " " + " ".join(other["headings"]))]
    location_page = link_candidates[0] if link_candidates else None
    if location_page:
        evidence_ids.append(location_page["id"])
    consumer_query = next((query["text"] for query in queries if "location" in
                           _tokens(query["category"] + " " + query["intent"])), None)
    label = "Plan your visit" if "Services or rooms" in topics else "Find us"
    introduction = f"{name} is located in {location}."
    if location_page:
        # Publishing the surrounding copy does not create a new unverified facility or offering.
        introduction += f" Read {location_page['title']} for location details."
    problem = ("The captured opening did not state the verified business name and location together. "
               "A reader entering from a discovery result may not know which business and area this page describes.")
    finding = {
        "id": safe_id, "page_url": page["url"], "section": section,
        "observation": problem, "evidence_ids": list(dict.fromkeys(evidence_ids)),
        "owner_confirmation": None,
    }
    recommendation = {
        "id": "edit:" + safe_id.split(":")[-1], "page_url": page["url"],
        "section": section, "placement": "Immediately after the opening paragraph",
        "original_quote": page["excerpt"], "problem": problem,
        "proposed_copy": f"{label}\n\n{introduction}",
        "implementation": (f"Add the text as a short block. Link {location_page['title']!r} to {location_page['url']}."
                           if location_page else "Add the text as a short block; do not replace existing details."),
        "evidence_ids": finding["evidence_ids"],
        "rationale": "Making the business and location explicit may clarify the page for location-based discovery. No effect has been measured.",
        "priority": "High" if page["url"] == _url(identity["website"]) else "Medium",
        "effort": "Small: edit and review one page",
        "validation": ("After publishing, confirm the rendered text and link; then repeat the same "
                       f"location-based query{f' ({consumer_query})' if consumer_query else ''} on the same provider and compare exact URL placement."),
        "owner_confirmation": None,
    }
    return finding, recommendation


# Copy only exact business-authored, first-person sentences about a topic backed
# by the query and published on another audited page. Never infer a new claim.
_COPY_INTENT_TERMS = {
    "breakfast": ("breakfast",),
    "historic stays": ("historic", "built", "history"),
    "parking": ("parking", "park"),
    "family stays": ("family", "families", "children"),
    "weekend stays": ("weekend", "couples"),
    "accessible stays": ("accessible", "accessibility"),
    "pet-friendly stays": ("pet friendly", "pets"),
    "food options": ("vegetarian", "vegan"),
    "group dining": ("group", "private dining"),
    "family dental care": ("family", "children"),
    "emergency care": ("emergency",),
    "emergency service": ("emergency",),
    "brake repair": ("brake", "brakes"),
}


def _first_party_detail_edit(identity, page, pages, queries):
    destination_type = set(page.get("intents") or [])
    if destination_type and not destination_type.intersection(
            {"services", "rooms", "location", "questions", "amenities", "audience"}):
        return None
    for query in queries:
        terms = _COPY_INTENT_TERMS.get(query["intent"])
        if not terms or any(_has(page["text"], term) for term in terms):
            continue
        for source in pages:
            if source["id"] == page["id"] or source["id"] not in query["evidence_ids"]:
                continue
            for exact in re.split(r"(?<=[.!?])\s+", source["text"]):
                exact = exact.strip()
                if (not 28 <= len(exact) <= 250 or exact[-1:] not in {".", "!", "?"}
                        or not exact.lower().startswith(("we ", "our ", identity["business_name"].lower() + " "))
                        or not any(_has(exact, term) for term in terms)
                        or re.search(r"[$€£@]|https?|(?:can t|do not|don t|might|if available|award|best|rated|reviews?)", exact, re.I)):
                    continue
                evidence_ids = [page["id"], source["id"]]
                role = query["intent"].capitalize()
                slug = _digest([page["id"], source["id"], query["id"]])[:16]
                finding = {
                    "id": f"finding:{slug}", "page_url": page["url"],
                    "section": next(iter(page["headings"]), page["title"]),
                    "observation": (f"The reviewed content on this page does not mention {role.lower()}. "
                                    f"{source['title']} already publishes a relevant detail."),
                    "evidence_ids": evidence_ids, "owner_confirmation": None,
                }
                edit = {
                    "id": f"edit:{slug}", "page_url": page["url"],
                    "section": finding["section"], "placement": "Immediately after the opening paragraph",
                    "original_quote": page["excerpt"], "source_quote": exact,
                    "problem": finding["observation"],
                    "proposed_copy": f"{role}\n\n{exact}",
                    "implementation": f"Add this block and link to the original detail on {source['url']}.",
                    "evidence_ids": evidence_ids,
                    "rationale": "Making an already published service detail visible on both relevant pages may help consumers evaluate this business for the identified query.",
                    "priority": "Medium", "effort": "Small: cross-reference existing copy",
                    "validation": (f"Verify the copy and link on the published page. Run {query['text']!r} "
                                   "again under the same provider, limits and observation protocol."),
                    "owner_confirmation": None,
                }
                return finding, edit
    return None


def _owner_questions(identity, pages, queries) -> list[dict]:
    """Pending factual gaps never count as ready-to-publish edits."""
    combined = " ".join(page["text"] for page in pages)
    result = []
    for topic, terms in _TOPICS.items():
        if any(_has(combined, term) for term in terms):
            continue
        relevant = [query for query in queries if any(_has(query["text"] + " " + query["intent"], term) for term in terms)]
        if not relevant or not pages:
            continue
        result.append({
            "topic": topic, "question": f"What current, approved {topic.lower()} information can be published for this intent?",
            "affected_url": pages[0]["url"], "evidence_ids": [page["id"] for page in pages],
            "related_queries": [query["id"] for query in relevant],
        })
    return result


def _visibility_rows(query: dict, documents: list, identity: dict, source_id: str) -> list[dict]:
    target_host = _host(identity.get("website"))
    brand = identity.get("business_name")
    rows, seen_ranks = [], set()
    for document in documents[:TOP_K]:
        if not isinstance(document.rank, int) or not 1 <= document.rank <= TOP_K or document.rank in seen_ranks:
            continue
        url = _url(document.url)
        if not url:
            continue
        seen_ranks.add(document.rank)
        title = _clean(document.title)
        snippet = _clean(getattr(document, "snippet", None), 500)
        provider_meta = getattr(document, "provider_metadata", None) or {}
        rows.append({
            "rank": document.rank, "title": title, "url": url, "snippet": snippet or None,
            "source_id": f"{source_id}:row:{document.rank}", "is_target": bool(target_host and _host(url) == target_host),
            # Third-party titles that lack the target URL are not target placements. Even
            # when names match, do not claim the mention refers to this business.
            "verified_target_name_mention": bool(target_host and _host(url) == target_host and _has(title + " " + snippet, brand)),
            "provider_result_id": provider_meta.get("id"),
        })
    return sorted(rows, key=lambda row: row["rank"])


def _competitors(identity, queries, observations) -> list[dict]:
    """Surface only plausibly first-party, location-and-category-matched results."""
    location = _clean(identity.get("locality") or identity.get("city") or
                      str(identity.get("location") or "").split(",")[0])
    raw_category = _clean(identity.get("category"))
    category_aliases = {
        "stays": _LODGING, "dining": ("restaurant", "cafe", "bakery", "dining"),
        "hair care": ("salon", "barber", "haircuts"), "dental": ("dentist", "dental", "dentistry"),
        "events": ("event venue", "wedding venue"), "fitness": ("gym", "fitness", "studio"),
    }
    categories = category_aliases.get(raw_category, (raw_category,))
    query_by_id = {query["id"]: query for query in queries}
    result = []
    for record in observations:
        query = query_by_id.get(record["query_id"]) or {}
        # Avoid calling a result for a different geographic target a local competitor.
        if not location or not _has(query.get("text"), location):
            continue
        for row in record.get("results") or []:
            host, title = _host(row["url"]), row["title"]
            evidence = title + " " + (row.get("snippet") or "")
            if (row["is_target"] or not host or not title or not location
                    or _has(title, identity.get("business_name"))
                    or any(host == d or host.endswith("." + d) for d in _DIRECTORIES)
                    or not _has(evidence, location) or not any(_has(evidence, category) for category in categories if category)):
                continue
            # Wording about particular competitors has to be supported by what the provider returned.
            # A listicle or directory article is not a direct business competitor.
            if re.search(r"\b(top \d+|best \d+|where to|things to do|near me|latest news)\b", _tokens(title)):
                continue
            if any(_has(title, item) for item in ("directory", "guide", "visitor bureau", "chamber", "tourism", "list of")):
                continue
            if not any(_has(title, item) for item in categories if item):
                continue
            result.append({
                "name": re.split(r"\s+[|–—-]\s+", title)[0],
                "url": row["url"], "position": row["rank"], "query_id": record["query_id"],
                "evidence_ids": [row["source_id"]],
                "observed": True, "observation": "A potentially competing business site appeared for this exact local query. The returned page title or preview contained both a matching locality and category.",
                "limitation": "Placement and provider preview only. Business ownership and unseen page content were not independently verified. No causal relationship was measured.",
                "content_excerpt": row.get("snippet") or title, "information_topics": _topics(evidence),
                "target_information_topics": _topics(" ".join((page["title"] + " " + " ".join(page["headings"]))
                                                             for page in identity.get("_scoped_pages", []))),
            })
    return result[:12]


def create_report_evidence(discovery: dict, observations: list[dict] | None = None, *,
                           reason: str | None = None, grounded_reason: str | None = None,
                           include_legacy_edits: bool = True) -> dict:
    """Render-ready data; missing observations and unsupported systems stay explicit."""
    from app.integration.grounded_visibility import (
        LABEL as GROUNDED_LABEL, MEASUREMENT as GROUNDED_MEASUREMENT, PLATFORM_ID as GROUNDED_ID,
        grounded_competitors, unavailable as grounded_unavailable,
    )

    identity = dict(discovery.get("identity") or {})
    queries, pages = _format_queries(discovery), _scope_pages(discovery)
    counts = {query["id"] for query in queries}
    all_observations = {(row["platform_id"], row["query_id"]): row for row in observations or []
                        if row.get("query_id") in counts}
    observed_rows = [row for row in all_observations.values()
                     if row.get("status") == "MEASURED" and row["platform_id"] == "exa"]
    grounded_rows = [row for row in all_observations.values()
                     if row.get("status") == "MEASURED" and row["platform_id"] == GROUNDED_ID]
    for query in queries:
        all_observations.setdefault(("exa", query["id"]), {
            "query_id": query["id"], "platform_id": "exa",
            "status": "UNAVAILABLE", "measurement_type": "search_result_placement",
            "reason": reason or "Outside the controlled measurement scope.",
            "measured_at": None, "top_k": TOP_K, "target_appeared": None, "target_position": None,
            "mentions": None, "recommendations": None, "citations": None, "cited_urls": None, "results": [],
        })
        all_observations.setdefault((GROUNDED_ID, query["id"]), grounded_unavailable(
            query, grounded_reason or "Outside the controlled measurement scope."))
    platforms = [{
        "id": "exa", "label": "Exa Search", "measurement_type": "search_result_placement",
        "status": ("UNAVAILABLE" if not observed_rows else "MEASURED"
                   if len(observed_rows) == len(queries) else "PARTIAL"),
        "reason": ("Web result positions only; not consumer AI recommendations or citations."
                   if observed_rows else reason or "No authorized measurement was recorded."),
    }, {
        "id": GROUNDED_ID, "label": GROUNDED_LABEL, "measurement_type": GROUNDED_MEASUREMENT,
        "status": ("UNAVAILABLE" if not grounded_rows else "MEASURED"
                   if len(grounded_rows) == len(queries) else "PARTIAL"),
        "reason": (grounded_reason or ("Observed API answers, not the ChatGPT consumer interface."
                                        if grounded_rows else "No authorized grounded recommendation measurement was recorded.")),
    }, *[{
        "id": key, "label": label, "measurement_type": "consumer_recommendation",
        "status": "UNAVAILABLE", "reason": "No authorized integration in this workflow observes this consumer interface.",
    } for key, label in (("chatgpt", "ChatGPT"), ("gemini", "Gemini"), ("google", "Google Search / AI results"))]]
    summary = []
    for group in [None, *dict.fromkeys((query["category"], query["intent"]) for query in queries)]:
        group_ids = {query["id"] for query in queries if group is None or (query["category"], query["intent"]) == group}
        matched = [row for row in observed_rows if row["query_id"] in group_ids]
        if matched:
            hits = sum(row["target_appeared"] is True for row in matched)
            summary.append({
                "platform_id": "exa", "category": " / ".join(group) if group else "All measured queries",
                "observed_queries": len(matched), "target_placement_queries": hits,
                "target_placement_frequency": hits / len(matched),
                "mentions": None,
                "target_result_name_mentions": sum(row.get("target_result_name_mentions") or 0 for row in matched),
                "recommendations": None, "citations": None,
            })
        grounded = [row for row in grounded_rows if row["query_id"] in group_ids]
        if grounded:
            resolved = [row for row in grounded if row.get("target_appeared") is not None]
            mentions = [row["mentions"] for row in grounded if row.get("mentions") is not None]
            hits = sum(row.get("target_recommended") is True for row in resolved)
            summary.append({
                "platform_id": GROUNDED_ID, "category": " / ".join(group) if group else "All measured queries",
                "observed_queries": len(grounded), "resolved_target_queries": len(resolved),
                "target_recommended_queries": hits if resolved else None,
                "target_recommendation_frequency": hits / len(resolved) if resolved else None,
                "mentions": sum(mentions) if mentions else None,
                "recommendations": sum(row["recommendations"] for row in grounded),
                "citations": sum(row["citations"] for row in grounded),
            })
    competitors = (grounded_competitors(grounded_rows)
                   + _competitors({**identity, "_scoped_pages": pages}, queries, observed_rows))
    repairs = ([repair for page in pages if (repair := _finding_and_edit(identity, page, pages, queries))]
               if include_legacy_edits else [])
    findings, recommendations = [item[0] for item in repairs], [item[1] for item in repairs]
    for recommendation in recommendations:
        quote = recommendation.get("source_quote")
        if quote:
            for page in pages:
                if page["id"] in recommendation["evidence_ids"] and quote in page["text"]:
                    snippets = page.setdefault("exact_quotes", [])
                    if quote not in snippets:
                        snippets.append(quote)
    measured_queries = {row["query_id"] for row in observed_rows + grounded_rows}
    for recommendation in recommendations:
        related = [query for query in queries if query["id"] in measured_queries and
                   (query["text"] in recommendation["validation"] or
                    set(query["evidence_ids"]) & set(recommendation["evidence_ids"]))]
        if related:
            recommendation["related_query_ids"] = [query["id"] for query in related]
            recommendation["related_observation_ids"] = [
                row["source_id"] for row in observed_rows + grounded_rows
                if row["query_id"] in recommendation["related_query_ids"] and row.get("source_id")
            ]
    gaps = _owner_questions(identity, pages, queries)
    issues = []
    if identity.get("status") != "VERIFIED" or len(pages) < 2:
        issues.append("Verified first-party identity and multiple relevant pages are required.")
    if len(queries) < MAX_QUERIES or len({(q["category"], q["intent"]) for q in queries}) < 2:
        issues.append("At least three unbranded queries spanning distinct intents are required.")
    if len(grounded_rows) < MAX_QUERIES:
        issues.append("The bounded web-grounded recommendation observation set is incomplete.")
    if not competitors:
        issues.append("No evidence-backed local competitor comparison could be established.")
    if len({recommendation["page_url"] for recommendation in recommendations}) < 2:
        issues.append("Two distinct pages need fully supported, implementable edits.")
    return {
        "schema_version": REPORT_SCHEMA, "identity": identity, "queries": queries,
        "pages": [{key: value for key, value in page.items() if key not in {"text", "sections", "business_facts"}}
                  | ({"sections": [{"heading": _clean(item.get("heading"), 160),
                                     "excerpt": _clean(item.get("text"), 420),
                                     "evidence_id": item.get("evidence_id")} for item in page["sections"][:8]],
                      "first_party_structured_facts": page["business_facts"]} if not include_legacy_edits else {})
                  for page in pages],
        "visibility": {"platforms": platforms, "observations": list(all_observations.values()), "summary": summary},
        "competitors": competitors, "findings": findings, "recommendations": recommendations,
        "owner_questions": gaps,
        "limitations": [
            "Exa observations establish whether a first-party website URL appeared in a bounded provider result list; result position is not a recommendation rank or Google ranking.",
            "Target-name mentions count only text in same-host results; third-party name matches are not treated as verified references.",
            "Grounded OpenAI observations describe actual provider API answers for these queries, not the ChatGPT website, Gemini, Google Search or a model-wide recommendation rate."
            if grounded_rows else "No grounded AI answers or answer-level citations were measured.",
            "The competitor comparison is limited to the evidence shown. No proposed change was implemented and no outcome was measured after an edit.",
            *[str(item) for item in discovery.get("limitations") or []],
        ],
        "quality": {
            "status": "INCOMPLETE_DRAFT" if issues else "READY_FOR_ADMIN_REVIEW",
            "issues": issues,
        },
    }


def _observation(query, documents, identity, source_id, request_id=None, *, top_k=TOP_K) -> dict:
    rows = _visibility_rows(query, documents, identity, source_id)
    target_positions = [row["rank"] for row in rows if row["is_target"]]
    return {
        "source_id": source_id, "provider_request_id": _clean(request_id, 200) or None,
        "platform_id": "exa", "query_id": query["id"], "status": "MEASURED",
        "measurement_type": "search_result_placement", "measured_at": _now(), "top_k": top_k,
        "target_appeared": bool(target_positions), "target_position": min(target_positions, default=None),
        "mentions": None,
        "target_result_name_mentions": sum(row["verified_target_name_mention"] for row in rows),
        "recommendations": None, "citations": None, "cited_urls": None, "results": rows,
    }


def measure_report_visibility(discovery: dict, *, budget, store, job_key: str, provider=None,
                              grounded_provider=None, automatic_authorized: bool = False,
                              source_checkpoint=None, enable_new_work: bool = False) -> dict:
    """Run authorized recommendation and search providers against the same frozen discovery sample."""
    import os
    from app.integration.grounded_visibility import MODEL, measure_grounded

    if automatic_authorized and any(job_key.endswith(f":{version}") for version in EXPERIMENT_BUSINESS_VERSIONS):
        if not budget or not store or getattr(budget, "job_key", None) != job_key:
            raise ValueError("No durable provider budget was bound to the authorized experimental job")
        if source_checkpoint is not None:
            from app.integration.evidence_recovery import recover_business_evidence
            return recover_business_evidence(discovery, budget=budget, store=store, job_key=job_key,
                source_checkpoint=source_checkpoint, provider=provider, grounded_provider=grounded_provider,
                enable_new_work=enable_new_work)
        from app.integration.semantic_research import run_business_research
        return run_business_research(discovery, budget=budget, store=store, job_key=job_key,
                                     provider=provider, grounded_provider=grounded_provider, trustworthy_adjudication=True)
    if automatic_authorized and job_key.endswith(f":{BUSINESS_REPORT_VERSION}"):
        if not budget or not store or getattr(budget, "job_key", None) != job_key:
            raise ValueError("No durable provider budget was bound to the authorized business job")
        from app.integration.semantic_research import run_business_research
        return run_business_research(discovery, budget=budget, store=store, job_key=job_key,
                                     provider=provider, grounded_provider=grounded_provider)
    identity = discovery.get("identity") or {}
    if identity.get("status") != "VERIFIED" or len(_scope_pages(discovery)) < 2:
        reason = "First-party identity or page evidence was insufficient."
        return create_report_evidence(discovery, reason=reason, grounded_reason=reason)
    queries = _format_queries(discovery)[:MAX_QUERIES]
    if len(queries) < MAX_QUERIES or len({(q["category"], q["intent"]) for q in queries}) < 2:
        reason = "At least three eligible discovery queries across distinct intents are required before spending."
        return create_report_evidence(discovery, reason=reason, grounded_reason=reason)
    if not budget or not store or getattr(budget, "job_key", None) != job_key:
        reason = "No active durable provider budget was bound to this report version."
        return create_report_evidence(discovery, reason=reason, grounded_reason=reason)
    if (not job_key.startswith("outreach-v2:inv-") or not job_key.endswith(f":{REPORT_VERSION}")
            or os.environ.get("GEO_OUTREACH_VISIBILITY_JOB_KEY", "").strip() != job_key):
        reason = "Live measurement for this exact report version was not authorized."
        return create_report_evidence(discovery, reason=reason, grounded_reason=reason)
    grounded, grounded_reason = [], "OpenAI web tool was not explicitly enabled for this controlled run."
    if os.environ.get("GEO_OUTREACH_OPENAI_WEB_MODEL", "").strip() == MODEL:
        if grounded_provider is None:
            from app.core.config import settings
            if settings.OPENAI_API_KEY:
                from app.providers import ProviderManager
                grounded_provider = ProviderManager.get_provider("chatgpt")
        if grounded_provider is not None:
            grounded, grounded_reason = measure_grounded(
                queries, identity, budget=budget, store=store, job_key=job_key,
                provider_getter=lambda: grounded_provider,
            )
        else:
            grounded_reason = "Authorized OpenAI project configuration was unavailable."
    if budget.has_unsettled_grounded_model():
        exa, exa_reason = [], "An unresolved grounded provider request prevented further paid measurements."
    else:
        exa, exa_reason = _measure_exa(queries, identity, budget=budget, store=store, job_key=job_key, provider=provider)
    return create_report_evidence(discovery, grounded + exa, reason=exa_reason, grounded_reason=grounded_reason)


def _measure_exa(queries, identity, *, budget, store, job_key, provider, inherited_observations=None,
                 replay_only=False):
    record_prefix = "outreach-visibility:" + _digest(job_key)[:24]
    plan_id = record_prefix + ":plan"
    if provider is None and not replay_only:
        from app.core.config import settings
        from app.ge.exa_search_provider import ExaSearchProvider
        if settings.SEARCH_PROVIDER != "exa" or not settings.EXA_API_KEY:
            return [], "The authorized Exa integration is not configured."
        provider = ExaSearchProvider()
    if not replay_only and (getattr(provider, "provider_id", None) != "exa"
                            or not callable(getattr(provider, "search_placement", None))):
        return [], "The configured provider cannot return authorized placement observations."
    from app.experiment.token_usage_profiler import ProviderBudgetBlocked

    saved_plan = store.get_record(plan_id) if replay_only else None
    top_k = (saved_plan or {}).get("top_k") if replay_only else min(
        TOP_K, int(getattr(provider, "result_count", TOP_K) or TOP_K))
    if type(top_k) is not int or not 1 <= top_k <= TOP_K:
        return list((inherited_observations or {}).values()), "No valid saved Exa result limit is available."
    # Bind the request array to this exact run across worker retries and reject drift.
    plan = {"record_id": plan_id, "queries": queries, "website": _url(identity.get("website")),
            "schema_version": REPORT_SCHEMA, "top_k": top_k}
    previous = store.get_record(plan_id)
    if previous is None and not replay_only:
        store.append("outreach_visibility_plan", plan)
        previous = store.get_record(plan_id)
    if previous != plan:
        return list((inherited_observations or {}).values()), "Saved Exa plan differs; historical results were preserved."

    observations, stop_reason = [], None
    for seq, query in enumerate(queries, 1):
        observation_id = f"{record_prefix}:{seq}"
        prior = (inherited_observations or {}).get(query["id"])
        if prior is not None:
            if prior.get("query_id") != query["id"] or prior.get("status") != "MEASURED":
                return observations, "Inherited Exa observation does not match the exact frozen query."
            observations.append(prior)
            continue
        existing = store.get_record(observation_id)
        if existing:
            if existing.get("query_id") != query["id"] or existing.get("platform_id") != "exa":
                stop_reason = "The saved observation does not match the frozen measurement plan."
                break
            observations.append(existing)
            # An API result was persisted before settlement; reconciliation never reissues the call.
            if budget.visibility_search_pending(existing.get("reservation_sequence", seq), query["id"]):
                budget.settle_search("exa", len(existing.get("results") or []))
            continue
        if replay_only:
            continue
        try:
            reservation = budget.reserve_search("exa", visibility_query_id=query["id"], visibility_sequence=seq) or seq
        except ProviderBudgetBlocked:
            stop_reason = "A budget limit or an unresolved prior request stopped measurement; no duplicate request was made."
            break
        try:
            documents, request_id = provider.search_placement(query["text"], top_k=top_k)
        except Exception:
            # The provider outcome could already be billable. Keep this reservation
            # unresolved, and do not expose exception text or repeat the request.
            stop_reason = "The Exa request did not yield a verified response. Its billing outcome must be reconciled before retry."
            break
        observation = _observation(query, documents, identity, observation_id, request_id, top_k=top_k)
        observation["record_id"] = observation_id
        observation["reservation_sequence"] = reservation
        if documents and not observation["results"]:
            observation.update(status="UNAVAILABLE", target_appeared=None, target_result_name_mentions=None,
                               reason="Exa returned rows, but none provided valid placement evidence.")
        store.append(_EVIDENCE_KIND, observation)
        if store.get_record(observation_id) != observation:
            raise ProviderBudgetBlocked("Visibility observation could not be persisted before settlement")
        budget.settle_search("exa", len(observation["results"]))
        observations.append(observation)
    return observations, stop_reason
