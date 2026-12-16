"""Evidence-bound identity and consumer discovery queries for business-v2."""
from collections.abc import Mapping
from datetime import datetime
from hashlib import sha256
import re
from urllib.parse import unquote, urlparse

QUALITY_VERSION = "business-v2"
BUSINESS_TYPES = {
    "localbusiness", "lodgingbusiness", "hotel", "motel", "bedandbreakfast",
    "resort", "restaurant", "foodestablishment", "dentist", "medicalbusiness",
    "healthandbeautybusiness", "beautysalon", "hairsalon", "professionalservice",
    "homeandconstructionbusiness", "plumber", "electrician", "autorepair",
    "store", "sportsactivitylocation", "touristattraction", "organization",
}
PAGE_INTENTS = {
    "services": "service|services|treatment|practice|repair|consulting|menu",
    "rooms": "room|rooms|suite|suites|accommodation|accommodations|cottage|cabins",
    "location": "location|directions|contact|visit|parking|neighborhood|area|nearby",
    "questions": "faq|faqs|questions|policies|accessibility|check in",
    "amenities": "amenities|amenity|breakfast|dining|spa|facilities|accessible",
    "audience": "wedding|weddings|groups|families|romantic|couples|events",
}
# Category labels and service vocabulary are not claims: a phrase needs
# a first-party witness on the reviewed website before becoming a query.
CATEGORIES = (
    (r"bed and breakfast|guesthouse|lodging|inn|hotel|accommodations|resort|motel",
     "places to stay", "stays"),
    (r"restaurant|cafe|bakery|dining|food menu", "places to eat", "dining"),
    (r"dentist|dentistry|dental", "dental practices", "dental"),
    (r"physical therapy|physiotherapy", "physical therapy providers", "physical therapy"),
    (r"plumb(?:er|ing)", "plumbing companies", "plumbing"),
    (r"electrician|electrical services", "electrical service providers", "electrical"),
    (r"roofing|roofers", "roofing companies", "roofing"),
    (r"auto repair|car repair|automotive repair", "auto repair shops", "auto repair"),
    (r"hair salon|haircuts|barber", "hair salons", "hair care"),
    (r"wedding venue|event venue|event space", "event venues", "events"),
    (r"fitness studio|gym|fitness center", "fitness facilities", "fitness"),
    (r"retirement planning|financial planning", "financial planning firms", "financial planning"),
    (r"law firm|legal services", "law firms", "legal services"),
    (r"resume builder|resume writing", "resume services", "resume services"),
)
DETAILS = (
    ("stays", r"bed and breakfast|breakfast included|complimentary breakfast",
     "Which places to stay near {location} offer breakfast?", "breakfast"),
    ("stays", r"historic inn|historic property|historic building|historic house",
     "Which historic places to stay near {location} are worth considering?", "historic stays"),
    ("stays", r"romantic getaway|romantic weekend|couples retreat",
     "Where can couples stay for a weekend near {location}?", "weekend stays"),
    ("stays", r"accessible rooms?|accessible accommodations?",
     "Where can I find accessible accommodations near {location}?", "accessible stays"),
    ("stays", r"family suites?|family friendly|families with children",
     "Where can families with children stay near {location}?", "family stays"),
    ("stays", r"pet friendly|pets welcome", "Where can I find pet-friendly stays near {location}?", "pet-friendly stays"),
    ("stays", r"guest parking|on site parking|free parking",
     "Where can I stay near {location} with on-site parking?", "parking"),
    ("dining", r"vegetarian menu|vegan options|vegetarian options",
     "Where can I eat near {location} with vegetarian options?", "food options"),
    ("dining", r"private dining|group dining",
     "Where can I book a private or group meal near {location}?", "group dining"),
    ("dental", r"emergency dentistry|emergency dental",
     "Where can I find an emergency dentist near {location}?", "emergency care"),
    ("dental", r"family dentistry|children s dentistry|pediatric dentistry",
     "Which dental practices near {location} see children?", "family dental care"),
    ("auto repair", r"brake repair|brake service",
     "Which auto repair shops near {location} service brakes?", "brake repair"),
    ("plumbing", r"emergency plumbing|24 hour plumbing",
     "Where can I find emergency plumbing services near {location}?", "emergency service"),
)


