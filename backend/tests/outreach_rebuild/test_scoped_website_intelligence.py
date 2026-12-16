from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.core.database import Base
from app.integration.discovery_evidence import build_discovery_evidence
from app.models import Property
from app.services.website_audit.audit_service import run_website_audit
from app.services.website_audit.business_content import DISCOVERY_POLICY
from app.services.website_audit import public_site_crawl


SITE = "https://guest.example"
HOME = '''
<html><head><title>Harbor Grove Inn</title>
<script type="application/ld+json">
{"@type":"BedAndBreakfast","name":"Harbor Grove Inn","url":"/","description":"Lodging with a public breakfast menu",
 "address":{"streetAddress":"123 Seaside Avenue","addressLocality":"Port Hollis","addressRegion":"Maine"},
 "amenityFeature":[{"name":"On-site parking","value":true},{"name":"Pool","value":false}]}
</script></head><body>
<header><p>Do not treat this entrance banner as business evidence.</p><nav>
  <a href="/stay/">Rooms and suites</a><button data-href="/policies">Guest policies</button>
  <a href="/private">Private pages</a><a href="https://elsewhere.example/">Visit partner</a>
  <a href="/faq?event_token=abc">Private query link</a>
</nav></header>
<div id="cookie-banner"><p>Cookies are used to make this site work.</p></div>
<main><header><h1>Harbor Grove Inn</h1></header><h2>Historic lodging near the harbor</h2>
<p>This historic inn in Port Hollis, Maine welcomes visitors looking for breakfast and a quiet harbor stay.</p>
<a href="mailto:contact@example.com">contact@example.com</a>
<p>Call 207-555-0101 for more information about which dates are available.</p>
</main><footer><p>Footer Legal navigation</p></footer>
</body></html>
'''
ROOMS = '''<html><head><title>Rooms and suites</title></head><body>
<nav><a href="/login">Sign in</a></nav>
<main id="main"><h1>Guest rooms</h1><h2>Accessible room details</h2>
<p>Accessible rooms can be requested from the front office when a guest plans a visit.</p>
<a href="accessible?utm_source=window">Accessible accommodation details</a></main>
<script src="/client"></script><script src="/other"></script><script>window.PAGE = "placeholder"</script>
</body></html>'''
ACCESS = '''<html><head><title>Accessible accommodation</title></head><body><main>
<h1>Accessible accommodation</h1><p>An accessible entrance is reached from the guest parking area beside the courtyard.</p>
</main></body></html>'''
POLICY = '''<html><head><title>Policies</title></head><body><main>
<h1>Guest policies</h1><h2>Breakfast</h2><p>Breakfast included for guests is offered in the main dining room every morning.</p>
<h2>Pets</h2><p>Pets welcome in one specified room type upon prior confirmation with the business.</p>
</main></body></html>'''
JS_ONLY = '''<html><title>Shell</title><body><nav><p>Navigation labels and login menu shared across all site pages</p></nav>
<div id="root"></div><script>start()</script></body></html>'''


def test_scope_persists_multi_page_main_evidence_and_failed_capture(monkeypatch):
    attempted = []
    fixtures = {
        SITE + "/robots.txt": (200, "text/plain", "User-agent: *\nDisallow: /private\n"),
        SITE: (200, "text/html", HOME),
        SITE + "/stay/": (200, "text/html", ROOMS),
        SITE + "/stay/accessible": (200, "text/html", ACCESS),
        SITE + "/policies": (200, "text/html", POLICY),
        SITE + "/sitemap.xml": (200, "application/xml", f"<urlset><url><loc>{SITE}/details</loc></url></urlset>"),
        SITE + "/details": (200, "text/html", JS_ONLY),
    }

    def get(self, url, **kwargs):
        if kwargs.get("allowed"):
            assert kwargs["allowed"](url)
        self.last_issue = None
        attempted.append(url)
        code, ctype, body = fixtures[url]
        return url, code, ctype, body

    monkeypatch.setattr(public_site_crawl._SiteReader, "get", get)
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        prop = Property(name="Harbor Grove Inn", domain=SITE)
        db.add(prop)
        db.commit()
        scoped = run_website_audit(db, prop, authorized_website=SITE,
                                   authorized_seed_urls=(SITE + "/private", "https://elsewhere.example/"),
                                   max_pages=8, sample_pages=8)
        assert scoped.status == "completed"
        assert attempted.index(SITE + "/stay/") < attempted.index(SITE + "/sitemap.xml")
        assert SITE + "/stay/accessible" in attempted
        assert SITE + "/private" not in attempted and not any("elsewhere" in url for url in attempted)
        assert scoped.unique_content_count == 4
        result = build_discovery_evidence(
            {"identity": {"name": "Harbor Grove Inn", "website": SITE,
                          "industry": "inn", "location": "Port Hollis, ME"}},
            scoped.pages, crawl_note=scoped.error_message,
        )
        assert result["identity"]["status"] == "VERIFIED"
        assert {page["url"] for page in result["pages"]} == {
            SITE + "/", SITE + "/stay", SITE + "/stay/accessible", SITE + "/policies",
        }
        home = next(page for page in result["pages"] if page["url"] == SITE + "/")
        assert "entrance banner" not in home["text"] and "Footer Legal" not in home["text"]
        assert "Cookies are used" not in home["text"] and "207-555-0101" not in home["text"]
        assert "contact@example.com" not in home["text"] and "Historic lodging" in home["text"]
        assert home["business_facts"][0]["features"] == ["On-site parking"]
        assert len(home["content_sha256"]) == 64 and home["captured_at"]
        assert home["sections"][0]["evidence_id"] == home["id"]
        assert all(q["intent"] != "comparison" and "Harbor Grove" not in q["text"] for q in result["queries"])
        shell = next(page for page in scoped.pages if page.url == SITE + "/details")
        assert shell.evidence_json["discovery_policy"] == DISCOVERY_POLICY
        assert shell.evidence_json["extraction_status"] == "INSUFFICIENT_MAIN_CONTENT"
        assert not shell.content_sha256
