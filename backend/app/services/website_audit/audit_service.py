from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.property import Property
from app.models.website_audit import WebsiteAudit
from app.services.website_audit.analyzer import analyze_brand_understanding
from app.services.website_audit.crawler import crawl_website, normalize_base_url
from app.services.website_audit.rendering import extract_audit_pages
from app.services.website_audit.importance import select_geo_important_pages
from app.services.website_audit.evidence import aggregate_site_evidence
from app.services.website_audit.recommendations import build_recommendations
from app.services.website_audit.repository import (
    create_audit_record,
    get_audit,
    get_latest_audit,
)
from app.services.website_audit.scoring import score_website
from app.services.website_audit.profile import (
    build_findings,
    build_optimization_opportunities,
    build_website_features,
    build_website_profile,
)


def run_website_audit(
    db: Session,
    property_record: Property,
    *,
    browser_fallback_enabled: bool | None = None,
    max_pages: int | None = None,
    candidate_pages: int | None = None,
    sample_pages: int | None = None,
    authorized_website: str | None = None,
    authorized_seed_urls: tuple[str, ...] = (),
) -> WebsiteAudit:
    if authorized_website is not None:
        from app.services.website_audit.public_site_crawl import crawl_scoped_website
        from app.services.website_audit.business_content import extract_scoped_pages

        base_url = normalize_base_url(authorized_website)
        crawl_result = crawl_scoped_website(authorized_website, page_limit=max_pages or 10,
                                             seed_urls=authorized_seed_urls)
        candidate_pages = extract_scoped_pages([*crawl_result.responses, *crawl_result.rejected])
    else:
        base_url = normalize_base_url(property_record.domain)
        crawl_result = crawl_website(
            property_record.domain,
            max_pages=max_pages or settings.WEBSITE_AUDIT_MAX_PAGES,
            candidate_pages=candidate_pages or settings.WEBSITE_AUDIT_CANDIDATE_PAGES,
            sample_pages=sample_pages or settings.WEBSITE_AUDIT_SAMPLE_PAGES,
        )
        candidate_pages = extract_audit_pages(
            crawl_result.responses,
            browser_enabled=(
                settings.WEBSITE_AUDIT_BROWSER_FALLBACK_ENABLED
                if browser_fallback_enabled is None
                else browser_fallback_enabled
            ),
            browser_timeout_ms=settings.WEBSITE_AUDIT_BROWSER_TIMEOUT_MS,
            browser_concurrency=settings.WEBSITE_AUDIT_BROWSER_CONCURRENCY,
            browser_fallback_limit=settings.WEBSITE_AUDIT_BROWSER_FALLBACK_LIMIT,
            shared_shell_browser_limit=sample_pages or settings.WEBSITE_AUDIT_SAMPLE_PAGES,
        )
    crawl_result.coverage.candidate_extraction_successes = sum(
        page.status_code is not None
        and 200 <= page.status_code < 300
        and bool(page.body_text)
        for page in candidate_pages
    )
    crawl_result.coverage.candidate_duplicate_fallbacks = sum(
        page.is_duplicate
        or "shared HTTP shell" in (page.extraction_failure_reason or "")
        for page in candidate_pages
    )
    pages = select_geo_important_pages(
        candidate_pages,
        audited_url=crawl_result.audited_url,
        homepage_url=crawl_result.homepage_url,
        homepage_links=crawl_result.homepage_links,
        sitemap_urls=crawl_result.sitemap_urls,
        limit=sample_pages or settings.WEBSITE_AUDIT_SAMPLE_PAGES,
    )
    crawl_result.coverage.selected_urls = len(pages)
    evidence_pages = [
        page for page in pages
        if not page.is_duplicate
        and page.status_code is not None
        and 200 <= page.status_code < 300
        and page.body_text
    ]

    crawl_note = None
    if authorized_website is not None:
        # Preserve attempted/duplicate/shell status without letting such pages
        # inflate the downstream evidence count.
        selected_ids = {id(page) for page in pages}
        pages.extend(page for page in candidate_pages if id(page) not in selected_ids
                     and (not page.body_text or page.is_duplicate))
        if len(evidence_pages) < 2:
            breakdown = ", ".join(f"{reason.replace('_', ' ')}: {count}"
                                  for reason, count in sorted(crawl_result.diagnostics.items()))
            crawl_note = (f"Scoped crawl admitted {len(evidence_pages)} distinct relevant HTML pages "
                          f"from {crawl_result.coverage.requested_urls} page attempts."
                          + (f" Capture limits: {breakdown}." if breakdown else ""))

    brand_understanding = analyze_brand_understanding(
        pages=evidence_pages,
        property_name=property_record.name,
        brand_name=property_record.brand_name,
    )
    scores = score_website(evidence_pages)
    recommendations = (
        build_recommendations(
            pages=evidence_pages,
            requested_urls=crawl_result.coverage.requested_urls,
            accepted_html_responses=crawl_result.coverage.accepted_html_responses,
            all_pages=pages,
        )
        if evidence_pages
        else []
    )

    return create_audit_record(
        db=db,
        property_id=property_record.id,
        base_url=base_url,
        brand_understanding=brand_understanding,
        scores=scores,
        pages=pages,
        recommendations=recommendations,
        crawl_coverage=crawl_result.coverage,
        error_message=crawl_note,
    )