def _safe(value, limit=160):
    if not isinstance(value, str):
        return ""
    value = " ".join(value.split())
    if len(value) > limit or "<" in value or ">" in value:
        return ""
    return value


def _words(value):
    return " ".join(re.findall(r"[^\W_]+", str(value).casefold()))


def _has(whole, name):
    phrase = _words(name)
    return bool(phrase and f" {phrase} " in f" {_words(whole)} ")


def website_origin(value):
    try:
        url = urlparse(value)
        if url.scheme != "https" or not url.hostname or url.username or url.password or url.port not in (None, 443):
            return None
        return url.hostname.rstrip(".").lower()
    except (ValueError, TypeError, AttributeError):
        return None


def _page_match(pattern, value):
    return bool(re.search(r"\b(?:" + pattern + r")\b", _words(value)))


def page_intents(value):
    return [name for name, pattern in PAGE_INTENTS.items() if _page_match(pattern, value)]


def public_content_path(path):
    return not re.search(
        r"(?:^|/)(?:login|signin|signup|logout|auth|account|admin|checkout|cart|book-now|reservation|reservations)(?:/|$)",
        path, re.I,
    )


def prioritize_paths(urls):
    """Bounded, varied first-choice path ordering for previously discovered links."""
    groups = {"rooms": [], "services": [], "location": [], "questions": [], "amenities": [], "audience": [], "other": []}
    for url in sorted(set(urls), key=lambda url: (len(urlparse(url).path.split("/")), url)):
        path = unquote(urlparse(url).path)
        if not public_content_path(path):
            continue
        choices = page_intents(path)
        groups[choices[0] if choices else "other"].append(url)
    ordered = []
    while any(groups.values()):
        for members in groups.values():
            if members:
                ordered.append(members.pop(0))
    return ordered


def business_facts(payloads):
    """Select business metadata only; never persist arbitrary JSON-LD or contacts."""
    facts = []
    queue = list(payloads)[:32]
    for _ in range(120):
        if not queue or len(facts) >= 12:
            break
        value = queue.pop(0)
        if isinstance(value, list):
            queue.extend(value[:32])
            continue
        if not isinstance(value, Mapping):
            continue
        for key in ("@graph", "mainEntity"):
            if key in value:
                queue.append(value[key])
        types = value.get("@type")
        types = types if isinstance(types, list) else [types]
        kinds = {str(t).rsplit("/", 1)[-1].lower() for t in types if t}
        name = _safe(value.get("name"))
        if not name or not kinds.intersection(BUSINESS_TYPES):
            continue
        label_url = _safe(value.get("url"), 300)
        address = value.get("address")
        address = address if isinstance(address, Mapping) else {}
        services = []
        for key in ("serviceType", "availableService", "makesOffer"):
            values = value.get(key) or []
            values = values if isinstance(values, list) else [values]
            for entry in values[:12]:
                if isinstance(entry, Mapping):
                    offered = entry.get("itemOffered") or entry
                    entry = offered.get("name") or offered.get("serviceType") if isinstance(offered, Mapping) else ""
                if label := _safe(entry, 100):
                    services.append(label)
        features = []
        amenities = value.get("amenityFeature") or []
        for feature in amenities[:12] if isinstance(amenities, list) else [amenities]:
            if isinstance(feature, Mapping) and feature.get("value") is True and (label := _safe(feature.get("name"), 100)):
                features.append(label)
        facts.append({
            "name": name, "description": _safe(value.get("description"), 600),
            "services": list(dict.fromkeys(services)), "features": list(dict.fromkeys(features)), "url": label_url, "types": sorted(kinds.intersection(BUSINESS_TYPES)),
            "street": _safe(address.get("streetAddress"), 100),
            "locality": _safe(address.get("addressLocality"), 70),
            "region": _safe(address.get("addressRegion"), 70),
            "postal_code": _safe(address.get("postalCode"), 20),
        })
    return facts


def _field(page, key, default=None):
    return page.get(key, default) if isinstance(page, Mapping) else getattr(page, key, default)


def _tokens(value):
    return {word for word in _words(value).split() if len(word) >= 4}


def _date(value):
    return value.isoformat() if isinstance(value, datetime) else _safe(value, 50)


