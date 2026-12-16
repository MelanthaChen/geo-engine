"""Bounded same-site audit for consent-bound, explicit business-v2 research."""
import ipaddress
import re
import socket
import ssl
from time import monotonic, sleep
from urllib.parse import unquote, urljoin, urlparse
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
MAX_BODY = 512_000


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
    def __init__(self, host):
        self.host = host
        self.deadline = monotonic() + 32
        self.last_request = 0.0
        self.robots = None
        self.stopped = False
        self.tls = ssl.create_default_context(cafile=certifi.where())

    def get(self, url, *, robots=False, allowed=None):
        # Enforce before every request, including every redirect. No alternate
        # host, browser fallback, cookies, credentials or login retry.
        for _ in range(3):
            if (self.stopped or website_origin(url) != self.host or (allowed and not allowed(url))
                    or (not robots and (not self.robots or not self.robots.permits(url)))):
                break
            pause = max(0, max(0.2, self.robots.delay if self.robots else 0)
                        - (monotonic() - self.last_request))
            if monotonic() + pause + 1 >= self.deadline:
                break
            if pause:
                sleep(pause)
            self.last_request = monotonic()
            # Resolve and pin the peer for this request. The TLS certificate
            # still has to match the original website hostname; no ambient
            # netrc, proxy, cookie jar or credential headers are used.
            addresses = _approved_addresses(self.host)
            if not addresses or monotonic() >= self.deadline:
                break
            parsed = urlparse(url)
            host_header = f"[{self.host}]" if ":" in self.host else self.host
            pool = urllib3.HTTPSConnectionPool(
                addresses[0], port=443, server_hostname=self.host, assert_hostname=self.host,
                ssl_context=self.tls, maxsize=1,
            )
            response = None
            try:
                response = pool.urlopen(
                    "GET", parsed.path or "/", redirect=False, retries=False,
                    preload_content=False,
                    timeout=urllib3.util.Timeout(total=max(0.25, min(5, self.deadline - monotonic())),
                                                 connect=3, read=4),
                    headers={"Host": host_header, "User-Agent": USER_AGENT, "Accept-Encoding": "identity"},
                )
                code = response.status
                if code in {301, 302, 303, 307, 308}:
                    target = urljoin(url, response.headers.get("location") or "")
                    if not target or urlparse(target).query or (robots and urlparse(target).path != "/robots.txt"):
                        break
                    url = target
                    continue
                if code in {429, 503}:
                    self.stopped = True
                ctype = response.headers.get("content-type", "").lower()
                header = response.headers.get("X-Robots-Tag", "").lower()
                if not 200 <= code < 300 or not robots and re.search(r"\b(noindex|none|noarchive|nosnippet)\b", header):
                    return url, code, ctype, ""
                content = bytearray()
                for chunk in response.stream(amt=16_384, decode_content=False):
                    content.extend(chunk)
                    if len(content) > MAX_BODY or monotonic() >= self.deadline:
                        return url, None, "", ""
                charset = re.search(r"charset=([^;\s]+)", ctype)
                encoding = charset[1].strip(chr(34) + chr(39)) if charset else "utf-8"
                return url, code, ctype, content.decode(encoding, errors="replace")
            except (urllib3.exceptions.HTTPError, OSError, LookupError, ValueError):
                break
            finally:
                if response is not None:
                    response.close()
                pool.close()
        return url, None, "", ""


