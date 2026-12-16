from copy import deepcopy
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.integration import durable_outreach
from app.integration.discovery_evidence import build_discovery_evidence, business_facts, prioritize_paths
from app.integration.durable_outreach import get_job, job_table, metadata, submit, submit_versioned, update
from app.services.website_audit import public_site_crawl


def page(page_id, url, title, text, *, metadata=(), canonical=None):
    return SimpleNamespace(
        id=page_id, url=url, page_title=title, status_code=200, is_duplicate=False,
        canonical_url=canonical, content_sha256=str(page_id) * 64,
        evidence_json={
            "headings": {"h1": [title]},
            "content": {"body_text": text},
            "structured_data": {"public_business_facts": business_facts(list(metadata))},
        },
    )


def inn():
    site = "https://harbor.example"
    profile = {"identity": {"name": "Pilot Harbor House", "website": site, "location": "Port Hollis, ME", "industry": "inn"}}
    record = {"@type": "BedAndBreakfast", "name": "Pilot Harbor House", "url": site,
              "address": {"streetAddress": "8 Cedar Road", "addressLocality": "Port Hollis", "addressRegion": "Maine"}}
    pages = [
        page(1, site + "/", "Pilot Harbor House", "A historic inn in Port Hollis, Maine.", metadata=[record]),
        page(2, site + "/rooms", "Guest rooms", "Rooms and suites. Breakfast included."),
        page(3, site + "/visit", "Plan your stay", "A romantic getaway. Guest parking."),
        page(4, "https://different.example/", "Pilot Harbor House", "A competitor's pool, not the target."),
        page(5, site + "/other", "Other hotel",
             "Pets welcome.", canonical="https://outside.example/other"),
        page(6, site + "/entity", "Different House", "Pets welcome.", metadata=[
            {"@type": "Hotel", "name": "Different House", "url": site + "/entity"}]),
    ]
    return profile, pages


def test_identity_queries_and_relevant_pages_are_first_party_and_unbranded():
    profile, pages = inn()
    result = build_discovery_evidence(profile, pages)
    assert result["identity"]["status"] == "VERIFIED"
    assert result["identity"]["address"] == "8 Cedar Road, Port Hollis, Maine"
    retained = {item["id"] for item in result["pages"]}
    assert retained == {"website-page:1", "website-page:2", "website-page:3"}
    assert {item["intent"] for item in result["queries"]} >= {"local discovery", "breakfast", "historic stays", "weekend stays"}
    assert all(set(item["evidence_ids"]) <= retained for item in result["queries"])
    assert all("Port Hollis" in item["text"] and "Pilot Harbor House" not in item["text"]
               and "pet" not in item["text"].lower() for item in result["queries"])


def test_conflicting_location_is_not_resolved_by_a_similar_name_elsewhere():
    profile, pages = inn()
    profile["identity"]["location"] = "Different Town, ME"
    result = build_discovery_evidence(profile, pages)
    assert result["identity"]["status"] == "NEEDS_REVIEW" and result["queries"] == []
    assert any("conflicts" in note for note in result["limitations"])
    result = build_discovery_evidence(profile, pages[3:])
    assert result["identity"]["evidence_ids"] == [] and result["pages"] == []


def test_non_hospitality_queries_follow_supported_service_not_name():
    profile = {"identity": {"name": "Meridian Garage Works", "website": "https://garage.example",
                             "location": "Milesport, Idaho", "industry": "auto repair"}}
    result = build_discovery_evidence(profile, [
        page(1, "https://garage.example/", "Meridian Garage Works", "Auto repair in Milesport, Idaho."),
        page(2, "https://garage.example/brakes", "Brake repair", "Brake service. Call for availability."),
    ])
    assert result["identity"]["status"] == "VERIFIED"
    assert any("service brakes" in query["text"] for query in result["queries"])
    assert all("Meridian Garage" not in query["text"] for query in result["queries"])


def test_less_common_industry_uses_page_specific_discovery_intents():
    profile = {"identity": {"name": "Test Bench Labs", "website": "https://calibration.example",
                             "location": "Milesport, Idaho", "industry": "tool calibration"}}
    pages = [
        page(1, "https://calibration.example/", "Test Bench Labs | Tool calibration",
             "Tool calibration in Milesport, Idaho."),
        page(2, "https://calibration.example/price-list", "Price list",
             "Price list and service options."),
        page(3, "https://calibration.example/schedule", "Schedule service",
             "Schedule online to request an available appointment."),
    ]
    result = build_discovery_evidence(profile, pages)
    questions = {item["intent"]: item for item in result["queries"]}
    assert {"pricing", "booking", "local discovery"} <= set(questions)
    assert "website-page:2" in questions["pricing"]["evidence_ids"]
    assert "website-page:3" in questions["booking"]["evidence_ids"]
    assert all("Test Bench Labs" not in item["text"] for item in questions.values())