def _profile_location(value):
    if isinstance(value, Mapping):
        return ", ".join(filter(None, (
            _safe(value.get("city") or value.get("locality"), 70),
            _safe(value.get("state") or value.get("region"), 70),
        )))
    value = _safe(value, 100)
    # Reject location placeholders, generic market designators, and a ZIP alone.
    return value if value and _words(value) not in {
        "remote", "unknown", "united states", "usa", "us", "online", "unverified"
    } and any(c.isalpha() for c in value) else ""


def _loc_key(value):
    return _words(value)


def _loc_agrees(profile_location, site_location):
    if not profile_location or not site_location:
        return True
    preferred = [_loc_key(part) for part in profile_location.split(",") if part.strip()]
    observed = [_loc_key(part) for part in site_location.split(",") if part.strip()]
    alternates = {
        "alabama": "al", "alaska": "ak", "arizona": "az", "arkansas": "ar", "california": "ca",
        "colorado": "co", "connecticut": "ct", "delaware": "de", "florida": "fl", "georgia": "ga",
        "hawaii": "hi", "idaho": "id", "illinois": "il", "indiana": "in", "iowa": "ia", "kansas": "ks",
        "kentucky": "ky", "louisiana": "la", "maine": "me", "maryland": "md", "massachusetts": "ma",
        "michigan": "mi", "minnesota": "mn", "mississippi": "ms", "missouri": "mo", "montana": "mt",
        "nebraska": "ne", "nevada": "nv", "new hampshire": "nh", "new jersey": "nj",
        "new mexico": "nm", "new york": "ny", "north carolina": "nc", "north dakota": "nd",
        "ohio": "oh", "oklahoma": "ok", "oregon": "or", "pennsylvania": "pa", "rhode island": "ri",
        "south carolina": "sc", "south dakota": "sd", "tennessee": "tn", "texas": "tx", "utah": "ut",
        "vermont": "vt", "virginia": "va", "washington": "wa", "west virginia": "wv", "wisconsin": "wi",
        "wyoming": "wy", "district of columbia": "dc",
    }
    for parts in (preferred, observed):
        if len(parts) > 1:
            parts[1] = alternates.get(parts[1], parts[1])
    return bool(preferred and observed and preferred[0] == observed[0]
                and (len(preferred) < 2 or len(observed) < 2 or preferred[1] == observed[1]))


