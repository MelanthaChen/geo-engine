"""Extract public, page-specific business evidence from a scoped HTTP capture."""
from dataclasses import replace
import re

from bs4 import BeautifulSoup, Tag

from app.integration.discovery_evidence import business_facts
from app.services.website_audit.evidence import json_ld_payloads
from app.services.website_audit.extractor import apply_duplicate_detection, extract_page

DISCOVERY_POLICY = "consent-scoped-public-v2"
_MAIN_SELECTORS = (
    "main", "[role=main]", "#main-content", "#maincontent", "#content",
    "[itemprop=mainContentOfPage]", "article", ".page-content", ".main-content",
)
_BLOCKS = ("p", "li", "dt", "dd", "address", "blockquote", "figcaption", "td", "th")
_HEADINGS = ("h1", "h2", "h3", "h4", "h5", "h6")
_LAYOUT = ("div", "section")
_CHROME = re.compile(
    r"(?:^|[\s_-])(?:cookie[-_ ]?(?:banner|notice|consent|popup|overlay)|"
    r"newsletter[-_ ]?(?:form|signup|popup|modal)|"
    r"(?:sidebar|site[-_ ]?header|site[-_ ]?footer|main[-_ ]?menu|mobile[-_ ]?menu|"
    r"navigation|navbar|nav[-_ ]?menu|site[-_ ]?menu|breadcrumbs?|carousel[-_ ]?controls|slider[-_ ]?controls|"
    r"modal|overlay|popup|social[-_ ]?links))(?:$|[\s_-])", re.I,
)
_UI_ONLY = re.compile(
    r"^(?:skip to (?:the )?(?:main )?content|sign in|sign up|log in|log out|"
    r"book (?:now|online)|close menu|open menu|view image\s*#?\s*\d*|"
    r"next(?: slide)?|previous(?: slide)?|share(?: this)?|learn more|"
    r"read more|accept (?:all )?cookies?|reject (?:all )?cookies?)\s*[.!]?$", re.I,
)
_ADDRESS_EMAIL = re.compile(r"\b[A-Z0-9._%+\-]+@[A-Z0-9.\-]+\.[A-Z]{2,}\b", re.I)
_PHONE = re.compile(r"(?<![\w.])(?:\+?1[.\s-]?)?(?:\(\d{3}\)[.\s-]?|\d{3}[.\s-])\d{3}[.\s-]\d{4}(?![\w.])")
_HTML_PII_SELECTOR = "a[href^='mailto:'], a[href^='tel:'], [itemprop=email], [itemprop=telephone]"


def _clean(text):
    return " ".join(text.split())


def _word_count(text):
    return len(re.findall(r"[^\W_]+", text))


def _metadata(soup):
    payloads = json_ld_payloads(soup)
    for item in soup.select("[itemscope][itemtype]")[:40]:
        types = [value.rsplit("/", 1)[-1] for value in item.get("itemtype", "").split()]
        fields = {"@type": types}
        for key in ("name", "url", "description"):
            value = item.find(attrs={"itemprop": key})
            if value:
                fields[key] = value.get("content") or value.get("href") or value.get_text(" ", strip=True)
        address = item.find(attrs={"itemprop": "address"})
        if address:
            fields["address"] = {}
            for key in ("streetAddress", "addressLocality", "addressRegion", "postalCode"):
                value = address.find(attrs={"itemprop": key})
                if value:
                    fields["address"][key] = value.get("content") or value.get_text(" ", strip=True)
        payloads.append(fields)
    return business_facts(payloads)


def _main_root(soup):
    body = soup.body or soup
    for selector in _MAIN_SELECTORS:
        # The first article may be a card. Require material content, then choose
        # the strongest within this semantic tier rather than the first match.
        candidates = [tag for tag in body.select(selector)
                      if _word_count(tag.get_text(" ", strip=True)) >= 12]
        if candidates:
            return max(candidates, key=lambda tag: _word_count(tag.get_text(" ", strip=True)))
    return body