def test_crawl_does_not_request_robots_disallowed_or_other_scope(monkeypatch):
    base = "https://hotel.example"
    seen = []
    fixtures = {
        base + "/robots.txt": (200, "text/plain", b"User-agent: *\nDisallow: /place/private*\n", {}),
        base + "/sitemap.xml": (404, "text/plain", b"", {}),
        base + "/place": (200, "text/html", b'''
            <a href="/place/private-room">Private</a><a href="/outside">No</a>
            <a href="/place/rooms">Guest rooms</a><a href="/place/faq">FAQ</a>
            <a href="/place/directions">Directions</a><a href="https://other.example/">Other domain</a>
        ''', {}),
        base + "/place/rooms": (301, "text/plain", b"", {"location": "/outside"}),
        base + "/place/faq": (200, "text/html", b"<h1>Questions</h1>", {}),
        base + "/place/directions": (200, "text/html", b"<h1>Directions</h1>", {}),
    }

    class Response:
        def __init__(self, url):
            self.status, ctype, self.content, headers = fixtures[url]
            self.headers = {"content-type": ctype, **headers}

        def close(self):
            pass

        def stream(self, amt=None, decode_content=None):
            yield self.content

    class Pool:
        def __init__(self, ip, **options):
            assert ip == "93.184.216.34"
            assert options["assert_hostname"] == options["server_hostname"] == "hotel.example"
            self.host = options["server_hostname"]

        def urlopen(self, method, path, **options):
            assert method == "GET" and options["redirect"] is False and options["retries"] is False
            assert options["headers"]["Host"] == self.host
            assert "Authorization" not in options["headers"] and "Cookie" not in options["headers"]
            url = "https://" + self.host + path
            seen.append(url)
            return Response(url)

        def close(self):
            pass

    monkeypatch.setattr(public_site_crawl, "_approved_addresses", lambda _: ("93.184.216.34",))
    monkeypatch.setattr(public_site_crawl, "sleep", lambda _: None)
    monkeypatch.setattr(public_site_crawl.urllib3, "HTTPSConnectionPool", Pool)
    result = public_site_crawl.crawl_scoped_website(base + "/place")
    assert {response.url for response in result.responses} == {
        base + "/place", base + "/place/faq", base + "/place/directions",
    }
    assert len(seen) == 6
    assert prioritize_paths([base + "/place/account", base + "/place/rooms"]) == [base + "/place/rooms"]


def test_unavailable_robots_fails_closed(monkeypatch):
    seen = []

    def get(self, url, **_):
        seen.append(url)
        return url, 403, "text/html", ""

    monkeypatch.setattr(public_site_crawl._SiteReader, "get", get)
    result = public_site_crawl.crawl_scoped_website("https://example.com/owner")
    assert seen == ["https://example.com/robots.txt"] and result.responses == []


def test_versioned_admission_preserves_immutable_completed_original(monkeypatch):
    site = "https://owner.example"
    original = "outreach-v2:inv-original"
    key = original + ":business-v2"
    profile = {
        "profile_id": "test-profile", "profile_version": "inv-original",
        "invitation_id": "inv-original", "invitation_recipient": "owner@owner.example",
        "identity": {"name": "Fixture Works", "website": site},
        "consent": {
            "status": "VERIFIED", "consent_id": "c1", "submission_id": "s1", "version": "v1",
            "research_scope": "Read-only public website research", "scope_website": site,
            "research_authorization": "YES", "research_interest": "YES", "representative_email": "owner@owner.example",
            "verified_identity": {"provider": "GOOGLE_FORMS_VERIFIED", "email": "owner@owner.example", "response_id": "r1"},
        },
    }
    requested = {**profile, "report_version": "business-v2"}
    engine = create_engine("sqlite://")
    metadata.create_all(engine)
    with Session(engine) as db:
        submit(db, original, profile)
        update(db, original, status="COMPLETED", property_id=42, result='{"historic":true}')
        monkeypatch.setenv("GEO_OUTREACH_RESEARCH_ENABLED", "true")
        monkeypatch.setenv("GEO_OUTREACH_RESEARCH_JOB_ALLOWLIST", "*")
        with pytest.raises(ValueError, match="exact key"):
            submit(db, key, requested)
        monkeypatch.setenv("GEO_OUTREACH_VISIBILITY_JOB_KEY", key)
        monkeypatch.setattr(durable_outreach, "_has_versioned_measurement_provider", lambda: False)
        with pytest.raises(ValueError, match="No authorized visibility provider"):
            submit(db, key, requested)
        monkeypatch.setattr(durable_outreach, "_has_versioned_measurement_provider", lambda: True)
        with pytest.raises(ValueError, match="exact invitation"):
            submit(db, original, requested)
        changed = deepcopy(requested)
        changed["consent"]["submission_id"] = "another-submission"
        with pytest.raises(ValueError, match="immutable profile"):
            submit(db, key, changed)
        binding = {"invitation_id": "inv-original", "submission_id": "s1", "profile_id": "test-profile",
                   "website": site, "report_version": "business-v2"}
        for field in ("submission_id", "profile_id", "website"):
            with pytest.raises(ValueError, match="original invitation, consent, and website"):
                submit_versioned(db, key, {**binding, field: "mismatched-value"})
        with pytest.raises(ValueError, match="exact invitation"):
            submit_versioned(db, key, {**binding, "invitation_id": "inv-another"})
        with pytest.raises(ValueError, match="exact invitation, submission"):
            submit_versioned(db, key, {**binding, "consent": {"status": "VERIFIED"}})
        state = submit_versioned(db, key, binding)
        assert state["status"] == "QUEUED" and state["job_id"] == key
        assert submit_versioned(db, key, binding) == state
        assert submit(db, key, requested) == state
        assert get_job(db, original)["result"] == {"historic": True}
        assert len(db.execute(select(job_table)).all()) == 2
        monkeypatch.setenv("GEO_OUTREACH_VISIBILITY_JOB_KEY", "*")
        with pytest.raises(ValueError, match="not configured"):
            submit_versioned(db, key, binding)
