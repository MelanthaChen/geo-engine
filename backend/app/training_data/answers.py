"""Provider-neutral grounded answer generation and conservative citation matching."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import logging
import re
from typing import Protocol

import requests
from sqlalchemy.exc import IntegrityError

from app.core.config import settings
from app.training_data.models import (CollectionAnswer as Answer, CollectionCandidateLabel as CandidateLabel,
    CollectionCitation as Citation, CollectionQuestion as Question, CollectionRecord as Record,
    CollectionResult as Result, CollectionReviewEvent as ReviewEvent, CollectionSnapshot as Snapshot,
    now, uid)
from app.training_data.service import canonical_json
from app.training_data.extraction import normalize_url
from app.teacher_pipeline.provenance import provenance_hash

PROMPT_VERSION = "geo-citation-context-v1"
LABELS = {"cited", "uncited", "ambiguous", "unverified"}
logger = logging.getLogger(__name__)


class AnswerProvider(Protocol):
    engine: str
    model_version: str
    def generate(self, *, prompt: str, configuration: dict) -> dict: ...


@dataclass
class OllamaAnswerProvider:
    base_url: str = settings.OLLAMA_BASE_URL
    model_version: str = settings.GEO_TRAINING_ANSWER_MODEL
    engine: str = "ollama"

    def generate(self, *, prompt: str, configuration: dict) -> dict:
        request_payload = {
            "model": self.model_version, "messages": [{"role": "user", "content": prompt}], "stream": False,
            "think": False,
            "options": {"temperature": configuration.get("temperature", 0.2),
                "seed": configuration.get("seed", 1729),
                "num_ctx": configuration.get("num_ctx", 4096),
                "repeat_penalty": configuration.get("repeat_penalty", 1.15),
                "repeat_last_n": configuration.get("repeat_last_n", 128),
                "num_predict": configuration.get("max_output_tokens", 300)},
        }
        if configuration.get("json_mode", False):
            request_payload["format"] = "json"
        response = requests.post(f"{self.base_url.rstrip('/')}/api/chat", json=request_payload,
            timeout=(5, configuration.get("timeout_seconds", 600)))
        response.raise_for_status()
        payload = response.json()
        raw_output = ((payload.get("message") or {}).get("content") or "").strip()
        try:
            output = json.loads(raw_output or "{}")
        except json.JSONDecodeError:
            output = {"answer": raw_output, "citations": sorted(set(re.findall(r"\[(S\d+)\]", raw_output)))}
        if isinstance(output, dict) and isinstance(output.get("answer"), str) and not isinstance(output.get("citations"), list):
            output["citations"] = sorted(set(re.findall(r"\[(S\d+)\]", output["answer"])))
        if not isinstance(output, dict) or not isinstance(output.get("answer"), str) or not isinstance(output.get("citations"), list):
            raise ValueError("Ollama response did not match the citation JSON contract")
        if not output["answer"].strip():
            raise ValueError("Ollama returned an empty answer")
        output["_ollama_metrics"] = {key: payload.get(key) for key in (
            "total_duration", "load_duration", "prompt_eval_count", "prompt_eval_duration",
            "eval_count", "eval_duration") if payload.get(key) is not None}
        return output


def build_source_context(db, question: Question) -> list[dict]:
    rows = (db.query(Result, Record, Snapshot)
        .join(Record, Record.result_id == Result.id)
        .join(Snapshot, Snapshot.id == Record.snapshot_id)
        .filter(Result.question_id == question.id)
        .order_by(Result.rank, Result.id).all())
    context = []
    for result, record, snapshot in rows:
        extracted = (snapshot.evidence or {}).get("extracted") or {}
        text = extracted.get("main_content") or ""
        context.append({"source_id": f"S{result.rank}", "result_id": result.id, "rank": result.rank,
            "url": result.url, "domain": result.evidence.get("domain") or _domain(result.url),
            "title": result.evidence.get("title"), "retrieved_at": result.evidence.get("retrieved_at"),
            "snapshot_id": snapshot.id, "content_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
            "snapshot_evidence_sha256": snapshot.content_hash,
            "content": text, "content_truncated": len(text) > 5000,
            "geo_features": record.analysis})
    return context


def _domain(url: str) -> str | None:
    from urllib.parse import urlparse
    return urlparse(url).hostname


def make_prompt(query: str, sources: list[dict], *, source_char_limit: int = 800) -> str:
    evidence = [{key: source[key] for key in ("source_id", "url", "title", "content")}
                for source in sources]
    # Keep the prompt comfortably within small local models' context windows.
    # The full captured content remains in the immutable source context; only
    # this prompt view is bounded.
    source_char_limit = max(200, min(int(source_char_limit), 5000))
    evidence = [{**row, "content": row["content"][:source_char_limit]} for row in evidence]
    return ("Answer the question using only the provided retrieved sources. Cite every supported claim inline "
        "using the exact source marker [S<number>]. Return only JSON with keys answer (string) and citations "
        "(array of source marker strings actually cited in answer). Do not include a marker unless it appears "
        "inline in the answer. If unsupported, state that clearly.\nQUESTION: " + query +
        "\nSOURCES:\n" + json.dumps(evidence, ensure_ascii=False, sort_keys=True))


def match_citations(answer_text: str, declared_citations: list, sources: list[dict]) -> tuple[list[dict], dict[int, tuple[str, str]]]:
    """Match explicit source markers and exact candidate URLs; never infer from rank alone."""
    by_id = {item["source_id"]: item for item in sources}
    markers = re.findall(r"\[(S\d+)\]", answer_text)
    declared = [item for item in declared_citations if isinstance(item, str)]
    source_refs: list[tuple[str, str, str | None]] = []
    forced_ambiguous: set[int] = set()
    for marker in dict.fromkeys(markers):
        source_refs.append((marker, "marker", marker if marker in by_id else None))
    for raw_url in re.findall(r"https?://[^\s)\]>]+", answer_text):
        try:
            canonical = normalize_url(raw_url.rstrip(".,;"))
        except ValueError:
            source_refs.append((raw_url, "url", None))
            continue
        matches = [item for item in sources if _safe_normalized(item["url"]) == canonical]
        if len(matches) > 1:
            forced_ambiguous.update(item["result_id"] for item in matches)
        source_refs.append((canonical, "url", matches[0]["source_id"] if len(matches) == 1 else None))
    marker_set, declared_set = set(markers), set(declared)
    # Inline markers are direct answer evidence. The parallel JSON citations
    # field is provenance, but a missing or inconsistent declaration must not
    # invalidate an exact [S<n>] marker. Declaration-only sources stay
    # ambiguous below.
    valid_declaration = marker_set == declared_set and all(item in by_id for item in declared)
    has_unmatched_reference = any(source_id is None for _, _, source_id in source_refs)
    citations = []
    matches_by_result: dict[int, tuple[str, str]] = {}
    ambiguous_targets: set[int] = set()
    declared_targets = {by_id[item]["result_id"] for item in declared if item in by_id and item not in marker_set}
    for index, (reference, kind, source_id) in enumerate(source_refs):
        source = by_id.get(source_id) if source_id else None
        status = "matched" if source and (kind == "url" or kind == "marker") else (
            "ambiguous" if source_id is None or not valid_declaration else "unverified")
        if source and status == "matched":
            matches_by_result[source["result_id"]] = (status, reference)
        elif source and status == "ambiguous":
            ambiguous_targets.add(source["result_id"])
        citations.append({"citation_index": index, "reference_text": reference, "reference_type": kind,
            "matched_result_id": source["result_id"] if source and status == "matched" else None,
            "match_status": status, "answer_span": _marker_span(answer_text, reference, kind)})
    # Preserve model-declared citations that were not actually marked inline.
    # They are evidence about the model's response, but are not treated as
    # citations in the answer without a corresponding marker or exact URL.
    for item in dict.fromkeys(declared):
        if item in marker_set:
            continue
        citations.append({"citation_index": len(citations), "reference_text": item,
            "reference_type": "model_declared", "matched_result_id": None,
            "match_status": "unverified" if item in by_id else "ambiguous", "answer_span": None})
    # With no explicit citation evidence, absence is not proof of absence: the
    # model may have cited by title or omitted a marker, so leave it unverified.
    no_refs = not markers and not declared and not re.search(r"https?://", answer_text)
    for source in sources:
        if source["result_id"] in forced_ambiguous:
            label = "ambiguous"
            reason = "exact_url_matches_multiple_retrieved_candidates"
        elif source["result_id"] in matches_by_result:
            label = "cited"
            reason = "explicit_answer_marker_or_exact_candidate_url"
        elif source["result_id"] in ambiguous_targets:
            label = "ambiguous"
            reason = "answer_marker_conflicts_with_model_declared_citations"
        elif source["result_id"] in declared_targets:
            label = "ambiguous"
            reason = "model_declared_source_not_explicitly_cited_in_answer"
        elif not (source.get("content") or "").strip():
            label = "unverified"
            reason = "candidate_content_unavailable_for_citation_assessment"
        elif has_unmatched_reference:
            label = "ambiguous"
            reason = "answer_contains_a_reference_not_matched_to_a_retrieved_candidate"
        elif no_refs:
            label = "unverified"
            reason = "no_explicit_citation_evidence_to_distinguish_uncited_from_unextracted"
        elif source_refs and not has_unmatched_reference:
            label = "uncited"
            reason = "candidate_not_in_explicit_answer_citation_set"
        else:
            label = "unverified"
            reason = "citation_extraction_or_source_attribution_not_conclusive"
        matches_by_result[source["result_id"]] = (label, reason)
    return citations, matches_by_result


def _safe_normalized(url: str) -> str | None:
    try:
        return normalize_url(url)
    except ValueError:
        return None


def _marker_span(answer: str, reference: str, kind: str) -> str | None:
    if kind == "marker":
        match = re.search(r"[^.!?]*\[" + re.escape(reference) + r"\][^.!?]*[.!?]?", answer)
        return match.group(0).strip() if match else None
    return reference


def generate_answers(db, job_id: str, *, provider: AnswerProvider, configuration: dict | None = None,
                     question_ids: set[int] | list[int] | None = None) -> dict:
    configuration = configuration or {"seed": 1729, "temperature": 0, "prompt_version": PROMPT_VERSION}
    question_query = db.query(Question).filter_by(job_id=job_id, status="collected")
    if question_ids is not None:
        requested_ids = set(question_ids)
        if not requested_ids:
            return {"created": 0, "skipped": 0, "failed": 0,
                "answer_contexts": db.query(Answer).filter_by(job_id=job_id, status="complete").count()}
        question_query = question_query.filter(Question.id.in_(requested_ids))
    questions = question_query.order_by(Question.id).all()
    created = skipped = failed = 0
    for question in questions:
        prior = (db.query(Answer).filter_by(question_id=question.id, engine=provider.engine,
            model_version=provider.model_version).order_by(Answer.attempt_number.desc()).all())
        complete = next((row for row in prior if row.status == "complete"), None)
        if complete:
            skipped += 1
            continue
        for interrupted in (row for row in prior if row.status == "requesting"):
            interrupted.status = "uncertain"
            interrupted.error = "Interrupted during answer generation; not replayed automatically. Explicit retry creates a new attempt."
        if prior:
            db.commit()
        attempt_number = (max(row.attempt_number for row in prior) + 1) if prior else 1
        sources = build_source_context(db, question)
        prompt = make_prompt(question.text, sources,
            source_char_limit=configuration.get("source_char_limit", 800))
        prompt_hash = hashlib.sha256(prompt.encode()).hexdigest()
        source_hash = provenance_hash(sources)
        query_id = (question.generation or {}).get("query_id")
        answer_id = uid()
        prompt_version = configuration.get("prompt_version", PROMPT_VERSION)
        answer_row = Answer(id=answer_id, job_id=job_id, question_id=question.id, engine=provider.engine,
            model_version=provider.model_version, status="requesting", source_context=sources,
            attempt_number=attempt_number,
            citations=[], prompt_version=prompt_version,
            configuration=configuration, prompt_sha256=prompt_hash, source_context_sha256=source_hash,
            created_at=now())
        db.add(answer_row)
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            skipped += 1
            continue
        try:
            output = provider.generate(prompt=prompt, configuration=configuration)
            model_metrics = output.pop("_ollama_metrics", None)
            answer_text = output["answer"].strip()
            citations, labels = match_citations(answer_text, output["citations"], sources)
            answer_row._allow_evidence_finalize = True
            answer_row.answer_text = answer_text
            answer_row.citations = citations
            if model_metrics:
                answer_row.configuration = {**configuration, "inference_metrics": model_metrics}
            answer_row.status = "complete"
            answer_row.generated_at = datetime.now(timezone.utc)
            answer_row.answer_sha256 = hashlib.sha256(answer_text.encode()).hexdigest()
            answer_row.provenance_sha256 = provenance_hash({"job_id": job_id,
                "query_id": query_id, "engine": provider.engine,
                "model_version": provider.model_version, "prompt_version": prompt_version,
                "prompt_sha256": prompt_hash, "source_context_sha256": source_hash,
                "configuration": answer_row.configuration,
                "answer_sha256": answer_row.answer_sha256, "generated_at": answer_row.generated_at.isoformat()})
            db.flush()
            for source in sources:
                label, reason = labels[source["result_id"]]
                evidence = {"reason": reason, "source_id": source["source_id"],
                    "answer_sha256": answer_row.answer_sha256,
                    "citation_ids": [row["citation_index"] for row in citations if row.get("matched_result_id") == source["result_id"]]}
                db.add(CandidateLabel(id=uid(), job_id=job_id, answer_id=answer_row.id,
                    result_id=source["result_id"], automatic_label=label,
                    attribution_status="automated_unreviewed", evidence=evidence,
                    provenance_sha256=provenance_hash(evidence)))
            for citation in citations:
                db.add(Citation(id=uid(), answer_id=answer_row.id, provenance_sha256=provenance_hash(citation), **citation))
            db.commit()
            created += 1
        except Exception as exc:
            logger.exception("GEO local answer generation failed for answer id %s", answer_id)
            db.rollback()
            answer_row = db.get(Answer, answer_id)
            if answer_row and answer_row.status == "requesting":
                answer_row.status = "failed"
                answer_row.error = f"Answer generation failed ({type(exc).__name__}); retry requires explicit review."
                db.commit()
            failed += 1
    return {"created": created, "skipped": skipped, "failed": failed,
        "answer_contexts": db.query(Answer).filter_by(job_id=job_id, status="complete").count()}


def review_candidate(db, candidate_label_id: str, *, reviewer_id: str, label: str,
                     note: str | None = None, evidence: dict | None = None) -> ReviewEvent:
    if label not in LABELS:
        raise ValueError("Review label must be cited, uncited, ambiguous or unverified")
    if not reviewer_id.strip() or len(reviewer_id) > 200:
        raise ValueError("Authenticated reviewer identity is required")
    if note is not None and len(note) > 2000:
        raise ValueError("Review note must be 2,000 characters or fewer")
    if not (note or "").strip() and not evidence:
        raise ValueError("Provide a short review note or evidence reference")
    if len(canonical_json(evidence or {})) > 10000:
        raise ValueError("Review evidence must be 10,000 JSON characters or fewer")
    candidate = db.get(CandidateLabel, candidate_label_id)
    if candidate is None:
        raise LookupError("Candidate label not found")
    event = ReviewEvent(candidate_label_id=candidate.id, reviewer_id=reviewer_id, label=label,
        note=note, evidence=evidence or {}, reviewed_at=now(),
        provenance_sha256=provenance_hash({"candidate_label_id": candidate.id, "reviewer_id": reviewer_id,
            "label": label, "note": note, "evidence": evidence or {}, "automatic_label": candidate.automatic_label}))
    db.add(event)
    db.commit()
    return event


def current_review(db, candidate_label_id: str):
    return db.query(ReviewEvent).filter_by(candidate_label_id=candidate_label_id).order_by(ReviewEvent.id.desc()).first()


def answer_payload(db, answer: Answer, *, include_context: bool = True) -> dict:
    labels = db.query(CandidateLabel).filter_by(answer_id=answer.id).order_by(CandidateLabel.id).all()
    question = db.get(Question, answer.question_id)
    source_context = answer.source_context
    if not include_context:
        source_context = [{**item, "content": (item.get("content") or "")[:400],
            "content_truncated_for_list": len(item.get("content") or "") > 400} for item in source_context]
    output = {"id": answer.id, "job_id": answer.job_id, "question_id": answer.question_id,
        "attempt_number": answer.attempt_number,
        "query": {"query_id": (question.generation or {}).get("query_id"), "text": question.text},
        "engine": answer.engine, "model_version": answer.model_version, "status": answer.status,
        "answer": answer.answer_text, "citations": answer.citations, "source_context": source_context,
        "prompt_version": answer.prompt_version, "configuration": answer.configuration,
        "generated_at": answer.generated_at.isoformat().replace("+00:00", "Z") if answer.generated_at else None,
        "prompt_sha256": answer.prompt_sha256, "answer_sha256": answer.answer_sha256,
        "source_context_sha256": answer.source_context_sha256, "provenance_sha256": answer.provenance_sha256,
        "candidates": []}
    for row in labels:
        review = current_review(db, row.id)
        output["candidates"].append({"id": row.id, "result_id": row.result_id,
            "automatic_label": row.automatic_label, "label_source": "automated",
            "effective_label": review.label if review else row.automatic_label,
            "review_status": "reviewed" if review else "unreviewed",
            "review": {"reviewer_id": review.reviewer_id, "label": review.label, "note": review.note,
                       "evidence": review.evidence, "reviewed_at": review.reviewed_at.isoformat().replace("+00:00", "Z"),
                       "provenance_sha256": review.provenance_sha256} if review else None,
            "evidence": row.evidence, "provenance_sha256": row.provenance_sha256})
    return output


def review_queue(db, job_id: str, limit: int = 30) -> list[dict]:
    rows = (db.query(CandidateLabel, Result, Record, Snapshot)
        .join(Result, Result.id == CandidateLabel.result_id)
        .outerjoin(Record, Record.result_id == Result.id)
        .outerjoin(Snapshot, Snapshot.id == Record.snapshot_id)
        .filter(CandidateLabel.job_id == job_id).order_by(CandidateLabel.id).all())
    eligible = []
    for row, _result, _record, snapshot in rows:
        if current_review(db, row.id):
            continue
        extracted = (snapshot.evidence or {}).get("extracted") if snapshot else None
        content_unavailable = not (isinstance(extracted, dict) and str(extracted.get("main_content") or "").strip())
        priority = 0 if row.automatic_label == "ambiguous" or content_unavailable else 1
        sample = int(hashlib.sha256(row.id.encode()).hexdigest()[:8], 16) % 10
        if priority == 0 or sample == 0:
            reason = "candidate_content_unavailable" if content_unavailable else (
                "citation_attribution_ambiguous" if row.automatic_label == "ambiguous" else "representative_sample")
            eligible.append((priority, row.id, row, reason))
    eligible.sort(key=lambda value: (value[0], value[1]))
    return [{"id": row.id, "answer_id": row.answer_id, "result_id": row.result_id,
             "automatic_label": row.automatic_label, "evidence": row.evidence,
             "review_reason": reason, "provenance_sha256": row.provenance_sha256
             } for _, _, row, reason in eligible[:limit]]


def quality_summary(db, job_id: str) -> dict:
    rows = db.query(CandidateLabel).filter_by(job_id=job_id).all()
    auto: dict[str, int] = {}
    effective: dict[str, int] = {}
    reviewed = disagreements = 0
    for row in rows:
        auto[row.automatic_label] = auto.get(row.automatic_label, 0) + 1
        review = current_review(db, row.id)
        label = review.label if review else row.automatic_label
        effective[label] = effective.get(label, 0) + 1
        if review:
            reviewed += 1
            disagreements += review.label != row.automatic_label
    return {"candidate_count": len(rows), "automatic_labels": auto, "effective_labels": effective,
        "reviewed_count": reviewed, "unreviewed_count": len(rows) - reviewed,
        "automatic_human_disagreements": disagreements,
        "answer_contexts": db.query(Answer).filter_by(job_id=job_id, status="complete").count(),
        "review_queue_count": len(review_queue(db, job_id, limit=100000))}
