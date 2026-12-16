from datetime import datetime, timezone

from sqlalchemy.orm import Session

from app.models.website_audit import WebsiteAudit
from app.models.website_audit_recommendation import WebsiteAuditRecommendation
from app.models.website_page import WebsitePage
from app.repositories.history_repository import create_history_event
from app.services.website_audit.analyzer import BrandUnderstanding
from app.services.website_audit.crawler import CrawlCoverage
from app.services.website_audit.extractor import PageExtract
from app.services.website_audit.recommendations import AuditRecommendation
from app.services.website_audit.scoring import AuditScores


def create_audit_record(
    db: Session,
    property_id: int,
    base_url: str,
    brand_understanding: BrandUnderstanding,
    scores: AuditScores,
    pages: list[PageExtract],
    recommendations: list[AuditRecommendation],
    crawl_coverage: CrawlCoverage,
    error_message: str | None = None,
) -> WebsiteAudit:
    now = datetime.now(timezone.utc)
    unique_pages = [
        page for page in pages
        if not page.is_duplicate
        and page.status_code is not None
        and 200 <= page.status_code < 300
        and page.body_text
    ]
    duplicate_count = (
        crawl_coverage.candidate_duplicate_fallbacks
        if crawl_coverage.candidate_urls
        else sum(page.is_duplicate for page in pages)
    )
    extraction_success_count = (
        crawl_coverage.candidate_extraction_successes
        if crawl_coverage.candidate_urls
        else sum(
            page.status_code is not None
            and 200 <= page.status_code < 300
            and bool(page.body_text)
            for page in pages
        )
    )
    audit_status = "completed" if unique_pages else "insufficient_analyzable_content"
    audit = WebsiteAudit(
        property_id=property_id,
        base_url=base_url,
        status=audit_status,
        error_message=error_message,
        brand_summary=brand_understanding.brand_summary,
        product_summary=brand_understanding.product_summary,
        target_audience=brand_understanding.target_audience,
        primary_use_cases=brand_understanding.primary_use_cases,
        core_value_proposition=brand_understanding.core_value_proposition,
        overall_geo_score=scores.overall_geo_score,
        content_coverage_score=scores.content_coverage_score,
        faq_coverage_score=scores.faq_coverage_score,
        internal_linking_score=scores.internal_linking_score,
        website_structure_score=scores.website_structure_score,
        brand_clarity_score=scores.brand_clarity_score,
        trust_signals_score=scores.trust_signals_score,
        crawl_inventory_source=crawl_coverage.inventory_source,
        crawl_limit=crawl_coverage.crawl_limit,
        discovered_url_count=crawl_coverage.discovered_urls,
        requested_url_count=crawl_coverage.requested_urls,
        successful_response_count=crawl_coverage.successful_responses,
        accepted_html_response_count=crawl_coverage.accepted_html_responses,
        robots_txt_detected=crawl_coverage.robots_txt_detected,
        sitemap_url_count=crawl_coverage.sitemap_url_count,
        extraction_success_count=extraction_success_count,
        unique_content_count=len(unique_pages),
        duplicate_content_count=duplicate_count,
        skipped_due_to_limit_count=crawl_coverage.skipped_due_to_limit,
        candidate_page_limit=crawl_coverage.candidate_page_limit,
        candidate_url_count=crawl_coverage.candidate_urls,
        selected_geo_page_count=crawl_coverage.selected_urls,
        completed_at=now,
    )

    db.add(audit)
    db.flush()

    for page in pages:
        db.add(
            WebsitePage(
                audit_id=audit.id,
                url=page.url,
                page_title=page.page_title,
                meta_description=page.meta_description,
                h1=page.h1,
                status_code=page.status_code,
                word_count=page.word_count,
                internal_link_count=page.internal_link_count,
                external_link_count=page.external_link_count,
                content_sha256=page.content_sha256,
                is_duplicate=page.is_duplicate,
                duplicate_of_url=page.duplicate_of_url,
                h2_count=page.h2_count,
                h3_count=page.h3_count,
                canonical_url=page.canonical_url,
                schema_types=list(page.schema_types),
                question_heading_count=page.question_heading_count,
                detected_qa_pair_count=page.detected_qa_pair_count,
                faq_like_heading_count=page.faq_like_heading_count,
                faq_page_schema_detected=page.faq_page_schema_detected,
                extraction_method=page.extraction_method,
                extraction_failure_reason=page.extraction_failure_reason,
                http_word_count=page.http_word_count,
                browser_word_count=page.browser_word_count,
                evidence_json=page.evidence,
                content_family=page.content_family,
                selection_reasons=list(page.selection_reasons),
                geo_importance_rank=page.geo_importance_rank,
                geo_importance_score=page.geo_importance_score,
                geo_importance_signals=page.geo_importance_signals,
            )
        )

    for recommendation in recommendations:
        db.add(
            WebsiteAuditRecommendation(
                audit_id=audit.id,
                category=recommendation.category,
                title=recommendation.title,
                description=recommendation.description,
                priority=recommendation.priority,
                evidence_url=recommendation.evidence_url,
                observed_evidence=recommendation.observed_evidence,
                affected_page_count=recommendation.affected_page_count,
                evaluated_page_count=recommendation.evaluated_page_count,
                why_it_matters=recommendation.why_it_matters,
                evidence_json={
                    "affected_urls": recommendation.affected_urls,
                    "suggested_strategy": recommendation.suggested_strategy,
                },
            )
        )

    db.commit()
    db.refresh(audit)

    create_history_event(
        db=db,
        event_type="audit_run",
        property_id=property_id,
        website_audit_id=audit.id,
        status="finished",
        summary=(
            "Website audit completed"
            if unique_pages
            else "Website crawl completed without analyzable content"
        ),
        details=(
            f"Discovered {crawl_coverage.discovered_urls} URLs, selected "
            f"{crawl_coverage.candidate_urls} candidate pages, selected "
            f"{crawl_coverage.selected_urls} important GEO pages, analyzed "
            f"{len(unique_pages)} unique pages, and identified "
            f"{len(recommendations)} candidate opportunities."
        ),
    )

    return audit


def get_latest_audit(
    db: Session,
    property_id: int,
) -> WebsiteAudit | None:
    return (
        db.query(WebsiteAudit)
        .filter(WebsiteAudit.property_id == property_id)
        .order_by(WebsiteAudit.created_at.desc())
        .first()
    )


def get_audit(
    db: Session,
    property_id: int,
    audit_id: int,
) -> WebsiteAudit | None:
    return (
        db.query(WebsiteAudit)
        .filter(
            WebsiteAudit.id == audit_id,
            WebsiteAudit.property_id == property_id,
        )
        .first()
    )
