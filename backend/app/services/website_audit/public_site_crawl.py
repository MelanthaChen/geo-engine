"""Bounded same-site audit for consent-bound, explicit business-v2 research."""
from collections import Counter
from datetime import datetime, timezone
import ipaddress
import re
import socket
import ssl
from time import monotonic, sleep
from urllib.parse import parse_qsl, unquote, urljoin, urlparse
from xml.etree import ElementTree

from bs4 import BeautifulSoup
import certifi
import urllib3

from app.integration.discovery_evidence import prioritize_paths, public_content_path, website_origin
from app.services.website_audit.crawler import (
    CrawlCoverage, CrawlResponse, CrawlResult, looks_like_asset,
    local_name, normalize_url, parse_robots_sitemaps,
)

AGENT = "GEOEngineAuditBot"
USER_AGENT = AGENT + "/1.0 (website audit; contact site owner)"
MAX_BODY = 1_000_000
MAX_URLS = 400
_TRACKING = {'gclid', 'fbclid', 'msclkid', 'gbraid', 'wbraid'}


def _approved_addresses(host):
    try:
        raw = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
        addresses = tuple(dict.fromkeys(info[4][0] for info in raw))
        if not all(ipaddress.ip_address(ip).is_global for ip in addresses):
            return ()
        return tuple(sorted(addresses, key=lambda address: ipaddress.ip_address(address).version))
    except (OSError, ValueError):
        return ()


class Robots:
    def __init__(self, text):
        groups = []
        agents, rules, delay = [], [], 0.0
        started = False
        for line in text.splitlines():
            name, separator, value = line.split("#", 1)[0].partition(":")
            if not separator:
                continue
            name, value = name.strip().lower(), value.strip()
            if name == "user-agent":
                if started:
                    groups.append((agents, rules, delay))
                    agents, rules, delay = [], [], 0.0
                    started = False
                if value:
                    agents.append(value.lower())
            elif agents and name in {"allow", "disallow", "crawl-delay"}:
                started = True
                if name in {"allow", "disallow"} and value.startswith("/"):
                    rules.append((value, name == "allow"))
                elif name == "crawl-delay" and re.fullmatch(r"\d+(?:\.\d+)?", value):
                    delay = float(value)
        if agents:
            groups.append((agents, rules, delay))
        matches = []
        for agents, rules, delay in groups:
            ranks = [0 if agent == "*" else len(agent) for agent in agents
                     if agent == "*" or agent == AGENT.lower()]
            if ranks:
                matches.append((max(ranks), rules, delay))
        best = max((r for r, _, __ in matches), default=-1)
        self.rules = [rule for rank, rules, _ in matches if rank == best for rule in rules]
        self.delay = max((d for rank, _, d in matches if rank == best), default=0.0)

    def permits(self, url):
        path = unquote(urlparse(url).path or "/")
        matched = []
        for rule, allowed in self.rules:
            rule = unquote(rule)
            ends = rule.endswith("$")
            base = rule[:-1] if ends else rule
            regex = ".*".join(re.escape(piece) for piece in base.split("*"))
            if re.match(regex + ("$" if ends else ""), path):
                matched.append((len(base.replace("*", "")), allowed))
        return max(matched, default=(0, True))[1]


