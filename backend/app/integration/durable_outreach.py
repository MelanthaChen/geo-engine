"""Durable service-to-service jobs composing the existing GEO research pipeline."""
from __future__ import annotations
import hashlib,json,os,re
from datetime import datetime,timezone,timedelta
from urllib.parse import urlparse
from sqlalchemy import MetaData,Table,Column,String,Text,Integer,or_,select,text

from app.integration.business_versions import (
    BUSINESS_VERSIONS, EXPERIMENT_BUSINESS_VERSION, EXPERIMENT_BUSINESS_VERSIONS,
    EXPERIMENT_PILOT_VERSION, EXPERIMENT_REPAIR_VERSION, EXPERIMENT_REFINEMENT_VERSION, EXPERIMENT_DEPTH_VERSION, EXPERIMENT_DEPTH_RETRY_VERSION,
    EXPERIMENT_DEPTH_LOCKED_VERSION, EXPERIMENT_DEPTH_FINAL_VERSION, EXPERIMENT_GROUNDED_RETRY_VERSION, LEGACY_BUSINESS_VERSION,
    ROUTINE_BUSINESS_VERSION, REVIEWED_STUDY_ORDER, allowed_reviewed_sources, business_checkpoint_predecessor,
)
from app.integration.discovery_evidence import build_discovery_evidence

QUALITY_VERSION = "business-v2"  # Keep historical version keys stable.
BUSINESS_V3 = LEGACY_BUSINESS_VERSION
BUSINESS_ADMISSION_LOCK = 1967223403

metadata=MetaData()
job_table=Table('outreach_research_jobs',metadata,
    Column('id',String,primary_key=True),Column('request_hash',String,nullable=False),Column('profile',Text,nullable=False),
    Column('status',String,nullable=False),Column('property_id',Integer),Column('audit_id',Integer),Column('opportunity_id',Integer),
    Column('experiment_id',Integer),Column('result',Text),Column('error',Text),Column('created_at',String),Column('updated_at',String))
record_table=Table('outreach_research_records',metadata,Column('id',String,primary_key=True),Column('kind',String,index=True),
    Column('profile_id',String,index=True),Column('profile_version',String),Column('payload',Text,nullable=False))

def encoded(x):return json.dumps(x,sort_keys=True,ensure_ascii=False,separators=(',',':'))
def now():return datetime.now(timezone.utc).isoformat()

def insert_once(db,table,values):
    if db.bind.dialect.name=='postgresql':
        from sqlalchemy.dialects.postgresql import insert
    else:
        from sqlalchemy.dialects.sqlite import insert
    db.execute(insert(table).values(**values).on_conflict_do_nothing(index_elements=['id']))
    db.commit()

class DurableStore:
    def __init__(self,db):self.db=db
    def append(self,kind,record):
        insert_once(self.db,record_table,dict(id=record['record_id'],kind=kind,profile_id=record.get('source_profile_id'),profile_version=record.get('source_profile_version'),payload=encoded(record)))
    def records(self,kind):
        return [json.loads(r[0]) for r in self.db.execute(select(record_table.c.payload).where(record_table.c.kind==kind))]
    def get_record(self,record_id):
        raw=self.db.scalar(select(record_table.c.payload).where(record_table.c.id==record_id))
        return json.loads(raw) if raw else None
    def records_for_profile(self,kind,profile_id,profile_version=None):
        query=select(record_table.c.payload).where(record_table.c.kind==kind,record_table.c.profile_id==profile_id)
        if profile_version is not None:
            query=query.where(record_table.c.profile_version==profile_version)
        return [json.loads(row[0]) for row in self.db.execute(query.order_by(record_table.c.id))]
    def records_for_job(self,kind,job_key):
        prefixes={
            'outreach_provider_budget':f'outreach-budget:{job_key}:',
            'outreach_model_response':f'outreach-response:{job_key}:',
            'outreach_model_response_validation':f'outreach-response:{job_key}:',
        }
        prefix=prefixes.get(kind)
        if prefix is None:
            raise ValueError(f'Job-scoped lookup is not defined for record kind: {kind}')
        query=select(record_table.c.payload).where(record_table.c.kind==kind,
            record_table.c.id.startswith(prefix,autoescape=True))
        return [json.loads(row[0]) for row in self.db.execute(query.order_by(record_table.c.id))]
    def find_profile(self,ident,version):
        raw=self.db.scalar(select(record_table.c.payload).where(record_table.c.kind=='profile_import',record_table.c.profile_id==ident,record_table.c.profile_version==version))
        return json.loads(raw) if raw else None

    def save_retrieval_checkpoint(self, *, job_key, profile, audit_id, opportunity_id,
                                  query, retrieval_provider, retrieved_at, documents, sequence=1):
        """Persist the complete provider response before downstream validation."""
        identity = profile.get('identity') or {}
        payload = {
            'checkpoint_version': 1,
            'record_id': 'retrieval-checkpoint:' + hashlib.sha256(job_key.encode()).hexdigest() + ':' + str(int(sequence)),
            'sequence': int(sequence),
            'job_key': job_key,
            'profile_id': profile.get('profile_id'),
            'profile_version': profile.get('profile_version'),
            'website': identity.get('website'),
            'audit_id': int(audit_id),
            'opportunity_id': int(opportunity_id),
            'query': query,
            'query_sha256': hashlib.sha256(query.encode()).hexdigest(),
            'retrieval_provider': retrieval_provider,
            'retrieved_at': retrieved_at.isoformat() if hasattr(retrieved_at, 'isoformat') else str(retrieved_at),
            'documents': [],
        }
        for item in documents:
            content = str(item.plain_text or '')
            payload['documents'].append({
                'rank': int(item.rank), 'title': str(item.title or ''), 'url': str(item.url or ''),
                'plain_text': content, 'snippet': item.snippet,
                'retrieval_provider': item.retrieval_provider or retrieval_provider,
                'retrieved_at': item.retrieved_at.isoformat() if item.retrieved_at else payload['retrieved_at'],
                'content_sha256': hashlib.sha256(content.encode()).hexdigest(),
                'provider_metadata': item.provider_metadata or {},
            })
        payload['checkpoint_sha256'] = hashlib.sha256(encoded(payload).encode()).hexdigest()
        existing = self.get_record(payload['record_id'])
        if existing:
            if existing != payload:
                raise ValueError('A different retrieval checkpoint is already bound to this job')
            return existing
        self.append('outreach_retrieval_checkpoint', payload)
        saved = self.get_record(payload['record_id'])
        if saved != payload:
            raise ValueError('A conflicting retrieval checkpoint was concurrently persisted for this job')
        return saved

    def get_retrieval_checkpoint(self, job_key):
        prefix='retrieval-checkpoint:' + hashlib.sha256(job_key.encode()).hexdigest() + ':'
        matches=[json.loads(row[0]) for row in self.db.execute(select(record_table.c.payload).where(
            record_table.c.kind=='outreach_retrieval_checkpoint',
            record_table.c.id.startswith(prefix,autoescape=True)).order_by(record_table.c.id))]
        by_sequence = {}
        for item in matches:
            sequence = int(item.get('sequence') or 1)
            if sequence in by_sequence:
                raise ValueError('Multiple retrieval checkpoints exist for the same job and search sequence')
            by_sequence[sequence] = item
        return by_sequence[max(by_sequence)] if by_sequence else None