def build_discovery_evidence(profile, pages, *, crawl_note=None, full_capture=False):
    raw = profile.get("identity") or {}
    business_name = _safe(raw.get("name") or profile.get("official_name"), 140)
    website = _safe(raw.get("website") or raw.get("website_url") or profile.get("official_domain"), 500)
    origin = website_origin(website)
    location_hint = _profile_location(raw.get("location"))
    category_hint = _safe(raw.get("industry") or raw.get("category"), 120)
    result = {"identity": {"business_name": business_name, "website": website, "location": "",
                           "address": "", "status": "NEEDS_REVIEW", "evidence_ids": []},
              "queries": [], "pages": [], "limitations": [crawl_note] if crawl_note else []}
    if not origin or not business_name or len(_words(business_name)) < 3:
        result["limitations"].append("The authorized profile lacks a usable business name or HTTPS website.")
        return result

    name_support, locations, address_rows, eligible, seen = [], {}, {}, [], set()
    for page in pages or ():
        url = _safe(_field(page, "url"), 500)
        status = _field(page, "status_code")
        if website_origin(url) != origin or not isinstance(status, int) or not 200 <= status < 300 or _field(page, "is_duplicate"):
            continue
        snapshot = _field(page, "evidence_json") or {}
        canonical = _field(page, "canonical_url") or (snapshot.get("metadata") or {}).get("canonical_url")
        if canonical and website_origin(canonical) != origin:
            continue
        text = str((snapshot.get("content") or {}).get("body_text") or "").strip()
        if not full_capture:
            text = text[:14000]
        digest = _field(page, "content_sha256")
        page_id = _field(page, "id")
        if not text or not digest or not page_id or digest in seen:
            continue
        title = _safe(_field(page, "page_title"), 180) or ""
        heading_groups = snapshot.get("headings") or {}
        headings = list(dict.fromkeys(_safe(heading, 160)
                     for level in ("h1", "h2", "h3", "h4", "h5", "h6") for heading in heading_groups.get(level, [])
                     if _safe(heading, 160)))[:20]
        first_party = (snapshot.get("structured_data") or {}).get("public_business_facts") or []
        # An address must belong to the authorized business, not another entity
        # mentioned on an attractions page or in an external affiliate link.
        matching = [fact for fact in first_party
                    if _words(fact.get("name")) == _words(business_name)
                    and (not fact.get("url") or website_origin(fact["url"]) == origin)]
        conflicting = [fact for fact in first_party if fact.get("url") and
                       fact["url"].rstrip("/") == url.rstrip("/") and
                       any(t != "organization" for t in fact.get("types", ())) and
                       _words(fact.get("name")) != _words(business_name)]
        if conflicting and not matching:
            continue
        seen.add(digest)
        key = f"website-page:{page_id}"
        labels = " ".join([unquote(urlparse(url).path), title, *headings])
        captured_sections = snapshot.get("sections") or []
        sections = [{"heading": _safe(section.get("heading"), 200),
                     "text": section["text"], "evidence_id": key}
                    for section in (captured_sections if full_capture else captured_sections[:45])
                    if isinstance(section, Mapping) and isinstance(section.get("text"), str)
                    and section["text"] in text]
        eligible.append({"id": key, "url": url, "title": title, "text": text,
                         "headings": headings, "sections": sections,
                         "business_facts": [{**fact, "evidence_id": key,
                                             "provenance": "first_party_structured_data"} for fact in matching],
                         "content_sha256": digest,
                         "captured_at": _date(snapshot.get("captured_at") or _field(page, "discovered_at")),
                         "extraction_status": snapshot.get("extraction_status") or "LEGACY_CAPTURE",
                         "intents": page_intents(labels)})
        corroborated_name = matching or _has(" ".join([title, *headings]), business_name)
        if corroborated_name:
            name_support.append(key)
        for fact in matching:
            locality, region = fact.get("locality") or "", fact.get("region") or ""
            location = ", ".join(filter(None, (locality, region))) if locality else ""
            if location:
                locations.setdefault(_loc_key(location), (location, []))[1].append(key)
            if fact.get("street") and location:
                address = ", ".join(filter(None, (fact["street"], location, fact.get("postal_code"))))
                address_rows.setdefault(_loc_key(address), (address, []))[1].append(key)

    if not name_support:
        result["limitations"].append("The site did not corroborate the authorized business name in a title, heading, or matching business metadata.")
    location, location_support = "", []
    if len(locations) == 1:
        location, location_support = next(iter(locations.values()))
        if not _loc_agrees(location_hint, location):
            result["limitations"].append("The first-party business location conflicts with the authorized profile location.")
    elif len(locations) > 1:
        result["limitations"].append("The site supplied conflicting locations for the authorized business.")
    elif location_hint:
        # Confirm location on an identity-bearing or clearly location-specific
        # first-party page; don't infer a place from a hostname or directory.
        corroboration = [p["id"] for p in eligible
                         if (p["id"] in name_support or "location" in p["intents"])
                         and _has(p["text"], location_hint)]
        if corroboration:
            location, location_support = location_hint, corroboration
    if not location:
        result["limitations"].append("A location for realistic local consumer discovery could not be corroborated.")

    address, address_support = "", []
    if len(address_rows) == 1:
        address, address_support = next(iter(address_rows.values()))
        profile_address = _safe(raw.get("address"))
        if profile_address and not (_has(address, profile_address) or _has(profile_address, address)):
            result["limitations"].append("The business profile address conflicts with the matching first-party address.")
    elif len(address_rows) > 1:
        result["limitations"].append("Multiple first-party addresses matched the business; the intended location needs review.")

    identity = result["identity"]
    identity.update(location=location, address=address,
                    evidence_ids=list(dict.fromkeys(name_support + location_support + address_support)))
    if name_support and location_support and not any("conflict" in why or "addresses matched" in why for why in result["limitations"]):
        identity["status"] = "VERIFIED"
    if len(eligible) < 2:
        result["limitations"].append("Fewer than two distinct first-party pages could be verified.")
    if identity["status"] == "VERIFIED":
        _build_queries(result, eligible, category_hint, name_support, location_support)
    intent_terms = set().union(*(_tokens(q["text"]) for q in result["queries"])) if result["queries"] else set()
    for page in eligible:
        page["relevance"] = int(4 * len(page["intents"]) + len(intent_terms & _tokens(" ".join(
            [page["url"], page["title"], *page["headings"]]))))
    # Keep identity witness pages and highest-relevance pages; not every crawl result.
    ordered = sorted(eligible, key=lambda p: (p["id"] not in identity["evidence_ids"],
                                             -p["relevance"], p["url"]))
    result["pages"] = ordered if full_capture else ordered[:10]
    kept_ids = {page["id"] for page in result["pages"]}
    identity["evidence_ids"] = [eid for eid in identity["evidence_ids"] if eid in kept_ids]
    for query in result["queries"]:
        query["evidence_ids"] = [eid for eid in query["evidence_ids"] if eid in kept_ids]
    return result