def _public_copy(text):
    # Avoid introducing unrelated contact details into prompts or recommendations.
    return _clean(_PHONE.sub(" ", _ADDRESS_EMAIL.sub(" ", text)))


def _public_facts(facts):
    return [{key: _public_copy(value) if key in {"name", "description"} else
             [_public_copy(item) for item in value] if key in {"services", "features"} else value
             for key, value in fact.items()} for fact in facts]


def extract_business_content(html, *, title=None, url=None):
    """Return meaningful public headings/sections and bounded source text.

    Main text is whitespace-normalized, non-contact visible copy. Data in
    JSON-LD/microdata remains a separate first-party claim until corroborated.
    """
    soup = BeautifulSoup(html or "", "html.parser")
    facts = _public_facts(_metadata(soup))
    if url:
        from urllib.parse import urljoin
        for fact in facts:
            if fact.get("url"):
                try:
                    fact["url"] = urljoin(url, fact["url"])
                except ValueError:
                    # Invalid first-party metadata cannot identify the subject.
                    fact["url"] = "invalid:"
    title = _public_copy(title or (soup.title.get_text(" ", strip=True) if soup.title else ""))
    for tag in soup.select(
        "head, script, style, noscript, template, svg, nav, footer, iframe, form, dialog, "
        "input, button, [role=navigation], [role=banner], [role=contentinfo], [role=dialog], "
        "[hidden], [aria-hidden=true], " + _HTML_PII_SELECTOR
    ):
        if tag.name:
            tag.decompose()
    for tag in list(soup.find_all(True)):
        if not tag.name:
            continue
        style = str(tag.get("style") or "")
        classes = tag.get("class") or []
        quirk = " ".join([str(tag.get("id") or ""), *classes])
        if (_CHROME.search(quirk) or re.search(r"(?:^|;)\s*display\s*:\s*none\b", style, re.I)
                or (tag.name == "header" and not tag.find_parent(["main", "article", "section"])
                    and not tag.find_parent(attrs={"role": "main"}))):
            tag.decompose()

    selected = _main_root(soup)
    groups = []
    heading = None
    blocks = []
    headings_by_level = {"h1": [], "h2": [], "h3": []}
    seen = set()
    paragraphs = []
    for tag in selected.find_all([*_HEADINGS, *_BLOCKS, *_LAYOUT]):
        if tag.name in _LAYOUT and tag.find([*_HEADINGS, *_BLOCKS, *_LAYOUT]):
            continue
        if tag.name in (*_BLOCKS, *_LAYOUT) and any(
            parent.name in _BLOCKS for parent in tag.parents if parent is not selected and isinstance(parent, Tag)
        ):
            continue
        value = _public_copy(tag.get_text(" ", strip=True))
        if not value or _UI_ONLY.fullmatch(value) or len(value) > 4200:
            continue
        if tag.name in (*_HEADINGS, "dt"):
            if len(value) <= 200:
                if blocks:
                    groups.append({"heading": heading, "text": "\n\n".join(blocks)})
                    blocks = []
                heading = value
                headings_by_level.setdefault("h3" if tag.name == "dt" else tag.name, []).append(value)
            continue
        if _word_count(value) < 2 or value.casefold() in seen:
            continue
        if tag.find("a") and _clean(" ".join(a.get_text(" ", strip=True) for a in tag.find_all("a"))) == value and _word_count(value) < 10:
            continue
        seen.add(value.casefold())
        paragraphs.append(value)
        blocks.append(value)
        if len(paragraphs) >= 100:
            break
    if blocks:
        groups.append({"heading": heading, "text": "\n\n".join(blocks)})
    if not paragraphs:
        # Some static sites use plain text directly in <main>. Do not fall
        # back to a whole-document string polluted by navigation.
        if selected is not soup and selected is not soup.body:
            value = _public_copy(selected.get_text(" ", strip=True))
            if 12 <= _word_count(value) and len(value) <= 4200:
                groups = [{"heading": None, "text": value}]
                paragraphs = [value]
    text_parts, sections = [], []
    used = 0
    for section in groups[:45]:
        included = []
        all_blocks = section["text"].split("\n\n")
        overhead = len(section["heading"] or "") + 4
        length = 0
        for block in all_blocks:
            if used + overhead + length + len(block) + 2 > 14000:
                break
            included.append(block)
            length += len(block) + 2
        if included:
            selected_section = {"heading": section["heading"], "text": "\n\n".join(included)}
            sections.append(selected_section)
            text_parts.append("\n".join(x for x in selected_section.values() if x))
            used += overhead + length
    text = "\n\n".join(text_parts)
    meaningful_copy = _word_count(" ".join(item["text"] for item in sections)) >= 12
    headings = list(dict.fromkeys(value for level in _HEADINGS for value in headings_by_level.get(level, [])))[:35]
    return {"title": title, "text": text if meaningful_copy else "", "headings": headings,
            "heading_levels": {k: v[:25] for k, v in headings_by_level.items()},
            "sections": sections if meaningful_copy else [], "public_business_facts": facts,
            "extraction_status": "MAIN_CONTENT" if meaningful_copy else "INSUFFICIENT_MAIN_CONTENT"}