def public(row):
    return {'job_id':row['id'],'status':row['status'],'property_id':row['property_id'],'audit_id':row['audit_id'],
            'opportunity_ids':[row['opportunity_id']] if row['opportunity_id'] else [],'experiment_id':row['experiment_id'],
            'result':json.loads(row['result']) if row['result'] else None,'error':row['error'],'created_at':row['created_at'],'updated_at':row['updated_at']}

def invitation_form_identity_match(profile: dict[str, Any], consent: dict[str, Any]) -> bool:
    """Validate Outreach's audited invitation/form match without asserting mailbox ownership."""
    identity = profile.get("identity") or {}
    evidence = consent.get("invitation_form_match") or {}
    if not isinstance(evidence, dict):
        return False
    website = str(identity.get("website") or "").strip().rstrip("/")
    recipient = str(profile.get("invitation_recipient") or "").strip().casefold()
    email = str(evidence.get("submitted_business_email") or "").strip().casefold()
    email_domain = email.rsplit("@", 1)[-1] if "@" in email else ""
    site_host = (urlparse(website).hostname or "").casefold().removeprefix("www.")
    recipient_match = bool(email and email == recipient)
    domain_match = bool(site_host and email_domain and
                        (email_domain == site_host or email_domain.endswith("." + site_host)))
    expected_email_match = "EXACT_INVITATION_RECIPIENT" if recipient_match else "SAME_COMPANY_DOMAIN" if domain_match else ""
    return bool(
        evidence.get("provider") == "INVITATION_AND_FORM_CONSENT_MATCH"
        and evidence.get("invitation_reference") == consent.get("invitation_reference")
        and str(evidence.get("invitation_recipient") or "").strip().casefold() == recipient
        and str(evidence.get("website") or "").strip().rstrip("/") == website
        and email == str(consent.get("representative_email") or "").strip().casefold()
        and evidence.get("email_match") == expected_email_match
        and bool(str(evidence.get("respondent_name") or "").strip())
        and bool(str(evidence.get("respondent_role") or "").strip())
        and evidence.get("authority_basis") in {"explicit_form_declaration", "self_declared_owner_role"}
        and evidence.get("research_authorization") == "YES"
        and evidence.get("mailbox_ownership_verified") is False
        and evidence.get("google_identity_verified") is False
    )

def authorized_single_job(key, profile, enabled, allowed_key):
    """Fail closed for one explicitly configured, independently consented job."""
    identity = profile.get('identity') or {}
    consent = profile.get('consent') or {}
    verified = consent.get('verified_identity') or {}
    binding = consent.get('owner_identity_binding') or {}
    respondent = str(verified.get('email') or '').strip().lower()
    website = str(identity.get('website') or '').rstrip('/')
    scoped_website = str(consent.get('scope_website') or '').rstrip('/')
    invitation_recipient = str(profile.get('invitation_recipient') or binding.get('invitation_recipient') or '').strip().lower()
    invitation_id = profile.get('invitation_id') or profile.get('profile_version')
    representative_email = str(consent.get('representative_email') or '').strip().lower()
    ordinary_identity_match = bool(respondent and respondent == invitation_recipient == representative_email)
    owner_binding_match = bool(
        binding.get('authorization') == 'EXPLICIT_OWNER_CONTROLLED_STAGING_BINDING'
        and binding.get('identity_source') == 'GOOGLE_FORMS_VERIFIED_RESPONDENT_EMAIL'
        and binding.get('candidate_id') == profile.get('profile_id')
        and binding.get('invitation_id') == invitation_id
        and binding.get('invitation_reference') == consent.get('invitation_reference')
        and str(binding.get('website') or '').rstrip('/') == website
        and str(binding.get('invitation_recipient') or '').strip().lower() == invitation_recipient
        and str(binding.get('verified_respondent_email') or '').strip().lower() == respondent
        and bool(binding.get('invitation_reference'))
        and bool(binding.get('recorded_at'))
    )
    invitation_form_match = invitation_form_identity_match(profile, consent)
    return bool(
        enabled and isinstance(allowed_key, str) and allowed_key.strip() == key
        and isinstance(invitation_id, str)
        and key == 'outreach-v2:' + invitation_id
        and urlparse(website).scheme == 'https' and bool(urlparse(website).hostname)
        and consent.get('status') == 'VERIFIED'
        and consent.get('research_interest') in {'YES','NOT_ASKED'}
        and consent.get('research_authorization') == 'YES'
        and scoped_website == website
        and bool(consent.get('submission_id'))
        and (invitation_form_match or (verified.get('provider') == 'GOOGLE_FORMS_VERIFIED'
             and bool(str(verified.get('response_id') or '').strip())
             and ordinary_identity_match) or owner_binding_match)
    )

def get_job(db,key):
    row=db.execute(select(job_table).where(job_table.c.id==key)).mappings().first()
    return public(row) if row else None

def versioned_job_parent(key, profile):
    """Require an explicit version selector and distinct invitation-bound key."""
    version = profile.get("report_version")
    if version is None and not key.endswith(f":{QUALITY_VERSION}"):
        return None
    invitation_id = profile.get("invitation_id")
    if version != QUALITY_VERSION or not isinstance(invitation_id, str) or not invitation_id.startswith("inv-"):
        raise ValueError("Unsupported versioned report request")
    parent_key = f"outreach-v2:{invitation_id}"
    if key != f"{parent_key}:{QUALITY_VERSION}" or invitation_id.endswith(f":{QUALITY_VERSION}"):
        raise ValueError("Versioned report requires its exact invitation-specific key")
    return parent_key


def versioned_job_authorized(key):
    """Use the same exact permission as billable visibility; never use legacy wildcards."""
    return bool(key) and os.environ.get("GEO_OUTREACH_VISIBILITY_JOB_KEY", "").strip() == key


def versioned_measurement_configuration():
    from app.core.config import settings

    return {
        "exa_configured": settings.SEARCH_PROVIDER == "exa" and bool((settings.EXA_API_KEY or "").strip()),
        "openai_web_configured": os.environ.get("GEO_OUTREACH_OPENAI_WEB_MODEL", "").strip() == "gpt-6-luna"
                                 and bool((settings.OPENAI_API_KEY or "").strip()),
    }


def _has_versioned_measurement_provider():
    return any(versioned_measurement_configuration().values())


