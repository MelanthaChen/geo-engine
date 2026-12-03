"""Bounded public HTTPS capture; no login, redirects, browser or paywall bypass."""
import hashlib
import ipaddress
import re
import socket
import time
import idna
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from dataclasses import asdict
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from urllib.robotparser import RobotFileParser

import urllib3
from bs4 import BeautifulSoup

from app.services.website_audit.crawler import CrawlResponse
from app.services.website_audit.extractor import extract_page, normalized_content_sha256
from app.services.website_audit.evidence import json_ld_payloads
from app.training_data.models import now

USER_AGENT = "GEOResearchCollector/1.0 (+https://github.com/MelanthaChen/geo-engine)"
MAX_BYTES = 2_000_000


def canonical_host(host):
    host = host.rstrip(".").lower()
    if not host:
        raise ValueError("Invalid hostname")
    try:
        return ipaddress.ip_address(host).compressed.lower()
    except ValueError:
        pass
    try:
        return idna.encode(host, uts46=True, std3_rules=True).decode("ascii").lower().rstrip(".")
    except (UnicodeError, idna.IDNAError) as exc:
        raise ValueError("Invalid internationalized hostname") from exc


def normalize_url(url):
    parts = urlsplit(url.strip())
    if parts.scheme not in {"https", "http"} or not parts.hostname or parts.username or parts.password:
        raise ValueError("Invalid public webpage URL")
    host = canonical_host(parts.hostname)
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
    def __init__(self, config, get=bounded_get, sleep=time.sleep, *, clock=time.time, cooldowns=None,
                 persist_cooldown=None, load_cooldown=None, user_agent=USER_AGENT):
        self.config, self.get, self.sleep, self.clock = config, get, sleep, clock
        self.user_agent = user_agent
        self.persist_cooldown = persist_cooldown
        self.load_cooldown = load_cooldown
        self.cooldowns = cooldowns if cooldowns is not None else {}
        self.last_origin_request = {}
        self.origin_delays = {}

    @staticmethod
    def origin(url):
        parts = urlsplit(url)
        host = canonical_host(parts.hostname or "")
        host = f"[{host}]" if ":" in host else host
        return f"{parts.scheme.lower()}://{host}:{parts.port or (443 if parts.scheme == 'https' else 80)}"

    @staticmethod
    def retry_after(headers, now):
        value = next((v for k,v in headers.items() if k.lower() == "retry-after"), None)
        if not value: return None
        try: return now + max(0.0, min(float(value), 86400.0))
        except ValueError:
            try:
                target = parsedate_to_datetime(value)
                if target.tzinfo is None: target = target.replace(tzinfo=timezone.utc)
                return now + max(0.0, min((target - datetime.fromtimestamp(now, timezone.utc)).total_seconds(), 86400.0))
            except (TypeError, ValueError, OverflowError): return None

    def _get(self, url, delay=None):
        origin = self.origin(url)
        now = self.clock()
        self.restore_cooldown(origin)
        wait = max(self.config.delay_seconds, delay or 0, self.cooldowns.get(origin, 0)-now,
                   self.last_origin_request.get(origin, 0)+max(self.config.delay_seconds, delay or 0)-now)
        if wait > 0: self.sleep(wait)
        response = self.get(url)
        now = self.clock()
        self.last_origin_request[origin] = now
        status, headers, _ = response
        deadline = self.cooldowns.get(origin, 0)
        if status == 429:
            deadline = max(deadline, self.retry_after(headers, now) or now + 60)
        if self.origin_delays.get(origin, 0):
            deadline = max(deadline, now + self.origin_delays[origin])
        if deadline > now:
            self.cooldowns[origin] = deadline
            self._persist_cooldown(origin, deadline)
        return response

    def _persist_cooldown(self, origin, deadline):
        if self.persist_cooldown:
            self.persist_cooldown(origin, deadline)
            return
        try:
            from app.core.database import SessionLocal
            from app.training_data.models import CollectionOriginState
            with SessionLocal() as db:
                row = db.query(CollectionOriginState).filter_by(origin=origin).first()
                current = row.cooldown_until.timestamp() if row and row.cooldown_until.tzinfo else (
                    row.cooldown_until.replace(tzinfo=timezone.utc).timestamp() if row else 0
                )
                if row is None:
                    row = CollectionOriginState(origin=origin, cooldown_until=datetime.fromtimestamp(deadline, timezone.utc))
                    db.add(row)
                elif current < deadline:
                    row.cooldown_until = datetime.fromtimestamp(deadline, timezone.utc)
                db.commit()
        except Exception:
            # The worker caller is serialized with PostgreSQL advisory lock;
            # failure to durably save a cooldown aborts capture (fail closed).
            raise ValueError("Could not persist origin rate-limit cooldown")

    def restore_cooldown(self, origin):
        if origin in self.cooldowns: return self.cooldowns[origin]
        if self.load_cooldown:
            value = self.load_cooldown(origin)
            if value is not None:
                self.cooldowns[origin] = value
            return self.cooldowns.get(origin, 0)
        try:
            from app.core.database import SessionLocal
            from app.training_data.models import CollectionOriginState
            with SessionLocal() as db:
                row=db.query(CollectionOriginState).filter_by(origin=origin).first()
                if row: self.cooldowns[origin]=row.cooldown_until.timestamp() if row.cooldown_until.tzinfo else row.cooldown_until.replace(tzinfo=timezone.utc).timestamp()
        except Exception as exc:
            raise ValueError("Could not restore origin rate-limit cooldown") from exc
        return self.cooldowns.get(origin, 0)

    def capture(self, url):
        evidence = {"source_url": url, "captured_at": now().isoformat(), "method": "bounded-http-v1",
                    "raw_html": None, "extracted": None, "status": "unavailable", "policy": {"user_agent": self.user_agent}}
        try:
            url = normalize_url(url)
            host = canonical_host(urlsplit(url).hostname or "")
            def matches(domains):
                return any(host == canonical_host(domain) or host.endswith("." + canonical_host(domain)) for domain in domains)
            if matches(self.config.blocked_domains) or (self.config.allowed_domains and not matches(self.config.allowed_domains)):
                raise ValueError("Source excluded by domain policy")
            if urlsplit(url).scheme != "https":
                raise ValueError("Only HTTPS content capture is supported")
            robots_url = urlunsplit(("https", urlsplit(url).netloc, "/robots.txt", "", ""))
            status, headers, body = self._get(robots_url, max(self.config.delay_seconds, self.restore_cooldown(self.origin(robots_url))-self.clock()))
            robots = body.decode("utf-8", errors="replace")
            evidence["policy"].update(robots_url=robots_url, robots_status=status,
                                      robots_text=robots, robots_checked_at=now().isoformat())
            delay = 0
            if status == 200:
                parser = RobotFileParser()
                parser.parse(robots.splitlines())
                if not parser.can_fetch(self.user_agent, url):
                    raise ValueError("robots.txt disallows collection")
                delay = parser.crawl_delay(self.user_agent) or 0
                origin = self.origin(robots_url)
                request_rate = parser.request_rate(self.user_agent)
                if request_rate:
                    delay = max(delay, request_rate.seconds / request_rate.requests)
                if delay > 60:
                    raise ValueError("Source rate policy exceeds this worker's supported delay")
                self.origin_delays[origin] = delay
                deadline = max(self.cooldowns.get(origin, 0), self.clock() + delay)
                self.cooldowns[origin] = deadline
                if delay:
                    self._persist_cooldown(origin, deadline)
            elif status not in {404, 410}:
                raise ValueError(f"robots.txt unavailable or restricted (HTTP {status}); capture denied")
            status, headers, body = self._get(url, delay)
            if status in {301,302,303,307,308} and headers.get("Location"):
                from urllib.parse import urljoin
                redirected=normalize_url(urljoin(url,headers["Location"]))
                redirected_host=canonical_host(urlsplit(redirected).hostname or "")
                redirect_matches = lambda domains: any(
                    redirected_host == canonical_host(domain)
                    or redirected_host.endswith("." + canonical_host(domain))
                    for domain in domains
                )
                if redirect_matches(self.config.blocked_domains) or (self.config.allowed_domains and not redirect_matches(self.config.allowed_domains)):
                    raise ValueError("Redirect destination excluded by domain policy")
                raise ValueError("Redirect capture disabled; destination passed domain policy")
            if status == 429:
                evidence["retry_after"] = next((v for k,v in headers.items() if k.lower()=="retry-after"), None)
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
