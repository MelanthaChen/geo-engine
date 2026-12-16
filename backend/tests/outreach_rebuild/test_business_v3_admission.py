from copy import deepcopy

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.integration.durable_outreach import (
    get_job, metadata, submit, submit_business, submit_versioned, update,
)


def profile(invitation="inv-a"):
    site = "https://harbor.example/"
    recipient = "owner@harbor.example"
    return {
        "profile_id": "candidate-" + invitation, "profile_version": invitation,
        "profile_type": "business_company", "invitation_id": invitation,
        "invitation_recipient": recipient, "report_version": "business-v3",
        "identity": {"name": "Harbor Hotel", "website": site},
        "consent": {
            "status": "VERIFIED", "consent_id": "consent-" + invitation, "version": "v1",
            "research_scope": "public_website_analysis", "submission_id": "response-" + invitation,
            "scope_website": site, "research_interest": "YES", "research_authorization": "YES",
            "representative_email": recipient,
            "verified_identity": {"provider": "GOOGLE_FORMS_VERIFIED", "email": recipient, "response_id": "r1"},
        },
    }


@pytest.fixture
def db(monkeypatch):
    monkeypatch.setenv("GEO_OUTREACH_RESEARCH_ENABLED", "true")
    monkeypatch.setenv("GEO_OUTREACH_BUSINESS_DAILY_RUNS", "1")
    monkeypatch.delenv("GEO_OUTREACH_VISIBILITY_JOB_KEY", raising=False)
    engine = create_engine("sqlite:///:memory:")
    metadata.create_all(engine)
    with Session(engine) as session:
        yield session


def test_future_invitation_is_the_only_routine_job_and_replay_does_not_use_slot(db):
    key = "outreach-v2:inv-a:business-v3"
    body = profile()
    job = submit_business(db, key, body)
    assert job["job_id"] == key and job["status"] == "QUEUED"
    assert get_job(db, "outreach-v2:inv-a") is None
    assert submit_business(db, key, body) == job
    spoofed = deepcopy(body)
    spoofed["official_domain"] = "https://other.example"
    with pytest.raises(ValueError, match="exact public HTTPS"):
        submit_business(db, key, spoofed)
    with pytest.raises(ValueError, match="daily"):
        submit_business(db, "outreach-v2:inv-b:business-v3", profile("inv-b"))


def test_controlled_version_reuses_legacy_checkpoint_without_mutating_it(db):
    body = profile()
    legacy = dict(body)
    del legacy["report_version"]
    original = "outreach-v2:inv-a"
    submit(db, original, legacy)
    update(db, original, property_id=71, status="COMPLETED")
    prior = get_job(db, original)
    key = original + ":business-v3"
    with pytest.raises(ValueError, match="explicitly versioned"):
        submit_business(db, key, body)
    selector = dict(report_version="business-v3", invitation_id=body["invitation_id"],
                    submission_id=body["consent"]["submission_id"], profile_id=body["profile_id"],
                    website=body["identity"]["website"])
    job = submit_versioned(db, key, selector)
    assert job["job_id"] == key and job["status"] == "QUEUED"
    assert get_job(db, original) == prior
    assert submit_versioned(db, key, selector) == job
    with pytest.raises(ValueError, match="does not match"):
        submit_versioned(db, key, {**selector, "submission_id":"irrelevant"})


def test_experiment_revision_only_adopts_same_completed_v3(db, monkeypatch):
    monkeypatch.setenv("GEO_OUTREACH_BUSINESS_DAILY_RUNS", "3")
    original_key = "outreach-v2:inv-a"
    old_key = original_key + ":business-v3"
    new_key = original_key + ":business-v3-experiment-v1"
    body = profile()
    selector = dict(report_version="business-v3-experiment-v1", invitation_id=body["invitation_id"],
                    submission_id=body["consent"]["submission_id"], profile_id=body["profile_id"],
                    website=body["identity"]["website"])
    with pytest.raises(ValueError, match="completed original"):
        submit_versioned(db, new_key, selector)

    submit_business(db, old_key, body)
    with pytest.raises(ValueError, match="completed original"):
        submit_versioned(db, new_key, selector)
    update(db, old_key, property_id=71, audit_id=9, status="COMPLETED")
    before = get_job(db, old_key)
    with pytest.raises(ValueError, match="explicitly versioned"):
        submit_business(db, new_key, {**body, "report_version": selector["report_version"]})
    with pytest.raises(ValueError, match="does not match"):
        submit_versioned(db, new_key, {**selector, "submission_id": "unbound"})
    accepted = submit_versioned(db, new_key, selector)
    assert accepted["status"] == "QUEUED"
    assert submit_versioned(db, new_key, selector) == accepted
    assert get_job(db, old_key) == before

    future = {**profile("inv-next"), "report_version": selector["report_version"]}
    future_job = submit_business(db, "outreach-v2:inv-next:business-v3-experiment-v1", future)
    assert future_job["status"] == "QUEUED"
    assert get_job(db, "outreach-v2:inv-next:business-v3") is None


def test_v2_controlled_experiment_requires_exact_completed_v1(db, monkeypatch):
    monkeypatch.setenv("GEO_OUTREACH_BUSINESS_DAILY_RUNS", "3")
    base = "outreach-v2:inv-follow"
    current = profile("inv-follow")
    pilot = base + ":business-v3-experiment-v1"
    follow = base + ":business-v3-experiment-v2"
    selector = dict(report_version="business-v3-experiment-v2", invitation_id=current["invitation_id"],
                    submission_id=current["consent"]["submission_id"], profile_id=current["profile_id"],
                    website=current["identity"]["website"])
    with pytest.raises(ValueError, match="completed original"):
        submit_versioned(db, follow, selector)
    submit_business(db, pilot, {**current, "report_version": "business-v3-experiment-v1"})
    update(db, pilot, property_id=9, audit_id=12, status="COMPLETED")
    before = get_job(db, pilot)
    assert submit_versioned(db, follow, selector)["status"] == "QUEUED"
    assert get_job(db, pilot) == before


def test_same_invitation_revision_does_not_consume_another_admission(db):
    original = profile()
    pilot = "outreach-v2:inv-a:business-v3-experiment-v1"
    follow = "outreach-v2:inv-a:business-v3-experiment-v2"
    versioned = {**original, "report_version": "business-v3-experiment-v1"}
    submit_business(db, pilot, versioned)
    update(db, pilot, property_id=9, audit_id=12, status="COMPLETED")
    binding = {"report_version": "business-v3-experiment-v2", "invitation_id": original["invitation_id"],
               "profile_id": original["profile_id"], "website": original["identity"]["website"],
               "submission_id": original["consent"]["submission_id"]}
    assert submit_versioned(db, follow, binding)["status"] == "QUEUED"
    with pytest.raises(ValueError, match="daily"):
        submit_business(db, "outreach-v2:inv-new:business-v3", profile("inv-new"))