def _completed_parent(db, parent_key):
    parent = db.execute(select(job_table).where(job_table.c.id == parent_key)).mappings().first()
    if not parent or parent["status"] != "COMPLETED" or not parent["property_id"]:
        raise ValueError("Versioned review requires an existing completed original Engine job")
    return parent


def _matching_parent(db, parent_key, profile):
    parent = _completed_parent(db, parent_key)
    old_profile = json.loads(parent["profile"])
    requested = {name: value for name, value in profile.items() if name != "report_version"}
    if encoded(requested) != encoded(old_profile):
        raise ValueError("Versioned review must reuse the original immutable profile and consent")
    return parent


def _v3_base_key(key, profile):
    invitation = profile.get("invitation_id")
    version = profile.get("report_version")
    if (not isinstance(version, str) or version not in BUSINESS_VERSIONS
            or not isinstance(invitation, str)
            or not re.fullmatch(r"inv-[A-Za-z0-9_-]{1,135}", invitation)):
        raise ValueError("A consent-bound business-v3 invitation is required")
    base = "outreach-v2:" + invitation
    if key != f"{base}:{version}" or len(key) > 180:
        raise ValueError("Business research requires the exact invitation-specific v3 key")
    return base


def _v3_enabled():
    return os.environ.get("GEO_OUTREACH_RESEARCH_ENABLED", "").strip().lower() == "true"


def _validate_v3_profile(key, profile):
    from app.integration.contracts import normalize_profile_import
    from app.integration.discovery_evidence import website_origin

    base = _v3_base_key(key, profile)
    normalized = normalize_profile_import(profile)
    website = (profile.get("identity") or {}).get("website")
    details = profile.get("consent") or {}
    parsed = urlparse(website or "")
    if (not website_origin(website) or parsed.query or parsed.fragment or parsed.params
            or details.get("scope_website") != website
            or normalized.get("official_domain") != str(website or "").rstrip("/")
            or normalized.get("profile_type") == "owner_controlled_test"
            or normalized.get("source_profile_version") != profile.get("invitation_id")
            or profile.get("profile_version") != profile.get("invitation_id")
            or not authorized_single_job(base, profile, _v3_enabled(), base)):
        raise ValueError("Current verified invitation identity, authorization and exact public HTTPS scope are required")
    return base


def _admit_v3(db, key, profile, *, mode):
    base = _validate_v3_profile(key, profile)
    persisted = {**profile, "_business_admission": mode}
    payload = encoded(persisted)
    digest = hashlib.sha256(payload.encode()).hexdigest()
    if db.bind.dialect.name == "postgresql":
        db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": BUSINESS_ADMISSION_LOCK})
    try:
        current = db.execute(select(job_table).where(job_table.c.id == key)).mappings().first()
        if current:
            if current["request_hash"] != digest:
                raise ValueError("This versioned key was already bound to a different profile or admission mode")
            return public(current)
        if mode == "routine":
            if profile.get("report_version") in {EXPERIMENT_REFINEMENT_VERSION, EXPERIMENT_DEPTH_VERSION, EXPERIMENT_DEPTH_RETRY_VERSION, EXPERIMENT_DEPTH_LOCKED_VERSION, EXPERIMENT_DEPTH_FINAL_VERSION, EXPERIMENT_GROUNDED_RETRY_VERSION}:
                raise ValueError("Evidence refinement requires an existing authorized incomplete experiment")
            other_versions = {base, f"{base}:{QUALITY_VERSION}",
                              *(f"{base}:{item}" for item in BUSINESS_VERSIONS)} - {key}
            if db.scalar(select(job_table.c.id).where(job_table.c.id.in_(other_versions)).limit(1)):
                raise ValueError("Existing legacy research must be preserved and explicitly versioned")
        try:
            cap = int(os.environ.get("GEO_OUTREACH_BUSINESS_DAILY_RUNS", "3"))
        except ValueError as exc:
            raise ValueError("The daily business research admission limit is invalid") from exc
        if not 1 <= cap <= 10:
            raise ValueError("The daily business research admission limit must be between one and ten")
        midnight = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
        today = db.execute(select(job_table.c.id).where(
            or_(*(job_table.c.id.endswith(":" + item, autoescape=True) for item in BUSINESS_VERSIONS)),
            job_table.c.created_at >= midnight)).scalars()
        # A bounded continuation is not a new participant admission. Count
        # distinct invitation roots under the same cross-process admission lock.
        accepted = {value.rsplit(":", 1)[0] for value in today}
        if base not in accepted and len(accepted) >= cap:
            raise ValueError("The configured daily business research admission limit has been reached")
        insert_once(db, job_table, dict(id=key,request_hash=digest,profile=payload,
            status="QUEUED",created_at=now(),updated_at=now()))
        return get_job(db, key)
    finally:
        # Release the admission lock promptly on read-only replay / rejection.
        if db.in_transaction():
            db.rollback()


def submit_business(db, key, profile):
    """Normal consent-bound admission; no legacy job or per-company switch."""
    if {"_business_admission", "_source_checkpoint", "_case_budget_ceiling_usd", "_source_report_version"} & profile.keys():
        raise ValueError("Admission mode is server-controlled")
    return _admit_v3(db, key, profile, mode="routine")