def crawl_scoped_website(website, *, page_limit=10):
    host = website_origin(website)
    if not host:
        raise ValueError("The authorized website must be an HTTPS website without credentials or a nonstandard port.")
    parsed = urlparse(website)
    if parsed.query or parsed.fragment or parsed.params:
        raise ValueError("An exact website scope without a query or fragment is required.")
    audited_url = normalize_url(website)
    base = f"https://{host}/"
    scope = unquote(urlparse(audited_url).path).rstrip("/")

    def in_scope(url):
        path = unquote(urlparse(url).path)
        return (website_origin(url) == host and not (urlparse(url).query or urlparse(url).params) and public_content_path(path) and
                all(piece not in {".", ".."} for piece in path.split("/")) and
                (not scope or path == scope or path.startswith(scope + "/")))

    reader = _SiteReader(host)
    _, robots_code, robots_type, robots_text = reader.get(urljoin(base, "robots.txt"), robots=True)
    robots_detected = bool(robots_text)
    discovered, home_links, sitemap, seen = {audited_url}, set(), set(), set()
    responses = []
    if robots_code in {404, 410} or (robots_code is not None and 200 <= robots_code < 300 and
                                      "html" not in robots_type and not robots_text.lstrip().startswith("<")):
        reader.robots = Robots(robots_text)
    if reader.robots and reader.robots.delay <= 2:
        pending_maps = [*parse_robots_sitemaps(robots_text, base, host), urljoin(base, "sitemap.xml")]
        seen_maps = set()
        while pending_maps and len(seen_maps) < 3 and len(sitemap) < 300:
            url = pending_maps.pop(0)
            if url in seen_maps or not reader.robots.permits(url):
                continue
            seen_maps.add(url)
            _, code, _, body = reader.get(url)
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
                value = urljoin(base, node.text.strip())
                if website_origin(value) != host or urlparse(value).query:
                    continue
                try:
                    value = normalize_url(value)
                except ValueError:
                    continue
                if kind == "sitemapindex" and len(pending_maps) < 15:
                    pending_maps.append(value)
                elif kind == "urlset" and in_scope(value) and len(sitemap) < 300:
                    sitemap.add(value)
        discovered.update(sitemap)
        while len(seen) < min(max(page_limit, 1), 10) and not reader.stopped:
            choices = [audited_url, *prioritize_paths(
                url for url in discovered if url not in seen and in_scope(url)
            )]
            target = next((url for url in choices if url not in seen and reader.robots.permits(url)), None)
            if not target:
                break
            seen.add(target)
            final, code, ctype, body = reader.get(target, allowed=in_scope)
            if not in_scope(final) or code is None or not 200 <= code < 300 or not body or "html" not in ctype:
                continue
            soup = BeautifulSoup(body, "html.parser")
            if any(re.search(r"\b(noindex|none|noarchive|nosnippet)\b", tag.get("content") or "", re.I)
                   for tag in soup.find_all("meta", attrs={"name": re.compile(r"^(?:robots|" + AGENT + r")$", re.I)})):
                continue
            final = normalize_url(final)
            responses.append(CrawlResponse(url=final, status_code=code, html=body, content_type=ctype,
                                           html_accepted=True, requested_url=target))
            links = set()
            for anchor in soup.find_all("a", href=True):
                try:
                    linked = urljoin(final, anchor["href"])
                    if in_scope(linked) and not looks_like_asset(urlparse(linked).path):
                        links.add(normalize_url(linked))
                except (ValueError, TypeError):
                    continue
            discovered.update(links)
            if target == audited_url:
                home_links.update(links)
    return CrawlResult(
        responses=responses,
        coverage=CrawlCoverage(
            inventory_source="sitemap" if sitemap else "recursive_links", crawl_limit=page_limit,
            sample_page_limit=page_limit, discovered_urls=len(discovered), selected_urls=0,
            not_selected_due_to_sampling=max(len(discovered) - len(seen), 0),
            requested_urls=len(seen), successful_responses=len(responses),
            accepted_html_responses=len(responses), robots_txt_detected=robots_detected,
            sitemap_url_count=len(sitemap), skipped_due_to_limit=max(len(discovered) - page_limit, 0), candidate_page_limit=page_limit, candidate_urls=len(seen),
        ),
        audited_url=audited_url, homepage_url=audited_url, homepage_links=home_links, sitemap_urls=sitemap,
    )
