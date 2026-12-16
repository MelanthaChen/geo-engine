"""Controlled Princeton-style validation for one audited website page."""

from datetime import datetime, timezone
import hashlib
from collections.abc import Callable
from urllib.parse import urlparse

from sqlalchemy.orm import Session, joinedload

from app.core.url_identity import canonical_url_identity
from app.ge.search_provider import (
    provider_id,
    retrieval_result_ledger,
)
from app.ge.search_provider_factory import build_search_provider
from app.experiment.demo_reference_pack import (
    DEMO_AUDIT_EVIDENCE,
    DEMO_FROZEN_AT,
    DEMO_QUERY,
    DEMO_QUERY_POLICY_VERSION,
    DEMO_TARGET_SHA256,
    DEMO_TARGET_SNAPSHOT,
    DEMO_WORKFLOW,
    is_demo_property,
    load_demo_reference_documents,
)
from app.models.website_audit import WebsiteAudit
from app.services.website_audit.crawler import fetch_page
from app.services.website_audit.extractor import extract_page
from app.teacher_pipeline.query_contexts import resolve_audited_target


QUERY_POLICY_VERSION = "audit-evidence-query-v1"
MIN_EXTERNAL_REFERENCE_SOURCES = 4
MAX_EXTERNAL_REFERENCE_SOURCES = 4


class NewWebsiteValidationError(ValueError):
    def __init__(self, message: str, *, code: str = "validation_failed"):
        super().__init__(message)
        self.code = code