def submit_versioned(db, key, binding):
    """Opt into one new report without accepting replacement identity or consent."""
    required = {"report_version", "invitation_id", "submission_id", "profile_id", "website"}
    if not required <= binding.keys() or any(
        not isinstance(binding[name], str) or not binding[name].strip() or len(binding[name]) > 500
        for name in required
    ):
        raise ValueError("An exact invitation, submission, profile, website and report version are required")
    if binding["report_version"] == ROUTINE_BUSINESS_VERSION:
        raise ValueError("Routine business research only accepts new independent Forms authorization")
    version = binding["report_version"]
    optional = ({"case_budget_ceiling_usd", "source_report_version"} if version == EXPERIMENT_DEPTH_FINAL_VERSION
                else {"source_report_version"} if version == EXPERIMENT_DEPTH_VERSION else set())
    if set(binding) - required - optional:
        raise ValueError("This version does not accept a discretionary funding or predecessor binding")
    ceiling = binding.get("case_budget_ceiling_usd")
    if "case_budget_ceiling_usd" in binding and (
        not isinstance(ceiling, str) or not re.fullmatch(r"[0-5]\.[0-9]{2}", ceiling)
        or not 0 < float(ceiling) <= 5
    ):
        raise ValueError("Enter an explicitly authorized positive ceiling up to USD 5.00")
    if "source_report_version" in binding and (
            not isinstance(binding["source_report_version"], str)
            or binding["source_report_version"] not in allowed_reviewed_sources(version)):
        raise ValueError("This study cannot continue from the selected report version")
    predecessor = binding.get("source_report_version") or business_checkpoint_predecessor(version)
    v3 = version in BUSINESS_VERSIONS
    parent_key = _v3_base_key(key, binding) if v3 else versioned_job_parent(key, binding)
    if predecessor:
        # Controlled upgrades use the exact completed predecessor. New
        # consent-bound registrations enter the active version directly.
        parent_key = f"{parent_key}:{predecessor}"
    if not parent_key or len(key) > 180:
        raise ValueError("A distinct, supported versioned Engine key is required")
    if not v3 and not versioned_job_authorized(key):
        raise ValueError("This exact versioned Engine job is not configured")
    parent = _completed_parent(db, parent_key)
    prior = json.loads(parent["profile"])
    prior_binding = {
        "report_version": version if v3 else QUALITY_VERSION,
        "invitation_id": prior.get("invitation_id"),
        "submission_id": (prior.get("consent") or {}).get("submission_id"),
        "profile_id": prior.get("profile_id") or prior.get("source_profile_id"),
        "website": (prior.get("identity") or {}).get("website"),
    }
    if prior_binding != {name: binding[name] for name in required}:
        raise ValueError("Versioned request does not match its original invitation, consent, and website")
    # Only a selector is added. The original record is read, never updated.
    if v3:
        profile = {k: v for k, v in prior.items() if k not in {
            "_business_admission", "_source_checkpoint", "_source_report_version", "_case_budget_ceiling_usd",
        }}
        if "source_report_version" in binding:
            profile["_source_report_version"] = predecessor
        if version == EXPERIMENT_GROUNDED_RETRY_VERSION:
            from app.integration.research_final import validate_grounded_retry_source

            validate_grounded_retry_source(json.loads(parent["result"] or "{}"))
            inherited = prior.get("_case_budget_ceiling_usd")
            if inherited is not None and (not isinstance(inherited, str)
                    or not re.fullmatch(r"[0-5]\.[0-9]{2}", inherited)
                    or not 0 < float(inherited) <= 5):
                raise ValueError("The preceding study contains an invalid case ceiling")
            ceiling = inherited
        if ceiling is not None:
            profile["_case_budget_ceiling_usd"] = ceiling
        return _admit_v3(db, key, {**profile, "report_version": version}, mode="controlled")
    return submit(db, key, {**prior, "report_version": QUALITY_VERSION})


def _reviewed_study_lineage(db, base, parent, requested, version, excluded):
    """Verify the immutable report lineage and find the ledger which owns the original pair."""
    previous_versions = REVIEWED_STUDY_ORDER[:REVIEWED_STUDY_ORDER.index(version)]
    keys = {f"{base}:{item}" for item in previous_versions}
    rows_by_profile_version = {}
    for row in db.execute(select(job_table).where(job_table.c.id.in_(keys), job_table.c.status=="COMPLETED")).mappings():
        data = json.loads(row["result"] or "{}")
        name = row["id"].rpartition(":")[2]
        if isinstance(data, dict) and data.get("report_version")==name and data.get("source_profile_version"):
            anchor = data["source_profile_version"]
            if anchor in rows_by_profile_version:
                raise ValueError("An earlier result version is not unique")
            rows_by_profile_version[anchor] = (row,data)
    head = json.loads(parent["result"] or "{}")
    evidence = head.get("report_evidence") or {}
    cert = evidence.get("controlled_intervention") or {}
    if ((evidence.get("quality") or {}).get("status") != "READY_FOR_ADMIN_REVIEW" or cert.get("status") != "COMPLETE"
            or type(parent["experiment_id"]) is not int or parent["experiment_id"] != cert.get("experiment_id")):
        raise ValueError("The extended measurement needs an intact, reviewed-evidence checkpoint")
    if version == EXPERIMENT_DEPTH_FINAL_VERSION and (
        ((evidence.get("deep_study") or {}).get("expanded_discovery") or {}).get("status") != "COMPLETE"
    ):
        raise ValueError("Final baseline measurement needs the exact completed expanded search cohort")
    trail, seen = [], set()
    row, data = parent, head
    while True:
        if (row["id"] in seen or row["id"] not in keys or row["status"]!="COMPLETED"
                or any(row[k]!=parent[k] for k in ("audit_id", "property_id"))
                or encoded({k:v for k,v in json.loads(row["profile"]).items() if k not in excluded}) != encoded(requested)):
            raise ValueError("One of the saved study revisions belongs to a different authorization")
        seen.add(row["id"])
        trail.append((row,data))
        source_version = data.get("prior_business_result_version")
        if not source_version:
            break
        if source_version not in rows_by_profile_version:
            raise ValueError("An earlier paid study revision is unavailable")
        next_row, next_data = rows_by_profile_version[source_version]
        if next_data["report_version"] not in allowed_reviewed_sources(data["report_version"]):
            raise ValueError("The saved report predecessors do not form a valid study chain")
        row,data = next_row,next_data
    sealed = next(((r,d) for r,d in reversed(trail)
                   if r["experiment_id"]==cert["experiment_id"]
                   and (d.get("report_evidence") or {}).get("controlled_intervention")==cert), None)
    if not sealed:
        raise ValueError("The original paired research is no longer available")
    r,d = sealed
    return {"reviewed_chain": [r["id"] for r,_ in reversed(trail)],
            "experiment_id": cert["experiment_id"],
            "paired_source": {"job_key":r["id"], "result":d, "audit_id":r["audit_id"], "experiment_id":r["experiment_id"]}}


def _scoped_audit(db, prop, row, profile, *, v3=False, historical_key=None):
    from app.models.website_audit import WebsiteAudit
    from app.services.website_audit.audit_service import run_website_audit

    website = profile["identity"]["website"]
    prior = db.get(WebsiteAudit, row["audit_id"]) if row["audit_id"] else None
    matched_prior = (prior and prior.property_id == prop.id
                     and prior.base_url.rstrip("/") == website.rstrip("/")
                     and prior.status in {"completed", "insufficient_analyzable_content"})
    if matched_prior:
        if not v3 and all((page.evidence_json or {}).get("discovery_policy")
                          in {"consent-scoped-public-v1", "consent-scoped-public-v2"} for page in prior.pages):
            return prior
        accepted = [page for page in prior.pages if isinstance(page.status_code, int)
                    and 200 <= page.status_code < 300 and
                    ((page.evidence_json or {}).get("content") or {}).get("body_text")]
        if v3 and accepted and all((page.evidence_json or {}).get("discovery_policy")
                                  == "consent-scoped-public-v2" for page in accepted):
            return prior
    seeds = []
    if v3 and historical_key:
        audit_id = db.scalar(select(job_table.c.audit_id).where(job_table.c.id == historical_key))
        old = db.get(WebsiteAudit, audit_id) if audit_id else None
        if old and old.property_id == prop.id and old.base_url.rstrip("/") == website.rstrip("/"):
            for page in old.pages:
                if not isinstance(page.status_code, int) or not 200 <= page.status_code < 300:
                    continue
                discovered = ((page.evidence_json or {}).get("links") or {}).get("internal_urls")
                seeds.extend([page.url] + (discovered[:30] if isinstance(discovered, list) else []))
    kwargs = {"authorized_seed_urls": tuple(v for v in seeds[:60] if isinstance(v, str))} if v3 else {}
    return run_website_audit(db, prop, authorized_website=website, max_pages=10, sample_pages=10, **kwargs)