class _SiteReader:
    def __init__(self, host, timeout_seconds=32):
        self.host = host
        self.deadline = monotonic() + min(max(timeout_seconds, 1), 32)
        self.last_request = 0.0
        self.robots = None
        self.stopped = False
        self.requests = 0
        self.last_issue = None
        self.tls = ssl.create_default_context(cafile=certifi.where())

    def get(self, url, *, robots=False, allowed=None, deadline=None):
        deadline = min(self.deadline, deadline) if deadline is not None else self.deadline
        self.last_issue = None
        # Enforce before every request, including every redirect. No alternate
        # host, browser fallback, cookies, credentials or login retry.
        for _ in range(3):
            if self.stopped or self.requests >= 22:
                self.last_issue = "request_budget_or_throttled"
                break
            if website_origin(url) != self.host or (allowed and not allowed(url)):
                self.last_issue = "out_of_scope_redirect"
                break
            if not robots and (not self.robots or not self.robots.permits(url)):
                self.last_issue = "robots_disallowed"
                break
            pause = max(0, max(0.2, self.robots.delay if self.robots else 0)
                        - (monotonic() - self.last_request))
            if monotonic() + pause + 1 >= deadline:
                self.last_issue = 'time_budget_exhausted'
                break
            if pause:
                sleep(pause)
            self.last_request = monotonic()
            # Resolve and pin the peer for this request. The TLS certificate
            # still has to match the original website hostname; no ambient
            # netrc, proxy, cookie jar or credential headers are used.
            addresses = _approved_addresses(self.host)
            if not addresses or monotonic() >= deadline:
                self.last_issue = 'public_dns_unavailable_or_time_budget'
                break
            parsed = urlparse(url)
            host_header = f"[{self.host}]" if ":" in self.host else self.host
            pool = urllib3.HTTPSConnectionPool(
                addresses[0], port=443, server_hostname=self.host, assert_hostname=self.host,
                ssl_context=self.tls, maxsize=1,
            )
            response = None
            try:
                self.requests += 1
                response = pool.urlopen(
                    "GET", parsed.path or "/", redirect=False, retries=False,
                    preload_content=False,
                    timeout=urllib3.util.Timeout(total=max(0.25, min(5, deadline - monotonic())),
                                                 connect=3, read=4),
                    headers={"Host": host_header, "User-Agent": USER_AGENT, "Accept-Encoding": "gzip, deflate"},
                )
                code = response.status
                if code in {301, 302, 303, 307, 308}:
                    target = urljoin(url, response.headers.get("location") or "")
                    if not target or urlparse(target).query or (robots and urlparse(target).path != "/robots.txt"):
                        self.last_issue = "unsupported_redirect"
                        break
                    url = target
                    continue
                if code in {429, 503}:
                    self.stopped = True
                ctype = response.headers.get("content-type", "").lower()
                header = response.headers.get("X-Robots-Tag", "").lower()
                if not 200 <= code < 300:
                    self.last_issue = f"http_{code}"
                    return url, code, ctype, ""
                if not robots and re.search(r"\b(noindex|none|noarchive|nosnippet)\b", header):
                    self.last_issue = "robots_header_restricted"
                    return url, code, ctype, ""
                content = bytearray()
                for chunk in response.stream(amt=16_384, decode_content=True):
                    content.extend(chunk)
                    if len(content) > MAX_BODY or monotonic() >= deadline:
                        self.last_issue = 'response_size_or_time_budget'
                        return url, None, "", ""
                charset = re.search(r"charset=([^;\s]+)", ctype)
                encoding = charset[1].strip(chr(34) + chr(39)) if charset else "utf-8"
                return url, code, ctype, content.decode(encoding, errors="replace")
            except (urllib3.exceptions.HTTPError, OSError, LookupError, ValueError):
                self.last_issue = 'http_or_encoding_error'
                break
            finally:
                if response is not None:
                    response.close()
                pool.close()
        return url, None, "", ""


def _link_url(value, base):
    """Keep true link URLs; only strip non-functional tracking parameters."""
    if not isinstance(value, str) or not value.strip() or value.startswith(("#", "mailto:", "tel:")):
        return None
    try:
        url = urlparse(urljoin(base, value.strip()))
        params = parse_qsl(url.query, keep_blank_values=True, max_num_fields=20)
        if url.query and (not params or any(
            not (k.lower().startswith("utm_") or k.lower() in _TRACKING) for k, _ in params
        )):
            return None
        return url._replace(query="", fragment="").geturl()
    except (TypeError, ValueError):
        return None