class NewWebsiteValidationBuilder:
    """Freeze one audited target and a minimum of four external references."""

    def __init__(self, db: Session, search_provider=None):
        self.db = db
        # Frozen validation must not require credentials for the live provider.
        # Resolve the configured provider only after the demo path has been
        # ruled out.
        self.search_provider = search_provider
        self.result_limit = 10

    def build(
        self,
        *,
        property_id: int,
        audit_id: int,
        opportunity_id: int,
        use_frozen_demo_pack: bool = True,
        retrieved_documents=None,
        checkpoint_callback: Callable | None = None,
    ) -> dict:
        audit = (
            self.db.query(WebsiteAudit)
            .options(
                joinedload(WebsiteAudit.property),
                joinedload(WebsiteAudit.pages),
                joinedload(WebsiteAudit.recommendations),
            )
            .filter(
                WebsiteAudit.id == audit_id,
                WebsiteAudit.property_id == property_id,
                WebsiteAudit.status == "completed",
            )
            .first()
        )
        if audit is None:
            raise NewWebsiteValidationError(
                "The requested completed audit does not belong to this website."
            )
        recommendation = next(
            (item for item in audit.recommendations if item.id == opportunity_id),
            None,
        )
        if recommendation is None:
            raise NewWebsiteValidationError(
                "The requested optimization opportunity does not belong to this audit."
            )

        if use_frozen_demo_pack and is_demo_property(audit.property):
            return self._build_demo_pack(audit, recommendation)

        query, evidence = self._query(audit, recommendation)
        retrieved_at = datetime.now(timezone.utc)
        if retrieved_documents is None:
            search_provider = self.search_provider or build_search_provider()
            candidates = search_provider.search(query=query, top_k=self.result_limit)
            retrieval_provider = provider_id(search_provider, candidates)
            retrieved_at = next(
                (item.retrieved_at for item in candidates if item.retrieved_at),
                retrieved_at,
            )
            # This callback runs immediately after the provider returns and
            # before target selection, page fetching, or evidence-quality
            # validation. Callers persist the complete response here.
            if checkpoint_callback:
                checkpoint_callback(
                    query=query,
                    retrieval_provider=retrieval_provider,
                    retrieved_at=retrieved_at,
                    documents=candidates,
                )
        else:
            candidates = list(retrieved_documents)
            retrieval_provider = next(
                (item.retrieval_provider for item in candidates if item.retrieval_provider),
                "unknown",
            )
            retrieved_at = next(
                (item.retrieved_at for item in candidates if item.retrieved_at),
                retrieved_at,
            )

        natural = self._resolve_natural_target(audit, candidates)
        if natural is not None:
            target_page, target, target_rank, target_status = natural
        else:
            target_page, target_rank, target_status = resolve_audited_target(
                audit, query, candidates, recommendation
            )
            target = None
        if target_page is None:
            return self._content_gap_result(audit, recommendation, query, evidence, candidates)
        target_url = target_page.url
        if target is None:
            target = extract_page(fetch_page(target_url, timeout_seconds=20))
            if target.status_code != 200 or not target.body_text.strip():
                raise NewWebsiteValidationError(
                    f"Audited target page could not be snapshotted: {target_url} "
                    f"(HTTP {target.status_code or 'unavailable'})."
                )

        evidence.update({
            "target_page_id": getattr(target_page, "id", None),
            "target_page_url": target_page.url,
            "target_retrieval_rank": target_rank,
        })
        target_host = self._host(target.url)
        references = []
        seen_urls = {target.url.rstrip("/")}
        for candidate in candidates:
            normalized_url = candidate.url.rstrip("/")
            if (
                not candidate.plain_text.strip()
                or normalized_url in seen_urls
                or self._host(candidate.url) == target_host
            ):
                continue
            seen_urls.add(normalized_url)
            references.append(candidate)
            if len(references) == MAX_EXTERNAL_REFERENCE_SOURCES:
                break
        if len(references) < MIN_EXTERNAL_REFERENCE_SOURCES:
            unavailable = sum(1 for item in candidates if not item.plain_text.strip())
            raise NewWebsiteValidationError(
                "The retrieval response did not meet the evidence threshold: "
                f"{len(references)} usable external sources; at least "
                f"{MIN_EXTERNAL_REFERENCE_SOURCES} required; {unavailable} "
                "retrieval results had unavailable page content.",
                code="insufficient_external_sources",
            )

        common = {
            "retrieval_provider": retrieval_provider,
            "retrieved_at": retrieved_at.isoformat(),
            "query_policy_version": QUERY_POLICY_VERSION,
            "source_audit_id": audit.id,
        }
        documents = [{
            "rank": 1,
            "title": target.page_title or target.h1 or audit.property.name,
            "url": target.url,
            "content": target.body_text,
            "is_optimization_target": True,
            "source_role": "audited_target",
            "content_sha256": self._sha256(target.body_text),
            **common,
            "retrieval_provider": (
                retrieval_provider
                if target_status == "retrieved_by_provider"
                else "injected_for_controlled_experiment"
            ),
        }]
        documents.extend({
            "rank": index,
            "title": document.title,
            "url": document.url,
            "content": document.plain_text,
            "is_optimization_target": False,
            "source_role": "reference",
            "content_sha256": self._sha256(document.plain_text),
            **common,
        } for index, document in enumerate(references, start=2))

        supporting_evidence = {
            **evidence,
            "retrieval_query": query,
            "retrieval_results": retrieval_result_ledger(candidates),
            "target_retrieval_status": target_status,
            "target_page_id": getattr(target_page, "id", None),
            "target_retrieval_rank": target_rank,
            "source_order": [document["url"] for document in documents],
            "source_snapshot_hashes": [
                document["content_sha256"] for document in documents
            ],
            "target_index": 0,
            "evidence_quality": {
                "minimum_external_sources": MIN_EXTERNAL_REFERENCE_SOURCES,
                "usable_external_sources": len(references),
                "unavailable_retrieval_results": sum(1 for item in candidates if not item.plain_text.strip()),
                "status": "ACCEPTED",
            },
        }
        for document in documents:
            document["supporting_evidence"] = supporting_evidence

        return {
            "query": query,
            "documents": documents,
            "metadata": {
                **common,
                "workflow": "princeton-style-new-website-validation-v1",
                "target_index": 0,
                "target_rank": 1,
                "target_url": target.url,
                "source_order": [document["url"] for document in documents],
                "source_snapshot_hashes": [
                    document["content_sha256"] for document in documents
                ],
                "retrieval_query": query,
                "retrieval_results": retrieval_result_ledger(candidates),
                "target_retrieval_status": target_status,
                "target_page_id": getattr(target_page, "id", None),
                "target_retrieval_rank": target_rank,
                "evidence_quality": {
                    "minimum_external_sources": MIN_EXTERNAL_REFERENCE_SOURCES,
                    "usable_external_sources": len(references),
                    "unavailable_retrieval_results": sum(1 for item in candidates if not item.plain_text.strip()),
                    "status": "ACCEPTED",
                },
            },
        }

    @classmethod
    def freeze_controlled_context(cls, *, target, references, audit_id, source_only=False):
        """Use only immutable captured excerpts; do not retrieve or invent sources.

        This paired intervention may have fewer than five sources. It is not
        the original Princeton top-five benchmark and keeps that requirement intact.
        """
        if source_only and references:
            raise NewWebsiteValidationError("First-party extraction must use only the audited destination.")
        rows, seen = [], set()
        for rank, row in enumerate([target, *references[:4]], 1):
            url, content = row.get("url"), row.get("content")
            key = canonical_url_identity(url) if isinstance(url, str) else None
            if (not key or key in seen or not isinstance(content, str) or not content.strip()
                    or not row.get("evidence_id") or not row.get("captured_at") or not row.get("snapshot_sha256")):
                raise NewWebsiteValidationError("Experimental context has incomplete or duplicate evidence.")
            seen.add(key)
            rows.append({**row, "rank": rank, "is_optimization_target": rank == 1,
                         "source_role": "audited_target" if rank == 1 else "reference",
                         "source_audit_id": audit_id, "retrieved_at": row["captured_at"],
                         "retrieval_provider": "frozen_verified_website_capture",
                         "query_policy_version": "outreach-controlled-intervention/v1",
                         "content_sha256": cls._sha256(content)})
        if len(rows) < (1 if source_only else 2):
            raise NewWebsiteValidationError("At least one relevant verified comparison source is required.")
        return rows

    def _build_demo_pack(self, audit, recommendation) -> dict:
        target_url = audit.base_url
        target = extract_page(fetch_page(target_url, timeout_seconds=20))
        if target.status_code != 200 or not target.body_text.strip():
            raise NewWebsiteValidationError(
                f"Frozen GeoAIResume target could not be snapshotted: {target_url}"
            )
        target_hash = self._sha256(target.body_text)
        if target_hash != DEMO_TARGET_SHA256:
            raise NewWebsiteValidationError(
                "Frozen GeoAIResume target content failed its integrity check."
            )
        references = load_demo_reference_documents()
        evidence = {
            **DEMO_AUDIT_EVIDENCE,
            "audit_id": audit.id,
            "recommendation_id": recommendation.id,
            "audit_brand_summary": audit.brand_summary,
            "audit_product_summary": audit.product_summary,
        }
        common = {
            "retrieval_provider": "frozen-geo-bench-cache",
            "retrieved_at": DEMO_FROZEN_AT.isoformat(),
            "query_policy_version": DEMO_QUERY_POLICY_VERSION,
            "source_audit_id": audit.id,
            "supporting_evidence": evidence,
        }
        documents = [{
            "rank": 1,
            "title": target.page_title or target.h1 or "GeoAIResume",
            "url": target.url,
            "content": target.body_text,
            "is_optimization_target": True,
            "source_role": "audited_target",
            "content_sha256": target_hash,
            **common,
            "retrieval_provider": "frozen-production-page-snapshot",
            "retrieved_at": DEMO_TARGET_SNAPSHOT["captured_at"],
        }]
        documents.extend({
            **reference,
            "is_optimization_target": False,
            "source_role": "reference",
            **common,
        } for reference in references)
        return {
            "query": DEMO_QUERY,
            "documents": documents,
            "metadata": {
                **common,
                "workflow": DEMO_WORKFLOW,
                "target_index": 0,
                "target_rank": 1,
                "target_url": target.url,
                "source_order": [document["url"] for document in documents],
            },
        }

    @staticmethod
    def _content_gap_result(audit, recommendation, query, evidence, candidates):
        return {
            "query": query,
            "documents": [],
            "metadata": {
                "workflow": "princeton-style-new-website-validation-v1",
                "status": "content_gap",
                "target_retrieval_status": "content_gap",
                "source_audit_id": audit.id,
                "recommendation_id": recommendation.id,
                "supporting_evidence": {
                    **evidence,
                    "retrieval_results": retrieval_result_ledger(candidates),
                    "status": "content_gap",
                },
            },
        }

    def _resolve_natural_target(self, audit, candidates):
        target_host = self._host(audit.property.domain or audit.base_url)
        pages_by_url = {
            canonical_url_identity(page.url): page
            for page in audit.pages
        }
        for candidate in sorted(candidates, key=lambda item: item.rank):
            if self._host(candidate.url) != target_host:
                continue
            snapshot = extract_page(fetch_page(candidate.url, timeout_seconds=20))
            if snapshot.status_code is None or not 200 <= snapshot.status_code < 300:
                continue
            if not snapshot.body_text.strip():
                continue
            page = pages_by_url.get(canonical_url_identity(candidate.url))
            if page is None:
                page = type("RetrievedTargetPage", (), {"id": None, "url": candidate.url})()
            return page, snapshot, candidate.rank, "retrieved_by_provider"
        return None

    @staticmethod
    def _select_target_page(audit, recommendation, candidates):
        """Compatibility wrapper for focused callers; resolution remains query-first."""
        return resolve_audited_target(audit, NewWebsiteValidationBuilder._query(audit, recommendation)[0], candidates, recommendation)

    @staticmethod
    def _query(audit, recommendation) -> tuple[str, dict]:
        brand = (audit.property.brand_name or audit.property.name).strip()
        topic = (
            getattr(audit, "product_summary", None)
            or recommendation.title
            or brand
        ).strip().rstrip(".?!")
        query = f"What should someone know about {topic} from {brand}?"
        evidence = {
            "audit_id": audit.id,
            "recommendation_id": recommendation.id,
            "recommendation_category": recommendation.category,
            "recommendation_title": recommendation.title,
            "recommendation_description": recommendation.description,
            "recommendation_evidence_url": recommendation.evidence_url,
            "brand": brand,
        }
        return query, evidence

    @staticmethod
    def _host(url: str) -> str:
        value = url.strip()
        parsed = urlparse(value if "://" in value else f"https://{value}")
        return (parsed.hostname or "").lower().removeprefix("www.")

    @staticmethod
    def _sha256(text: str) -> str:
        return hashlib.sha256(text.encode("utf-8")).hexdigest()