def submit(db,key,profile):
    from app.integration.contracts import normalize_profile_import
    if not key.startswith('outreach-v2:inv-') or len(key)>180:raise ValueError('Invalid idempotency key')
    parent_key = versioned_job_parent(key, profile)
    normalize_profile_import(profile)
    if parent_key:
        enabled = os.environ.get("GEO_OUTREACH_RESEARCH_ENABLED", "").strip().lower() == "true"
        if not (enabled and versioned_job_authorized(key)
                and authorized_single_job(parent_key, profile, enabled, parent_key)):
            raise ValueError("Versioned research requires enabled execution, exact key approval and intact invitation consent")
        if not _has_versioned_measurement_provider():
            raise ValueError("No authorized visibility provider is configured for versioned research")
        _matching_parent(db, parent_key, profile)
    consent=profile.get('consent') or {};url=(profile.get('identity') or {}).get('website','')
    parsed=urlparse(url)
    if parsed.scheme!='https' or not parsed.hostname:raise ValueError('An authorized HTTPS website is required')
    if (consent.get('status')!='VERIFIED'
        or consent.get('research_interest') not in {'YES','NOT_ASKED'}
        or consent.get('research_authorization')!='YES'
        or consent.get('scope_website')!=url):
        raise ValueError('Independent interest, authorization and exact website scope are required')
    payload=encoded(profile);digest=hashlib.sha256(payload.encode()).hexdigest()
    insert_once(db,job_table,dict(id=key,request_hash=digest,profile=payload,status='QUEUED',created_at=now(),updated_at=now()))
    row=db.execute(select(job_table).where(job_table.c.id==key)).mappings().one()
    if row['request_hash']!=digest:raise ValueError('Idempotency key was already bound to a different profile or scope')
    return public(row)

def update(db,key,**values):
    db.execute(job_table.update().where(job_table.c.id==key).values(updated_at=now(),**values));db.commit()