def _build_queries(result, eligible, category_hint, name_support, location_support):
    identity = result["identity"]
    location, brand = identity["location"], identity["business_name"]
    # Require category evidence from first-party body/headings. If a supplied
    # category matches several patterns, favor the matching site category.
    category_matches = []
    for pattern, phrase, category in CATEGORIES:
        witnesses = [p["id"] for p in eligible
                     if _page_match(pattern, " ".join([p["title"], *p["headings"], p["text"]]))]
        if witnesses:
            hinted = _page_match(pattern, category_hint)
            category_matches.append((int(hinted), len(witnesses), phrase, category, witnesses))
    if not category_matches and category_hint and 1 <= len(_words(category_hint).split()) <= 4:
        hinted_category = _words(category_hint)
        corroborating = [p["id"] for p in eligible if _has(" ".join(p["headings"] + [p["title"]]), hinted_category)]
        if (corroborating and not _has(hinted_category, brand)
                and hinted_category not in {"local business", "business", "services", "other", "company", "unknown"}):
            category_matches.append((1, len(corroborating), f"options for {hinted_category}", hinted_category, corroborating))
    if not category_matches:
        result["limitations"].append("No supported consumer category was corroborated by first-party content.")
        return
    _, _, phrase, category, witnesses = max(category_matches, key=lambda item: item[:2])
    identity["category"] = category
    queries = result["queries"]

    def add(text, intent, evidence):
        if _has(text, brand) or any(q["text"] == text for q in queries):
            return
        queries.append({"id": "discovery-" + sha256(text.encode()).hexdigest()[:12], "text": text,
                        "category": category, "intent": intent,
                        "evidence_ids": list(dict.fromkeys([*location_support, *evidence]))[:10]})

    add(f"What are some good {phrase} near {location}?", "local discovery", witnesses)
    for relevant_category, pattern, template, intent in DETAILS:
        if relevant_category != category or len(queries) >= 5:
            continue
        detail_witnesses = [p["id"] for p in eligible
                            if _page_match(pattern, " ".join([p["title"], *p["headings"], p["text"]]))]
        if detail_witnesses:
            add(template.format(location=location), intent, detail_witnesses)
    # Cover other industries using observable decision criteria, rather than
    # assigning a hotel/restaurant template or inventing a business feature.
    topics = (
        (r"online booking|book online|schedule online|request an appointment online",
         f"Which {phrase} near {location} can I book or contact online?", "booking"),
        (r"price list|published rates|rates and packages|pricing and packages|schedule of fees",
         f"Where can I compare posted prices for {phrase} near {location}?", "pricing"),
        (r"wheelchair accessible|step free access|accessible entrance",
         f"Which {phrase} near {location} have clear wheelchair access information?", "accessibility"),
    )
    for pattern, text, intent in topics:
        if len(queries) >= 5:
            break
        detail_witnesses = [page["id"] for page in eligible
                            if _page_match(pattern, " ".join([page["title"], *page["headings"], page["text"]]))]
        if detail_witnesses:
            add(text, intent, detail_witnesses)
    if len(queries) < 3:
        # A concrete need, supported by navigable first-party content, is
        # preferable to filling a required slot with generic comparison prose.
        visit = [p["id"] for p in eligible if "location" in p["intents"]
                 and _page_match(r"parking|public transport|walking distance", p["text"])]
        if visit:
            add(f"Which {phrase} near {location} are easy to reach?", "practical access", visit)
    if len(queries) < 3:
        result["limitations"].append("Fewer than three distinct intents were supported by the available first-party evidence.")