def crawl_scoped_website(website, *, page_limit=10, timeout_seconds=32, seed_urls=()):
    host = website_origin(website)
    if not host:
        raise ValueError("The authorized website must be an HTTPS website without credentials or a nonstandard port.")
    parsed = urlparse(website)
    if parsed.query or parsed.fragment or parsed.params:
        raise ValueError("An exact website scope without a query or fragment is required.")
    audited_url = normalize_url(website)
    base = f"https://{host}/"
    scope = unquote(urlparse(audited_url).path).rstrip("/")
    page_limit = min(max(page_limit, 1), 10)

    def in_scope(url):
        try:
            locator = urlparse(url)
        except (TypeError, ValueError):
            return False
        path = unquote(locator.path)
        return (website_origin(url) == host and not (locator.query or locator.params)
                and public_content_path(path)
                and all(piece not in {".", ".."} for piece in path.split("/"))
                and (not scope or path.rstrip("/") == scope or path.startswith(scope + "/")))

    reader = _SiteReader(host, timeout_seconds=timeout_seconds)
    _, robots_code, robots_type, robots_text = reader.get(urljoin(base, "robots.txt"), robots=True)
    robots_detected = bool(robots_text)
    discovered = {audited_url: website}
    home_links, sitemap, seen = set(), set(), set()
    responses, rejected = [], []
    diagnostics = Counter()
    page_attempts = 0

    def admit_link(url, *, from_navigation=False):
        if not url or not in_scope(url) or looks_like_asset(urlparse(url).path):
            return None
        key = normalize_url(url)
        if key in discovered or len(discovered) < MAX_URLS:
            discovered.setdefault(key, url)
            if from_navigation:
                home_links.add(key)
            return key
        return None

    def request_page(target):
        nonlocal page_attempts
        page_attempts += 1
        seen.add(target)
        final, code, ctype, body = reader.get(discovered[target], allowed=in_scope)
        captured = datetime.now(timezone.utc).isoformat()
        reason = reader.last_issue
        if not in_scope(final) or code is None or not 200 <= code < 300 or not body or "html" not in ctype:
            reason = reason or "unsupported_or_empty_response"
        else:
            soup = BeautifulSoup(body, "html.parser")
            if any(re.search(r"\b(noindex|none|noarchive|nosnippet)\b", tag.get("content") or "", re.I)
                   for tag in soup.find_all("meta", attrs={"name": re.compile(r"^(?:robots|" + AGENT + r")$", re.I)})):
                reason = "robots_meta_restricted"
            else:
                final_key = normalize_url(final)
                seen.add(final_key)
                if any(response.url == final_key for response in responses):
                    diagnostics["redirect_duplicate"] += 1
                    return
                responses.append(CrawlResponse(
                    url=final_key, status_code=code, html=body, content_type=ctype,
                    html_accepted=True, requested_url=target, captured_at=captured,
                ))
                # Resolve relative links against the response URL before
                # canonicalizing; preserve the server's directory slash.
                for anchor in soup.select("a[href], a[data-href], button[data-href], area[href]"):
                    href = anchor.get("href")
                    if not href or href == "#":
                        href = anchor.get("data-href")
                    primary = target == audited_url or bool(
                        anchor.find_parent(["nav"]) or anchor.find_parent(attrs={"role": "navigation"})
                    )
                    admit_link(_link_url(href, final), from_navigation=primary)
                return
        diagnostics[reason] += 1
        rejected.append(CrawlResponse(
            url=target, status_code=code, html="", error=reason,
            content_type=ctype, requested_url=target, captured_at=captured,
        ))

    def next_page():
        remaining = {key for key, url in discovered.items() if key not in seen and reader.robots.permits(url)}
        chosen = prioritize_paths(remaining.intersection(home_links)) or prioritize_paths(remaining)
        return chosen[0] if chosen else None

    def read_sitemaps():
        try:
            robot_maps = parse_robots_sitemaps(robots_text, base, host)
        except (TypeError, ValueError):
            robot_maps = []
        queue = list(dict.fromkeys([*robot_maps, urljoin(base, "sitemap.xml")]))[:12]
        visited = set()
        # Metadata discovery cannot exhaust the budget allocated to actual HTML.
        deadline = monotonic() + min(5.5, max(0, (reader.deadline - monotonic()) / 3))
        while queue and len(visited) < 3 and len(sitemap) < 300 and monotonic() + 1 < deadline and not reader.stopped:
            url = queue.pop(0)
            if url in visited or not reader.robots.permits(url):
                continue
            visited.add(url)
            response_url, code, _, body = reader.get(url, deadline=deadline)
            if code != 200 or not body:
                continue
            try:
                root = ElementTree.fromstring(body)
            except ElementTree.ParseError:
                continue
            kind = local_name(root.tag)
            if kind not in {"urlset", "sitemapindex"}:
                continue
            for node in root.iter():
                if local_name(node.tag) != "loc" or not node.text:
                    continue
                value = _link_url(node.text, response_url)
                if not value or website_origin(value) != host:
                    continue
                if kind == "sitemapindex" and len(queue) < 12:
                    queue.append(value)
                elif kind == "urlset" and len(sitemap) < 300:
                    key = admit_link(value)
                    if key:
                        sitemap.add(key)

    if robots_code in {404, 410} or (robots_code is not None and 200 <= robots_code < 300 and
                                      "html" not in robots_type and not robots_text.lstrip().startswith("<")):
        reader.robots = Robots(robots_text)
    if not reader.robots:
        diagnostics["robots_unavailable_or_restricted"] += 1
    elif reader.robots.delay > 2:
        diagnostics["robots_delay_exceeds_run_budget"] += 1
    else:
        if in_scope(website) and reader.robots.permits(website):
            request_page(audited_url)
        for url in list(seed_urls)[:12]:
            admit_link(_link_url(url, website), from_navigation=True)
        # Capture navigation-driven HTML first; sitemap files are supplementary.
        while page_attempts < min(4, page_limit) and not reader.stopped:
            target = next_page()
            if not target:
                break
            request_page(target)
        if page_attempts < page_limit and not reader.stopped:
            read_sitemaps()
        while page_attempts < page_limit and not reader.stopped:
            target = next_page()
            if not target:
                break
            request_page(target)
        diagnostics["robots_disallowed"] += sum(not reader.robots.permits(url) for url in discovered.values())

    return CrawlResult(
        responses=responses, rejected=rejected,
        coverage=CrawlCoverage(
            inventory_source="navigation+sitemap" if sitemap else "recursive_links", crawl_limit=page_limit,
            sample_page_limit=page_limit, discovered_urls=len(discovered), selected_urls=0,
            not_selected_due_to_sampling=max(len(discovered) - page_attempts, 0),
            requested_urls=page_attempts, successful_responses=len(responses), accepted_html_responses=len(responses),
            robots_txt_detected=robots_detected, sitemap_url_count=len(sitemap),
            skipped_due_to_limit=max(len(discovered) - page_limit, 0),
            candidate_page_limit=page_limit, candidate_urls=page_attempts,
        ),
        audited_url=audited_url, homepage_url=audited_url, homepage_links=home_links, sitemap_urls=sitemap,
        diagnostics={name: count for name, count in diagnostics.items() if count},
    )
