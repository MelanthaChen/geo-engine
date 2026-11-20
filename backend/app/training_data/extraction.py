"""Bounded public HTTPS capture; no login, redirects, browser or paywall bypass."""
import hashlib
import ipaddress
import re
import socket
import time
from dataclasses import asdict
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from urllib.robotparser import RobotFileParser

import urllib3
from bs4 import BeautifulSoup

from app.services.website_audit.crawler import CrawlResponse
from app.services.website_audit.extractor import extract_page, normalized_content_sha256
from app.services.website_audit.evidence import json_ld_payloads
from app.training_data.models import now

USER_AGENT = "GEOResearchCollector/1.0"
MAX_BYTES = 2_000_000


def normalize_url(url):
    parts = urlsplit(url.strip())
    if parts.scheme not in {"https", "http"} or not parts.hostname or parts.username or parts.password:
        raise ValueError("Invalid public webpage URL")
    host = parts.hostname.encode("idna").decode().lower()
    port = parts.port
    host = f"[{host}]" if ":" in host else host
    authority = host if not port or (parts.scheme, port) in {("https", 443), ("http", 80)} else f"{host}:{port}"
    query = urlencode([(key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True)
                       if not key.lower().startswith("utm_") and key.lower() not in {"gclid", "fbclid"}])
    # Preserve path case, trailing slash, query order and meaningful query parameters.
    return urlunsplit((parts.scheme.lower(), authority, parts.path or "/", query, ""))


def public_address(url):
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.port not in {None, 443} or parsed.username or parsed.password:
        raise ValueError("Only public HTTPS on port 443 is collected")
    addresses = {item[4][0] for item in socket.getaddrinfo(parsed.hostname, 443, type=socket.SOCK_STREAM)}
    if not addresses or any(not ipaddress.ip_address(addr).is_global for addr in addresses):
        raise ValueError("Private, local or reserved destinations are blocked")
    return sorted(addresses)[0]


def bounded_get(url):
    parsed = urlsplit(url)
    address = public_address(url)
    # Pin the vetted address, preserving certificate validation/SNI and Host.
    # Disable retries and redirects; neither may silently bypass destination policy.
    pool = urllib3.HTTPSConnectionPool(address, port=443, server_hostname=parsed.hostname,
                                     assert_hostname=parsed.hostname, cert_reqs="CERT_REQUIRED",
                                     timeout=urllib3.Timeout(connect=10, read=15), maxsize=1)
    response = None
    try:
        response = pool.urlopen("GET", urlunsplit(("", "", parsed.path or "/", parsed.query, "")),
                                headers={"Host": parsed.hostname, "User-Agent": USER_AGENT, "Accept-Encoding": "identity"},
                                retries=False, redirect=False, preload_content=False)
        # Reject compression to keep the byte bound meaningful.
        if response.headers.get("Content-Encoding", "identity").lower() not in {"identity", ""}:
            raise ValueError("Compressed response rejected by capture policy")
        body = bytearray()
        deadline = time.monotonic() + 30
        while len(body) <= MAX_BYTES:
            if time.monotonic() > deadline:
                raise ValueError("Capture deadline exceeded")
            chunk = response.read1(min(65536, MAX_BYTES + 1 - len(body)), decode_content=False)
            if not chunk:
                break
            body.extend(chunk)
        if len(body) > MAX_BYTES:
            raise ValueError("Response exceeds 2 MB capture limit")
        return response.status, dict(response.headers), bytes(body)
    finally:
        if response is not None:
            response.close()
        pool.close()


