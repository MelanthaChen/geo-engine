"""Authenticated property handoff and owner-consented GEO research integration."""

from copy import deepcopy
import hmac
import os

from fastapi import APIRouter, Header, HTTPException, Query
from app.core.database import SessionLocal
from app.integration.adapter import GeoResearchIntegrationAdapter
from app.integration.research_pipeline import ResearchPipelineBlocked, run_owner_research_pipeline
from app.ge.search_provider import SearchProviderError
from app.experiment.new_website_validation import NewWebsiteValidationError
from app.core.config import settings
from app.models.experiment import Experiment
from app.integration.experiment_provenance import build_experiment_provenance

router = APIRouter(prefix="/api/v1/integration", tags=["Integration"])


def _enrich_result_sources(record: dict, db) -> dict:
    """Verify exported experiment provenance against immutable GEO Engine rows."""
    result = deepcopy(record)
    provenance = result.get("experiment_provenance")
    baseline_provenance = (result.get("baseline") or {}).get("experiment_provenance")
    if provenance and baseline_provenance and provenance != baseline_provenance:
        raise HTTPException(status_code=409, detail="top-level and baseline experiment provenance conflict")
    provenance = provenance or baseline_provenance
    identity = (provenance or {}).get("experiment_identity") or {}
    if not identity.get("experiment_uid"):
        result["provenance_validation"] = {
            "status": "QUARANTINED",
            "reasons": ["legacy numeric experiment IDs are database-local and no UUID provenance was supplied"],
        }
        return _sanitize_unverified_report_evidence(result)
    if (identity.get("deployment_environment") != settings.GEO_ENGINE_DEPLOYMENT_ENVIRONMENT or
            identity.get("database_identity") != settings.GEO_ENGINE_DATABASE_ID):
        raise HTTPException(status_code=409, detail="experiment provenance belongs to a different Engine environment or database")
    experiment = db.query(Experiment).filter(Experiment.experiment_uid == identity["experiment_uid"]).one_or_none()
    if experiment is None or experiment.id != identity.get("experiment_id"):
        raise HTTPException(status_code=409, detail="experiment UUID/numeric ID is not present as a matching record in this Engine database")
    summary = result.get("experiment_summary") or {}
    if summary.get("experiment_id") != experiment.id or summary.get("experiment_uid") != experiment.experiment_uid:
        raise HTTPException(status_code=409, detail="experiment summary disagrees with the verified identity")
    if summary.get("provider") != experiment.provider or summary.get("model") != experiment.llm_model:
        raise HTTPException(status_code=409, detail="experiment summary provider/model conflicts with persisted runs")
    capture_hashes = ((provenance.get("source_artifact_hashes") or {}).get("website_captures") or [])
    try:
        actual = build_experiment_provenance(experiment, website_capture_hashes=capture_hashes)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=f"persisted experiment provenance is incomplete: {exc}") from exc
    if actual != provenance:
        raise HTTPException(status_code=409, detail="export provenance conflicts with persisted queries, documents, prompts, responses, or evaluations")
    if summary.get("query_set_sha256") != actual["query_set"]["sha256"]:
        raise HTTPException(status_code=409, detail="experiment summary query set conflicts with persisted query set")
    baseline = result.get("baseline") or {}
    if baseline.get("provider") != actual["provider"] or baseline.get("model") != actual["model"]:
        raise HTTPException(status_code=409, detail="baseline provider/model conflicts with archived runs")
    exported_runs = baseline.get("results")
    if not isinstance(exported_runs, list) or len(exported_runs) != len(actual["runs"]):
        raise HTTPException(status_code=409, detail="baseline response archive is missing or incomplete")
    actual_runs = {row["run_id"]: row for row in actual["runs"]}
    for row in exported_runs:
        persisted = actual_runs.get(row.get("run_id"))
        if not persisted or any(row.get(key) != persisted[key] for key in (
                "response_sha256", "prompt_sha256", "metrics", "provider", "model")):
            raise HTTPException(status_code=409, detail="baseline response provenance conflicts with archived runs")
    result["provenance_validation"] = {"status": "VERIFIED", "experiment_uid": experiment.experiment_uid}
    return _sanitize_unverified_report_evidence(result)


def _sanitize_unverified_report_evidence(result: dict) -> dict:
    """Keep legacy content visible as observations, not verified edit evidence."""
    for recommendation in result.get("recommendations", []) or []:
        recommendation.setdefault("audit_observation", recommendation.get("original_quote"))
        recommendation.setdefault("candidate_revision", recommendation.get("proposed_revision"))
        recommendation["original_quote"] = None
        recommendation["proposed_revision"] = None
        recommendation["implementation_status"] = "VERIFICATION_NEEDED"
        recommendation.setdefault("supporting_evidence_ids", [])
        if any(isinstance(ref, str) and ref.startswith("experiment:") for ref in recommendation["supporting_evidence_ids"]):
            recommendation["unverified_legacy_supporting_evidence_ids"] = recommendation["supporting_evidence_ids"]
            recommendation["supporting_evidence_ids"] = [ref for ref in recommendation["supporting_evidence_ids"] if isinstance(ref, str) and ref.startswith("audit:")]
    for page in result.get("observed_pages", []) or []:
        if page.get("exact_quotes"):
            page["unverified_legacy_quotes"] = page["exact_quotes"]
            page["exact_quotes"] = []
            page["quotation_status"] = "Legacy export did not bind quotations to captured elements"
    verified = (result.get("provenance_validation") or {}).get("status") == "VERIFIED"
    result["metric_provenance"] = {
        "baseline": ("Hash-verified archived per-run prompts, responses, documents, and evaluator results; internal evaluation"
                     if verified else "Legacy baseline is unverified and retained for reference only"),
        "baseline_reference": "Historical serialized reference, preserved unchanged",
        "comparison_status": "Conflicts are quarantined; no value is silently selected",
    }
    return result