def advance(db,key):
    """Synchronous bounded attempt. The external scheduler resumes after cold starts.

    PostgreSQL session advisory lock survives the pipeline's internal commits,
    preventing overlapping HTTP requests from duplicating properties/experiments.
    """
    from app.integration.adapter import GeoResearchIntegrationAdapter
    from app.integration.research_pipeline import run_owner_research_pipeline,ResearchPipelineBlocked
    from app.models.website_audit import WebsiteAudit
    from app.models.property import Property
    from app.services.website_audit.audit_service import run_website_audit
    from app.experiment.token_usage_profiler import ProviderBudgetBlocked
    if db.bind.dialect.name!='postgresql':raise RuntimeError('Live research requires PostgreSQL advisory locks')
    lock=int.from_bytes(hashlib.sha256(key.encode()).digest()[:8],'big',signed=True)
    with db.bind.connect() as guard:
        if not guard.scalar(text('SELECT pg_try_advisory_lock(:key)'),{'key':lock}):return get_job(db,key)
        try:
            row=db.execute(select(job_table).where(job_table.c.id==key)).mappings().first()
            if not row:raise LookupError('Research job not found')
            if row['status']=='COMPLETED':return public(row)
            allowed_keys={item.strip() for item in os.environ.get('GEO_OUTREACH_RESEARCH_JOB_ALLOWLIST','').split(',') if item.strip()}
            # Wildcard allows future authenticated Outreach submissions through
            # the same exact consent, identity, and website checks above.
            allowed_key=key if '*' in allowed_keys else next(iter(allowed_keys)) if len(allowed_keys)==1 else ''
            enabled=os.environ.get('GEO_OUTREACH_RESEARCH_ENABLED','').strip().lower()=='true'
            profile=json.loads(row['profile'])
            version = profile.get("report_version")
            if isinstance(version, str) and version in BUSINESS_VERSIONS:
                try:
                    base = _validate_v3_profile(key, profile)
                    mode = profile.get("_business_admission")
                    if mode not in {"routine", "controlled"}:
                        raise ValueError("Missing durable business admission")
                    predecessor = profile.get("_source_report_version") or business_checkpoint_predecessor(version)
                    if profile.get("_source_report_version") and predecessor not in allowed_reviewed_sources(version):
                        raise ValueError("The saved study predecessor does not match the requested version")
                    reviewed_path = version in {EXPERIMENT_DEPTH_FINAL_VERSION, EXPERIMENT_GROUNDED_RETRY_VERSION} or (
                        version == EXPERIMENT_DEPTH_VERSION and predecessor == EXPERIMENT_BUSINESS_VERSION)
                    parent_key = f"{base}:{predecessor}" if predecessor else base
                    parent = _completed_parent(db, parent_key) if mode == "controlled" else None
                    source_checkpoint = None
                    if parent:
                        excluded = {"_business_admission", "_source_checkpoint", "report_version",
                                    "_source_report_version", "_case_budget_ceiling_usd"}
                        previous = {k: v for k, v in json.loads(parent["profile"]).items() if k not in excluded}
                        requested = {k: v for k, v in profile.items() if k not in excluded}
                        if encoded(requested) != encoded(previous):
                            raise ValueError("The controlled research binding no longer matches the original job")
                        if version in EXPERIMENT_BUSINESS_VERSIONS:
                            source_result = json.loads(parent["result"]) if parent["result"] else None
                            if (not parent["audit_id"] or not isinstance(source_result, dict)
                                    or source_result.get("report_version") != predecessor
                                    or not isinstance(source_result.get("report_evidence"), dict)):
                                raise ValueError("The original experiment input checkpoint is unavailable")
                            source_checkpoint = {"job_key": parent_key, "result": source_result,
                                                 "audit_id": parent["audit_id"], "source_report_version": predecessor}
                            if reviewed_path:
                                source_checkpoint.update(_reviewed_study_lineage(
                                    db, base, parent, requested, version, excluded))
                            if not reviewed_path and version in {EXPERIMENT_BUSINESS_VERSION, EXPERIMENT_REFINEMENT_VERSION, EXPERIMENT_DEPTH_VERSION, EXPERIMENT_DEPTH_RETRY_VERSION, EXPERIMENT_DEPTH_LOCKED_VERSION}:
                                controlled = source_result["report_evidence"].get("controlled_intervention") or {}
                                if (controlled.get("status") != "COMPLETE" or type(parent["experiment_id"]) is not int
                                        or parent["experiment_id"] != controlled.get("experiment_id")):
                                    raise ValueError("The paid paired samples are not a completed exact experiment checkpoint")
                                source_checkpoint["experiment_id"] = parent["experiment_id"]
                                analysis_parent, analysis_result = parent, source_result
                                if version in {EXPERIMENT_DEPTH_VERSION, EXPERIMENT_DEPTH_RETRY_VERSION, EXPERIMENT_DEPTH_LOCKED_VERSION}:
                                    if (source_result["report_evidence"].get("quality") or {}).get("status") != "READY_FOR_ADMIN_REVIEW":
                                        raise ValueError("Extended study requires the completed evidence-checked source")
                                    refinement_result = source_result
                                    depth_parent_result = source_result
                                    if version == EXPERIMENT_DEPTH_LOCKED_VERSION:
                                        phase = source_result["report_evidence"].get("deep_study") or {}
                                        if (phase.get("new_candidate_ids") or phase.get("evaluations")
                                                or not any(item.get("code") == "NUMBERS_OR_POLICIES_REQUIRE_VERBATIM_SOURCE"
                                                           for item in (phase.get("editorial") or {}).get("diagnostics") or [])):
                                            raise ValueError("Source-locked testing only follows the exact untested policy rejection")
                                        depth_key = f"{base}:{EXPERIMENT_DEPTH_VERSION}"
                                        depth_job = _completed_parent(db, depth_key)
                                        depth_parent_result = json.loads(depth_job["result"] or "{}")
                                        scoped = {k: v for k, v in json.loads(depth_job["profile"]).items() if k not in excluded}
                                        if (encoded(scoped) != encoded(requested)
                                                or any(depth_job[k] != parent[k] for k in ("audit_id", "property_id", "experiment_id"))
                                                or depth_parent_result.get("report_version") != EXPERIMENT_DEPTH_VERSION
                                                or source_result.get("prior_business_result_version") != depth_parent_result.get("source_profile_version")
                                                or (depth_parent_result.get("report_evidence") or {}).get("controlled_intervention") != controlled):
                                            raise ValueError("Source-locked testing cannot attach to a different study")
                                        source_checkpoint["depth_budget_key"] = depth_key
                                    if version in {EXPERIMENT_DEPTH_RETRY_VERSION, EXPERIMENT_DEPTH_LOCKED_VERSION}:
                                        depth = depth_parent_result["report_evidence"].get("deep_study") or {}
                                        expanded = depth.get("expanded_discovery") or {}
                                        if (depth.get("status") != "PARTIAL" or depth.get("new_candidate_ids")
                                                or depth.get("evaluations") or expanded.get("status") != "COMPLETE"
                                                or not (depth.get("editorial") or {}).get("plan_id")):
                                            raise ValueError("Correction only applies to settled discovery with no valid new intervention")
                                        refinement_key = f"{base}:{EXPERIMENT_REFINEMENT_VERSION}"
                                        old_refinement = _completed_parent(db, refinement_key)
                                        refinement_result = json.loads(old_refinement["result"] or "{}")
                                        ref_scope = {k: v for k, v in json.loads(old_refinement["profile"]).items() if k not in excluded}
                                        if (encoded(ref_scope) != encoded(requested)
                                                or any(old_refinement[k] != parent[k] for k in ("audit_id", "property_id", "experiment_id"))
                                                or refinement_result.get("report_version") != EXPERIMENT_REFINEMENT_VERSION
                                                or depth_parent_result.get("prior_business_result_version") != refinement_result.get("source_profile_version")
                                                or (refinement_result.get("report_evidence") or {}).get("controlled_intervention") != controlled):
                                            raise ValueError("The previous refinement is not tied to the same study")
                                        source_checkpoint["refinement_budget_key"] = refinement_key
                                    analysis_key = f"{base}:{EXPERIMENT_BUSINESS_VERSION}"
                                    analysis_parent = _completed_parent(db, analysis_key)
                                    analysis_result = json.loads(analysis_parent["result"] or "{}")
                                    scoped = {k: v for k, v in json.loads(analysis_parent["profile"]).items() if k not in excluded}
                                    if (encoded(scoped) != encoded(requested)
                                            or any(analysis_parent[k] != parent[k] for k in ("audit_id", "property_id", "experiment_id"))
                                            or analysis_result.get("report_version") != EXPERIMENT_BUSINESS_VERSION
                                            or refinement_result.get("prior_business_result_version") != analysis_result.get("source_profile_version")
                                            or (analysis_result.get("report_evidence") or {}).get("controlled_intervention") != controlled):
                                        raise ValueError("Extended study cannot adopt a different analysis or experiment")
                                    source_checkpoint["analysis_budget_key"] = analysis_key
                                    source_checkpoint["paired_source"] = {"job_key": analysis_key, "result": analysis_result,
                                         "audit_id": analysis_parent["audit_id"], "experiment_id": analysis_parent["experiment_id"]}
                                if version in {EXPERIMENT_REFINEMENT_VERSION, EXPERIMENT_DEPTH_VERSION, EXPERIMENT_DEPTH_RETRY_VERSION, EXPERIMENT_DEPTH_LOCKED_VERSION}:
                                    # A v3 admission may own its experiment, or it may have inherited
                                    # v2's exact plan. Never bind that plan to a new key or re-run it.
                                    paired_key = f"{base}:{EXPERIMENT_REPAIR_VERSION}"
                                    paired = db.execute(select(job_table).where(job_table.c.id == paired_key)).mappings().first()
                                    if paired:
                                        sealed = json.loads(paired["result"] or "{}")
                                        bound = {k: v for k, v in json.loads(paired["profile"]).items() if k not in excluded}
                                        if (paired["status"] != "COMPLETED" or paired["audit_id"] != parent["audit_id"]
                                                or paired["property_id"] != parent["property_id"]
                                                or paired["experiment_id"] != parent["experiment_id"]
                                                or encoded(bound) != encoded(requested)
                                                or sealed.get("report_version") != EXPERIMENT_REPAIR_VERSION
                                                or (sealed.get("report_evidence") or {}).get("controlled_intervention") != controlled
                                                or analysis_result.get("prior_business_result_version") != sealed.get("source_profile_version")):
                                            raise ValueError("The original experiment does not match the follow-up")
                                        source_checkpoint["paired_source"] = {
                                            "job_key": paired_key, "result": sealed, "audit_id": paired["audit_id"],
                                            "experiment_id": paired["experiment_id"]}
                                    elif analysis_result.get("prior_business_result_version"):
                                        raise ValueError("The original paired experiment is missing")
                                pilot_key = f"{base}:{EXPERIMENT_PILOT_VERSION}"
                                pilot = db.execute(select(job_table).where(job_table.c.id == pilot_key)).mappings().first()
                                if pilot:
                                    pilot_profile = {k: v for k, v in json.loads(pilot["profile"]).items() if k not in excluded}
                                    if (pilot["status"] != "COMPLETED" or pilot["audit_id"] != parent["audit_id"]
                                            or pilot["property_id"] != parent["property_id"]
                                            or encoded(pilot_profile) != encoded(requested)):
                                        raise ValueError("The earlier pilot budget cannot be bound to this exact case")
                                    source_checkpoint["pilot_budget_key"] = pilot_key
                            if not reviewed_path and version in {EXPERIMENT_BUSINESS_VERSION, EXPERIMENT_REPAIR_VERSION, EXPERIMENT_REFINEMENT_VERSION, EXPERIMENT_DEPTH_VERSION, EXPERIMENT_DEPTH_RETRY_VERSION, EXPERIMENT_DEPTH_LOCKED_VERSION}:
                                legacy_key = f"{base}:{LEGACY_BUSINESS_VERSION}"
                                legacy = db.execute(select(job_table).where(job_table.c.id == legacy_key)).mappings().first()
                                if legacy and version in {EXPERIMENT_BUSINESS_VERSION, EXPERIMENT_REFINEMENT_VERSION, EXPERIMENT_DEPTH_VERSION, EXPERIMENT_DEPTH_RETRY_VERSION, EXPERIMENT_DEPTH_LOCKED_VERSION} and not source_checkpoint.get("pilot_budget_key"):
                                    raise ValueError("The intermediate experimental budget could not be recovered")
                                if legacy:
                                    earlier = {k: v for k, v in json.loads(legacy["profile"]).items() if k not in excluded}
                                    legacy_result = json.loads(legacy["result"]) if legacy["result"] else None
                                    if (legacy["status"] != "COMPLETED" or legacy["audit_id"] != parent["audit_id"]
                                            or legacy["property_id"] != parent["property_id"]
                                            or encoded(earlier) != encoded(requested)
                                            or not isinstance(legacy_result, dict)
                                            or legacy_result.get("report_version") != LEGACY_BUSINESS_VERSION
                                            or not isinstance(legacy_result.get("report_evidence"), dict)):
                                        raise ValueError("The historical evidence cannot be verified against the experiment predecessor")
                                    source_checkpoint["legacy_source"] = {
                                        "job_key": legacy_key, "result": legacy_result, "audit_id": legacy["audit_id"],
                                    }
                except ValueError as exc:
                    update(db, key, status="BLOCKED_CONFIGURATION", error=str(exc)[:350])
                    return get_job(db, key)
                store = DurableStore(db)
                property_id = parent["property_id"] if parent else row["property_id"]
                if not property_id:
                    site_lock = int.from_bytes(hashlib.sha256(
                        ("geo-business-site:" + profile["identity"]["website"].rstrip("/")).encode()
                    ).digest()[:8], "big", signed=True)
                    guard.execute(text("SELECT pg_advisory_lock(:key)"), {"key": site_lock})
                    try:
                        safe_profile = {k:v for k,v in profile.items() if k != "_business_admission"}
                        imported = GeoResearchIntegrationAdapter(db, ".unused", store=store).import_profile(safe_profile)
                        property_id = imported["property_id"]
                    finally:
                        guard.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": site_lock})
                prop = db.get(Property, property_id)
                if not prop:
                    raise ResearchPipelineBlocked("The consent-bound property is unavailable")
                update(db, key, status="RUNNING", property_id=property_id, error=None)
                if source_checkpoint is not None:
                    # Never refresh a successful crawl for a checkpointed run;
                    # the original source and query contexts must not drift.
                    if row["audit_id"] not in (None, source_checkpoint["audit_id"]):
                        raise ResearchPipelineBlocked("The active experiment audit differs from its frozen source")
                    audit = db.get(WebsiteAudit, source_checkpoint["audit_id"])
                    if (audit is None or audit.status != "completed" or audit.property_id != property_id
                            or audit.base_url.rstrip("/") != profile["identity"]["website"].rstrip("/")):
                        raise ResearchPipelineBlocked("The source audit cannot be reused without changing the frozen evidence")
                else:
                    audit = _scoped_audit(db, prop, row, profile, v3=True,
                                          historical_key=f"{base}:{QUALITY_VERSION}" if parent else None)
                update(db, key, audit_id=audit.id)
                evidence = build_discovery_evidence(profile, audit.pages, crawl_note=audit.error_message,
                                                   full_capture=version in {
                                                       EXPERIMENT_DEPTH_VERSION, EXPERIMENT_DEPTH_RETRY_VERSION,
                                                       EXPERIMENT_DEPTH_LOCKED_VERSION, EXPERIMENT_DEPTH_FINAL_VERSION,
                                                       EXPERIMENT_GROUNDED_RETRY_VERSION, ROUTINE_BUSINESS_VERSION,
                                                   })
                from app.experiment.token_usage_profiler import OutreachProviderBudget
                with OutreachProviderBudget(store, key) as active_budget:
                    if reviewed_path:
                        if not source_checkpoint or not source_checkpoint.get("reviewed_chain"):
                            raise ResearchPipelineBlocked("A reviewed budget lineage is required")
                        active_budget.inherit_reviewed_study_chain(source_checkpoint["reviewed_chain"])
                        if version in {EXPERIMENT_DEPTH_FINAL_VERSION, EXPERIMENT_GROUNDED_RETRY_VERSION} and profile.get("_case_budget_ceiling_usd"):
                            active_budget.authorize_exact_case_ceiling(profile["_case_budget_ceiling_usd"])
                    elif source_checkpoint is not None:
                        active_budget.inherit_business_checkpoint(
                            source_checkpoint["job_key"],
                            legacy_source_key=(source_checkpoint.get("legacy_source") or {}).get("job_key"),
                            pilot_source_key=source_checkpoint.get("pilot_budget_key"),
                            paired_source_key=(source_checkpoint.get("paired_source") or {}).get("job_key")
                                if (source_checkpoint.get("paired_source") or {}).get("job_key")
                                    != source_checkpoint.get("analysis_budget_key") else None,
                            analysis_source_key=source_checkpoint.get("analysis_budget_key"),
                            refinement_source_key=source_checkpoint.get("refinement_budget_key"),
                            depth_source_key=source_checkpoint.get("depth_budget_key"),
                        )
                    outcome = run_owner_research_pipeline(
                        db, profile={**profile, "property_id": property_id}, store_root=".unused",
                        job_key=key, durable_store=store, audit_id=audit.id, opportunity_id=None,
                        resume_incomplete=True, discovery_evidence=evidence,
                        report_version=version, automatic_authorized=True,
                        **({"source_checkpoint": source_checkpoint} if source_checkpoint else {}),
                    )
                phase = outcome.get("status")
                if phase == "COMPLETED":
                    result = outcome.get("result")
                    if not isinstance(result, dict) or result.get("report_version") != version:
                        raise ResearchPipelineBlocked("The persisted result does not match the v3 business job")
                    experiment_id = outcome.get("experiment_id")
                    if experiment_id is not None and (type(experiment_id) is not int or experiment_id <= 0):
                        raise ResearchPipelineBlocked("The experiment checkpoint reference is invalid")
                    update(db, key, status="COMPLETED", result=encoded(result), error=None,
                           experiment_id=experiment_id)
                elif phase in {"BLOCKED_CONFIGURATION", "RETRY_PENDING"}:
                    update(db, key, status=phase, error=str(outcome.get("error") or
                           "Research paused; existing checkpoints were preserved")[:350])
                else:
                    raise ResearchPipelineBlocked("Unexpected v3 result state; existing checkpoints were preserved")
                return get_job(db, key)
            parent_key = versioned_job_parent(key, profile)
            if parent_key and not (enabled and versioned_job_authorized(key)
                                   and authorized_single_job(parent_key, profile, enabled, parent_key)):
                update(db,key,status='BLOCKED_CONFIGURATION',
                       error='Versioned research requires enabled execution, exact key approval and intact invitation consent')
                return get_job(db,key)
            if parent_key and not _has_versioned_measurement_provider():
                update(db, key, status="BLOCKED_CONFIGURATION",
                       error="No authorized visibility provider is configured for versioned research")
                return get_job(db,key)
            if not parent_key and not authorized_single_job(key,profile,enabled,allowed_key):
                consent=profile.get('consent') or {}
                if not enabled:
                    reason='GEO research execution is disabled'
                elif allowed_key != key:
                    reason='Exact GEO research job is outside the configured allowlist'
                elif not invitation_form_identity_match(profile,consent):
                    reason='Audited invitation/form identity evidence does not match the submitted business email and website'
                elif (consent.get('status')!='VERIFIED'
                      or consent.get('research_interest') not in {'YES','NOT_ASKED'}
                      or consent.get('research_authorization')!='YES'
                      or consent.get('scope_website')!=str((profile.get('identity') or {}).get('website') or '').rstrip('/')
                      or not consent.get('submission_id')):
                    reason='Explicit consent or exact invitation website scope is incomplete'
                else:
                    reason='GEO job identity or consent authorization checks did not pass'
                update(db,key,status='BLOCKED_CONFIGURATION',error=reason);return get_job(db,key)
            store=DurableStore(db)
            update(db,key,status='RUNNING',error=None)
            if parent_key:
                parent = _matching_parent(db, parent_key, profile)
                prop = db.get(Property, parent["property_id"])
                if not prop:
                    raise ResearchPipelineBlocked("The original authorized property is unavailable.")
                audit = _scoped_audit(db, prop, row, profile)
                update(db, key, property_id=prop.id, audit_id=audit.id)
                evidence = build_discovery_evidence(profile, audit.pages)
                from app.experiment.token_usage_profiler import OutreachProviderBudget
                with OutreachProviderBudget(store, key):
                    outcome = run_owner_research_pipeline(
                        db, profile={**profile, "property_id": prop.id}, store_root=".unused",
                        job_key=key, durable_store=store, audit_id=audit.id, opportunity_id=None,
                        resume_incomplete=True, discovery_evidence=evidence, report_version=QUALITY_VERSION,
                    )
                if outcome.get("status") == "COMPLETED":
                    result = outcome.get("result") or {}
                    if result.get("report_version") != QUALITY_VERSION:
                        raise ResearchPipelineBlocked("Versioned research result did not match the requested report version.")
                    update(db, key, status="COMPLETED", result=encoded(result),
                           experiment_id=outcome.get("experiment_id"), error=None)
                else:
                    update(db, key, status="RUNNING", experiment_id=outcome.get("experiment_id"))
                return get_job(db, key)
            site_lock=int.from_bytes(hashlib.sha256(profile['identity']['website'].encode()).digest()[:8],'big',signed=True)
            guard.execute(text('SELECT pg_advisory_lock(:key)'),{'key':site_lock})
            try:
                imported=GeoResearchIntegrationAdapter(db,'.unused',store=store).import_profile(profile)
            finally:guard.execute(text('SELECT pg_advisory_unlock(:key)'),{'key':site_lock})
            property_id=imported['property_id'];update(db,key,property_id=property_id)
            audit=db.query(WebsiteAudit).filter(WebsiteAudit.property_id==property_id,WebsiteAudit.status=='completed').order_by(WebsiteAudit.id.desc()).first()
            cutoff=datetime.now(timezone.utc)-timedelta(days=30)
            audit_time=(audit.completed_at or audit.created_at) if audit else None
            if audit_time and audit_time.tzinfo is None:audit_time=audit_time.replace(tzinfo=timezone.utc)
            if not audit or not audit_time or audit_time<cutoff or urlparse(audit.base_url).hostname!=urlparse(profile['identity']['website']).hostname:
                prop=db.get(Property,property_id)
                audit=run_website_audit(db,prop,browser_fallback_enabled=False,max_pages=10,candidate_pages=10,sample_pages=10)
            if audit.status!='completed':raise RuntimeError('Website audit did not complete')
            opportunities=sorted([r for r in audit.recommendations if r.observed_evidence],key=lambda r:r.id)
            if not opportunities:raise ResearchPipelineBlocked('No evidence-backed optimization opportunity is available')
            opportunity=opportunities[0];update(db,key,audit_id=audit.id,opportunity_id=opportunity.id)
            from app.experiment.token_usage_profiler import OutreachProviderBudget
            with OutreachProviderBudget(store,key):
                outcome=run_owner_research_pipeline(db,profile={**profile,'property_id':property_id},store_root='.unused',audit_id=audit.id,opportunity_id=opportunity.id,job_key=key,durable_store=store,resume_incomplete=True)
            if outcome.get('status')=='COMPLETED':
                result=outcome['result'];baseline=result.get('baseline') or {}
                if not baseline.get('results') or int(baseline.get('model_calls') or 0)<2 or str(baseline.get('provider','')).lower() in {'','mock','controlled_fixture'}:
                    raise RuntimeError('Research output lacks real model execution evidence')
                update(db,key,status='COMPLETED',result=encoded(result),experiment_id=outcome.get('experiment_id'),error=None)
            else:update(db,key,status='RUNNING',experiment_id=outcome.get('experiment_id'))
        except ResearchPipelineBlocked as exc:
            db.rollback();update(db,key,status='BLOCKED_CONFIGURATION',error=str(exc)[:400])
        except ProviderBudgetBlocked as exc:
            db.rollback();update(db,key,status='BLOCKED_CONFIGURATION',error=str(exc)[:400])
        except Exception as exc:
            db.rollback()
            # Preserve a concise deterministic validation reason for recovery.
            # Do not persist arbitrary provider exception bodies or response data.
            detail = str(exc)[:240] if isinstance(exc, ValueError) else 'details withheld'
            update(db,key,status='RETRY_PENDING',error=f'{type(exc).__name__} during GEO research: {detail}; existing job preserved')
        finally:
            guard.execute(text('SELECT pg_advisory_unlock(:key)'),{'key':lock});guard.commit()
    return get_job(db,key)