def extract_scoped_pages(responses):
    """Keep HTML capture/metadata, but score/dedupe only meaningful business text."""
    output = []
    for response in responses:
        if not response.html:
            page = extract_page(response)
            page.evidence.update(discovery_policy=DISCOVERY_POLICY, captured_at=response.captured_at,
                                 extraction_status="NOT_EXTRACTED")
            output.append(page)
            continue
        page = extract_page(response)
        observed = extract_business_content(response.html, title=page.page_title, url=response.url)
        page.page_title = observed["title"] or None
        page.h1 = next(iter(observed["heading_levels"].get("h1", [])), None)
        page.h2_count = len(observed["heading_levels"].get("h2", []))
        page.h3_count = len(observed["heading_levels"].get("h3", []))
        # Do not expose navigation-contaminated body/evidence as report findings.
        page.body_text = observed["text"]
        page.word_count = _word_count(page.body_text)
        page.http_word_count = page.word_count
        page.extraction_method = "http_main" if page.word_count else "failed"
        page.extraction_failure_reason = None if page.word_count else "The authorized HTML did not contain enough visible main copy."
        raw = page.evidence
        # Retain safe structural metadata, not legacy excerpts derived from
        # the unfiltered shell (footer statistics, authors, marketing links).
        page.evidence = {
            "version": raw.get("version"), "identity": dict(raw.get("identity") or {}),
            "metadata": {"title": page.page_title, "canonical_url": page.canonical_url},
            "structured_data": {"schema_types": list(page.schema_types)},
            "links": {"internal_urls": []},
        }
        from urllib.parse import urlsplit
        from app.integration.discovery_evidence import public_content_path, website_origin
        for link in (raw.get("links") or {}).get("internal_urls", [])[:100]:
            try:
                target = urlsplit(link)
                if (website_origin(link) == website_origin(response.url) and not (target.query or target.fragment)
                        and public_content_path(target.path)):
                    page.evidence["links"]["internal_urls"].append(link)
            except (TypeError, ValueError):
                continue
        page.meta_description = _public_copy(page.meta_description or "") or None
        page.evidence.update(
            discovery_policy=DISCOVERY_POLICY, captured_at=response.captured_at,
            extraction_status=observed["extraction_status"],
            headings=observed["heading_levels"], sections=observed["sections"],
            content={"body_text": observed["text"], "preview": observed["text"][:500],
                     "word_count": page.word_count, "paragraph_count": sum(
                         section["text"].count("\n\n") + 1 for section in observed["sections"]
                     )},
        )
        page.evidence.setdefault("identity", {})["extraction_method"] = page.extraction_method
        page.evidence.setdefault("structured_data", {})["public_business_facts"] = observed["public_business_facts"]
        output.append(page)
    apply_duplicate_detection(output)
    return output