OWNER_RESEARCH_TARGETS = {
    "geoairesume-owner-test-v1": {
        "hostname": "geo-ai-resume.vercel.app",
        "property_id": 2,
        "audit_id": 7,
        "opportunity_id": 3,
    },
    "whisker-haven-owner-demo-20261023-v1": {
        "hostname": "whisker-haven-demo.vercel.app",
        "property_id": 3,
        "audit_id": 6,
        "opportunity_id": 1,
    },
}


def _authorized(authorization: str | None, handoff_token: str | None = None) -> bool:
    expected = os.environ.get("GEO_ENGINE_HANDOFF_TOKEN", "")
    # Authorization is canonical. The explicit integration header is a narrow
    # compatibility path for managed proxies that strip Authorization; it is
    # never a separate credential and is checked against the same secret.
    supplied = authorization or handoff_token or ""
    if supplied.lower().startswith("bearer "):
        supplied = supplied[7:].strip()
    return bool(expected) and hmac.compare_digest(supplied, expected)


@router.get("/health")
async def integration_health():
    return {"status": "ready", "scope": "property_registration_only"}


@router.post("/profile-import")
async def import_profile(
    profile: dict,
    authorization: str | None = Header(default=None),
    handoff_token: str | None = Header(default=None, alias="X-GEO-Engine-Handoff-Token"),
):
    if not _authorized(authorization, handoff_token):
        raise HTTPException(status_code=401, detail="authenticated handoff token required")
    store_root = os.environ.get("GEO_ENGINE_INTEGRATION_STORE", ".integration-data")
    with SessionLocal() as db:
        return GeoResearchIntegrationAdapter(db, store_root).import_profile(profile)


@router.get("/research-results/{source_profile_id}")
async def get_research_result(
    source_profile_id: str,
    source_profile_version: str | None = Query(default=None),
    authorization: str | None = Header(default=None),
    handoff_token: str | None = Header(default=None, alias="X-GEO-Engine-Handoff-Token"),
):
    """Return the latest persisted result envelope for Outreach retrieval."""
    if not _authorized(authorization, handoff_token):
        raise HTTPException(status_code=401, detail="authenticated result access required")
    store_root = os.environ.get("GEO_ENGINE_INTEGRATION_STORE", ".integration-data")
    with SessionLocal() as db:
        records = GeoResearchIntegrationAdapter(db, store_root).store.records("research_result_export")
    matches = [
        record for record in records
        if record.get("source_profile_id") == source_profile_id
        and (source_profile_version is None or record.get("source_profile_version") == source_profile_version)
    ]
    if not matches:
        raise HTTPException(status_code=404, detail="research result not found")
    with SessionLocal() as db:
        return _enrich_result_sources(matches[-1], db)


@router.post("/research-run")
async def run_controlled_research(
    profile: dict,
    authorization: str | None = Header(default=None),
    handoff_token: str | None = Header(default=None, alias="X-GEO-Engine-Handoff-Token"),
):
    """Run live GEO research for one of the exact handed-off owner fixtures."""
    if not _authorized(authorization, handoff_token):
        raise HTTPException(status_code=401, detail="authenticated research token required")
    if profile.get("profile_type") != "owner_controlled_test" or profile.get("controlled_fixture") is True:
        raise HTTPException(status_code=403, detail="an owner-controlled profile without fixture mode is required")
    if str(os.environ.get("APP_ENV", "")).lower() not in {"test", "staging", "development"}:
        raise HTTPException(status_code=403, detail="owner research execution is not enabled in production")
    target = OWNER_RESEARCH_TARGETS.get(str(profile.get("profile_id") or ""))
    identity = profile.get("identity") or {}
    from urllib.parse import urlparse
    hostname = (urlparse(str(identity.get("website") or "")).hostname or "").lower()
    if not target or hostname != target["hostname"]:
        raise HTTPException(status_code=403, detail="profile is outside the owner-research allowlist")
    if int(profile.get("property_id") or 0) != target["property_id"]:
        raise HTTPException(status_code=403, detail="handed-off GEO property does not match the owner-research allowlist")
    if int(profile.get("audit_id") or 0) != target["audit_id"] or int(profile.get("opportunity_id") or 0) != target["opportunity_id"]:
        raise HTTPException(status_code=403, detail="Audit and Opportunity must match the verified owner fixture records")
    if str((profile.get("consent") or {}).get("status") or "").upper() != "VERIFIED":
        raise HTTPException(status_code=403, detail="verified owner consent is required")
    store_root = os.environ.get("GEO_ENGINE_INTEGRATION_STORE", ".integration-data")
    try:
        with SessionLocal() as db:
            return run_owner_research_pipeline(
                db,
                profile=profile,
                store_root=store_root,
                audit_id=target["audit_id"],
                opportunity_id=target["opportunity_id"],
            )
    except ResearchPipelineBlocked as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except (NewWebsiteValidationError, SearchProviderError) as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