class PolicyFetcher:
    def __init__(self, config, get=bounded_get, sleep=time.sleep):
        self.config, self.get, self.sleep = config, get, sleep
        self.last_request = 0.0

    def _get(self, url, delay=None):
        delay = max(self.config.delay_seconds, delay or 0)
        self.sleep(max(0, delay - (time.monotonic() - self.last_request)))
        try:
            return self.get(url)
        finally:
            self.last_request = time.monotonic()

    def capture(self, url):
        evidence = {"source_url": url, "captured_at": now().isoformat(), "method": "bounded-http-v1",
                    "raw_html": None, "extracted": None, "status": "unavailable", "policy": {"user_agent": USER_AGENT}}
        try:
            url = normalize_url(url)
            host = urlsplit(url).hostname
            def matches(domains):
                return any(host == domain.lower() or host.endswith("." + domain.lower()) for domain in domains)
            if matches(self.config.blocked_domains) or (self.config.allowed_domains and not matches(self.config.allowed_domains)):
                raise ValueError("Source excluded by domain policy")
            if urlsplit(url).scheme != "https":
                raise ValueError("Only HTTPS content capture is supported")
            robots_url = urlunsplit(("https", urlsplit(url).netloc, "/robots.txt", "", ""))
            status, headers, body = self._get(robots_url)
            robots = body.decode("utf-8", errors="replace")
            evidence["policy"].update(robots_url=robots_url, robots_status=status,
                                      robots_text=robots, robots_checked_at=now().isoformat())
            delay = 0
            if status == 200:
                parser = RobotFileParser()
                parser.parse(robots.splitlines())
                if not parser.can_fetch(USER_AGENT, url):
                    raise ValueError("robots.txt disallows collection")
                delay = parser.crawl_delay(USER_AGENT) or 0
                request_rate = parser.request_rate(USER_AGENT)
                if request_rate:
                    delay = max(delay, request_rate.seconds / request_rate.requests)
                if delay > 60:
                    raise ValueError("Source rate policy exceeds this worker's supported delay")
            elif status not in {404, 410}:
                raise ValueError(f"robots.txt unavailable or restricted (HTTP {status}); capture denied")
            status, headers, body = self._get(url, delay)
            headers = {key.lower(): value for key, value in headers.items()}
            evidence.update(http_status=status, response_headers={key: headers[key] for key in
                ("content-type", "last-modified", "etag", "x-robots-tag", "retry-after") if key in headers})
            if status != 200:
                raise ValueError(f"Source HTTP {status}; redirects, authentication and rate limits are not bypassed")
            if "text/html" not in headers.get("content-type", "").lower():
                raise ValueError("Source is not HTML")
            charset = re.search(r"charset=([\w-]+)", headers.get("content-type", ""), re.I)
            html = body.decode(charset.group(1) if charset else "utf-8", errors="replace")
            soup = BeautifulSoup(html, "html.parser")
            directives = headers.get("x-robots-tag", "") + " " + " ".join(str(tag.get("content", ""))
                for tag in soup.find_all("meta") if str(tag.get("name", "")).lower() in {"robots", "georesearchcollector"})
            if any(token in directives.lower() for token in ("noindex", "noarchive", "nosnippet", "noai", "none")):
                raise ValueError("Source retention restricted by robots directives")
            page = extract_page(CrawlResponse(url=url, status_code=status, html=html, html_accepted=True, requested_url=url))
            extracted = asdict(page)
            main = soup.find("main") or soup.find("article") or soup.body or soup
            for tag in main.find_all(["script", "style", "nav", "footer", "noscript"]):
                tag.decompose()
            extracted["main_content"] = main.get_text(" ", strip=True)
            extracted["content_sha256"] = normalized_content_sha256(extracted["main_content"])
            extracted["json_ld"] = json_ld_payloads(BeautifulSoup(html, "html.parser"))
            evidence.update(status="extracted" if page.body_text else "empty", raw_html=html,
                            raw_bytes_sha256=hashlib.sha256(body).hexdigest(), extracted=extracted)
        except Exception as exc:
            # Never expose provider credentials, request headers or arbitrary transport messages.
            evidence["error"] = str(exc) if isinstance(exc, ValueError) else f"Capture failed ({type(exc).__name__})"
        return evidence


def analyze(query, snapshot):
    extracted = snapshot.get("extracted") or {}
    evidence = extracted.get("evidence") or {}
    text = extracted.get("main_content", "")
    tokens = set(re.findall(r"\w+", query.casefold()))
    words = set(re.findall(r"\w+", text.casefold()))
    return {
        "version": "observed-geo-features-v1", "kind": "observational",
        "query_token_coverage": len(tokens & words) / len(tokens) if tokens and text else None,
        "word_count": extracted.get("word_count"), "headings": evidence.get("headings"),
        "faq": evidence.get("strategies", {}).get("faq"),
        "citation_structure": evidence.get("strategies", {}).get("citation"),
        "declared_authorship": evidence.get("authorship"),
        "structured_data": evidence.get("structured_data"),
        "readability": evidence.get("strategies", {}).get("fluency"),
        "factual_evidence_candidates": evidence.get("strategies", {}).get("statistics"),
        "label": {"value": None, "confidence": None, "status": "unreviewed"},
        "ai_citation_observed": False, "causal_rank_explanation": None,
        "limitations": ["Token overlap is a relevance proxy, not a semantic judgment.",
                       "Source authority, factual truth, completeness and declared dates are unverified.",
                       "Search order is not an AI citation or a supervised ground-truth label."],
    }