def latest_website_audit(
    db: Session,
    property_id: int,
) -> WebsiteAudit | None:
    return get_latest_audit(db=db, property_id=property_id)


def website_audit(
    db: Session,
    property_id: int,
    audit_id: int,
) -> WebsiteAudit | None:
    return get_audit(db=db, property_id=property_id, audit_id=audit_id)


def serialize_audit(audit: WebsiteAudit, property_record: Property):
    strengths, weaknesses = build_findings(audit)
    website_profile = build_website_profile(audit)
    website_profile.pop("_evidence", None)
    has_render_provenance = any(
        page.extraction_method is not None for page in audit.pages
    )

    return {
        "id": audit.id,
        "property_id": property_record.id,
        "property_name": property_record.name,
        "website_url": audit.base_url,
        "last_audit": (
            audit.completed_at.isoformat()
            if audit.completed_at
            else audit.created_at.isoformat()
        ),
        "status": audit.status,
        "overall_geo_score": audit.overall_geo_score,
        "subscores": {
            "content_coverage": audit.content_coverage_score,
            "faq_coverage": audit.faq_coverage_score,
            "internal_linking": audit.internal_linking_score,
            "website_structure": audit.website_structure_score,
            "brand_clarity": audit.brand_clarity_score,
            "trust_signals": audit.trust_signals_score,
        },
        "brand_understanding": {
            "status": "completed",
            "items": [
                audit.brand_summary,
                f"Product: {audit.product_summary}",
                f"Audience: {audit.target_audience}",
                f"Use cases: {audit.primary_use_cases}",
                f"Value proposition: {audit.core_value_proposition}",
            ],
        },
        "website_profile": website_profile,
        "strategy_evidence_summary": aggregate_site_evidence(audit.pages),
        "crawl_coverage": {
            "inventory_source": audit.crawl_inventory_source or "legacy",
            "crawl_limit": audit.crawl_limit,
            "sample_page_limit": settings.WEBSITE_AUDIT_SAMPLE_PAGES,
            "candidate_page_limit": audit.candidate_page_limit
            or settings.WEBSITE_AUDIT_CANDIDATE_PAGES,
            "discovered_urls": audit.discovered_url_count or len(audit.pages),
            "candidate_urls": audit.candidate_url_count
            if audit.candidate_url_count is not None
            else audit.requested_url_count or len(audit.pages),
            "selected_urls": audit.selected_geo_page_count
            if audit.selected_geo_page_count is not None
            else len(audit.pages),
            "not_selected_due_to_sampling": max(
                (audit.discovered_url_count or len(audit.pages))
                - (audit.requested_url_count or len(audit.pages))
                - (audit.skipped_due_to_limit_count or 0),
                0,
            ),
            "requested_urls": audit.requested_url_count or len(audit.pages),
            "successful_responses": audit.successful_response_count
            if audit.successful_response_count is not None
            else sum(page.status_code == 200 for page in audit.pages),
            "accepted_html_responses": audit.accepted_html_response_count,
            "robots_txt_detected": (
                bool(audit.robots_txt_detected)
                if audit.robots_txt_detected is not None
                else None
            ),
            "sitemap_detected": (
                audit.crawl_inventory_source == "sitemap"
                if audit.crawl_inventory_source is not None
                else None
            ),
            "sitemap_url_count": audit.sitemap_url_count,
            "successful_extractions": audit.extraction_success_count,
            "http_extracted_pages": sum(
                page.extraction_method == "http" for page in audit.pages
            ) if has_render_provenance else None,
            "browser_extracted_pages": sum(
                page.extraction_method == "browser" for page in audit.pages
            ) if has_render_provenance else None,
            "extraction_failures": max(
                audit.candidate_url_count - (audit.extraction_success_count or 0),
                0,
            ) if audit.candidate_url_count is not None else (
                sum(page.extraction_method == "failed" for page in audit.pages)
                if has_render_provenance else None
            ),
            "unique_content_pages": audit.unique_content_count
            if audit.unique_content_count is not None
            else sum(not getattr(page, "is_duplicate", False) for page in audit.pages),
            "duplicate_fallback_responses": audit.duplicate_content_count or 0,
            "skipped_due_to_limit": audit.skipped_due_to_limit_count or 0,
            "truncated": bool(audit.skipped_due_to_limit_count),
            "sampling_applied": (
                (audit.discovered_url_count or len(audit.pages))
                > (audit.requested_url_count or len(audit.pages))
                + (audit.skipped_due_to_limit_count or 0)
            ),
            "analysis_status": audit.status,
        },
        "strengths": strengths,
        "weaknesses": weaknesses,
        "website_features": build_website_features(audit),
        "optimization_opportunities": build_optimization_opportunities(audit),
        "pages": [
            {
                "id": page.id,
                "url": page.url,
                "page_title": page.page_title,
                "meta_description": page.meta_description,
                "h1": page.h1,
                "status_code": page.status_code,
                "word_count": page.word_count,
                "internal_link_count": page.internal_link_count,
                "external_link_count": page.external_link_count,
                "content_sha256": page.content_sha256,
                "is_duplicate": page.is_duplicate,
                "duplicate_of_url": page.duplicate_of_url,
                "h2_count": page.h2_count,
                "h3_count": page.h3_count,
                "canonical_url": page.canonical_url,
                "schema_types": page.schema_types or [],
                "question_heading_count": page.question_heading_count,
                "detected_qa_pair_count": page.detected_qa_pair_count,
                "faq_like_heading_count": page.faq_like_heading_count,
                "faq_page_schema_detected": page.faq_page_schema_detected,
                "extraction_method": page.extraction_method,
                "extraction_failure_reason": page.extraction_failure_reason,
                "http_word_count": page.http_word_count,
                "browser_word_count": page.browser_word_count,
                "evidence": page.evidence_json or {},
                "content_family": page.content_family,
                "selection_reasons": page.selection_reasons or [],
                "geo_importance_rank": page.geo_importance_rank,
                "geo_importance_signals": page.geo_importance_signals or {},
            }
            for page in audit.pages
        ],
        "missing_pages": recommendation_items(audit, "missing_pages"),
        "missing_geo_topics": recommendation_items(audit, "missing_geo_topics"),
        "internal_linking_suggestions": recommendation_items(
            audit,
            "internal_linking_suggestions",
        ),
        "faq_opportunities": recommendation_items(audit, "faq_opportunities"),
        "content_recommendations": recommendation_items(
            audit,
            "content_recommendations",
        ),
    }


def recommendation_items(audit: WebsiteAudit, category: str) -> list[str]:
    return [
        format_recommendation(recommendation)
        for recommendation in audit.recommendations
        if recommendation.category == category
    ]


def format_recommendation(recommendation) -> str:
    evidence = (
        f" Evidence: {recommendation.evidence_url}"
        if recommendation.evidence_url
        else ""
    )

    return (
        f"[{recommendation.priority.upper()}] "
        f"{recommendation.title}: {recommendation.description}"
        f"{evidence}"
    )
