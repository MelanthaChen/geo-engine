from typing import Literal
from pydantic import BaseModel, Field

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, Response
from fastapi.responses import StreamingResponse
from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import get_db, SessionLocal, engine
from app.training_data import service
from app.training_data.models import (CollectionJob as Job, CollectionQuestion as Question,
    CollectionResult as Result, CollectionRecord as Record, CollectionVersion as Version,
    CollectionAnswer as AnswerModel, CollectionCandidateLabel, now)
from app.training_data.queries import CollectionConfig
from app.training_data.worker import drain_queue
from app.training_data.session_auth import COOKIE, SESSION_TTL_SECONDS, mint_session, require_session
from app.training_data import seeds
from app.training_data.answers import (OllamaAnswerProvider, answer_payload, generate_answers,
    quality_summary, review_candidate, review_queue)
import threading
from sqlalchemy import text as sql_text

_answer_local_lock = threading.Lock()
ANSWER_LOCK_ID = 771403218


class ReviewSubmission(BaseModel):
    label: Literal["cited", "uncited", "ambiguous", "unverified"]
    note: str | None = Field(default=None, max_length=2000)
    evidence: dict = Field(default_factory=dict)


class AnswerGenerationRequest(BaseModel):
    seed: int = 1729
    timeout_seconds: int = Field(default=600, ge=10, le=1800)

def session_guard(identity=Depends(require_session)):
    return identity


router = APIRouter(prefix="/api/v1/training-data", tags=["GEO Training Data"], dependencies=[Depends(session_guard)])
session_router = APIRouter(prefix="/api/v1/training-data", tags=["GEO Training Data"])


@session_router.get("/session")
def session_status(request: Request, response: Response):
    """Exchange a fresh, trusted proxy assertion for an HttpOnly browser session."""
    token, identity = mint_session(request)
    response.set_cookie(COOKIE, token, max_age=SESSION_TTL_SECONDS, httponly=True,
        secure=True, samesite="none", path="/api/v1/training-data")
    return identity


def require_job(db, job_id):
    job = db.get(Job, job_id)
    if job is None:
        raise HTTPException(404, "Collection not found")
    return job


def require_enabled(config):
    if not settings.GEO_TRAINING_COLLECTION_ENABLED:
        raise HTTPException(403, "Collection disabled. Set GEO_TRAINING_COLLECTION_ENABLED=true only when authorized to use paid search.")
    if not config.source_terms_reviewed:
        raise HTTPException(422, "Review provider and source reuse terms before collection")
    if not next(item for item in service.provider_options() if item["id"] == config.provider)["configured"]:
        raise HTTPException(422, "Selected search provider is not configured")


@router.get("/overview")
def overview(db: Session = Depends(get_db)):
    return {**service.overview(db), "providers": service.provider_options(),
            "enabled": settings.GEO_TRAINING_COLLECTION_ENABLED,
            "answer_generation_enabled": settings.GEO_TRAINING_ANSWER_GENERATION_ENABLED,
            "answer_engine": "ollama", "answer_model": settings.GEO_TRAINING_ANSWER_MODEL,
            "scope": "workspace-wide research collections"}


@router.get("/seeds/geo-bench/sample")
def geobench_seed_sample(count: int = Query(20, ge=1, le=1000), seed: int = 1729,
                         stratify_by: str = Query("category", max_length=80)):
    try:
        return seeds.stratified_sample(count=count, seed=seed, stratify_by=stratify_by)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.post("/preview")
def preview(config: CollectionConfig):
    try:
        return service.preview(config)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.post("/jobs")
def create(config: CollectionConfig, tasks: BackgroundTasks, db: Session = Depends(get_db)):
    if config.seed_ids:
        if not config.seed_terms_reviewed:
            raise HTTPException(422, "Review GEO-Bench source terms before importing benchmark seeds")
        available = {row["query_id"]: row for row in seeds.load_seeds()}
        missing = set(config.seed_ids) - set(available)
        if missing:
            raise HTTPException(422, "One or more GEO-Bench query IDs are not in the bundled seed dataset")
        selected = [available[identifier] for identifier in config.seed_ids]
        config = config.model_copy(update={"seed_questions": [row["query"] for row in selected],
            "seed_metadata": selected, "seed_dataset_version": seeds.DATASET_VERSION,
            "query_count": len(selected), "seed_sampling_seed": config.seed_sampling_seed})
    require_enabled(config)
    try:
        job = service.create_job(db, config)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    tasks.add_task(drain_queue)
    return service.serialize_job(db, job)


def _run_answer_generation(job_id: str, request: AnswerGenerationRequest):
    with _answer_local_lock:
        with engine.connect() as lock_connection:
            postgres = engine.dialect.name == "postgresql"
            if postgres:
                lock_connection.execute(sql_text("SELECT pg_advisory_lock(:key)"), {"key": ANSWER_LOCK_ID})
            try:
                with SessionLocal() as db:
                    result = generate_answers(db, job_id, provider=OllamaAnswerProvider(),
                        configuration={"seed": request.seed, "temperature": 0,
                            "timeout_seconds": request.timeout_seconds, "prompt_version": "geo-citation-context-v1"})
                    job = db.get(Job, job_id)
                    if job and job.status in {"completed", "failed", "paused"}:
                        service.seal_version(db, job_id)
                    return result
            finally:
                if postgres:
                    lock_connection.execute(sql_text("SELECT pg_advisory_unlock(:key)"), {"key": ANSWER_LOCK_ID})


@router.post("/jobs/{job_id}/answers/generate", status_code=202)
def generate_job_answers(job_id: str, tasks: BackgroundTasks,
                         request: AnswerGenerationRequest = AnswerGenerationRequest(),
                         db: Session = Depends(get_db)):
    if not settings.GEO_TRAINING_ANSWER_GENERATION_ENABLED:
        raise HTTPException(403, "Local answer generation is disabled by the server")
    job = require_job(db, job_id)
    if job.status not in {"completed", "failed", "paused"}:
        raise HTTPException(409, "Finish or pause candidate collection before answer generation")
    tasks.add_task(_run_answer_generation, job_id, request)
    return {"job_id": job_id, "status": "queued", "engine": "ollama", "model_version": settings.GEO_TRAINING_ANSWER_MODEL,
        "paid_api_calls": 0}


@router.get("/jobs/{job_id}/answers")
def answers(job_id: str, offset: int = Query(0, ge=0), limit: int = Query(25, ge=1, le=100),
            db: Session = Depends(get_db)):
    require_job(db, job_id)
    query = db.query(AnswerModel).filter_by(job_id=job_id)
    total = query.count()
    rows = query.order_by(AnswerModel.created_at.desc()).offset(offset).limit(limit).all()
    return {"total": total, "items": [answer_payload(db, row, include_context=False) for row in rows]}


@router.get("/answers/{answer_id}")
def answer_detail(answer_id: str, db: Session = Depends(get_db)):
    row = db.get(AnswerModel, answer_id)
    if row is None:
        raise HTTPException(404, "Answer context not found")
    return answer_payload(db, row)


@router.get("/jobs/{job_id}/review-queue")
def answers_review_queue(job_id: str, limit: int = Query(30, ge=1, le=200), db: Session = Depends(get_db)):
    require_job(db, job_id)
    return {"items": review_queue(db, job_id, limit), "quality": quality_summary(db, job_id)}


@router.get("/jobs/{job_id}/quality-summary")
def answers_quality_summary(job_id: str, db: Session = Depends(get_db)):
    require_job(db, job_id)
    return quality_summary(db, job_id)


@router.post("/candidate-labels/{candidate_label_id}/reviews")
def submit_candidate_review(candidate_label_id: str, submission: ReviewSubmission,
                            identity=Depends(session_guard), db: Session = Depends(get_db)):
    try:
        event = review_candidate(db, candidate_label_id, reviewer_id=str(identity["sub"]),
            label=submission.label, note=submission.note, evidence=submission.evidence)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    candidate = db.get(CollectionCandidateLabel, candidate_label_id)
    service.seal_version(db, candidate.job_id)
    return {"id": event.id, "candidate_label_id": candidate_label_id, "label": event.label,
        "reviewer_id": event.reviewer_id, "reviewed_at": event.reviewed_at,
        "provenance_sha256": event.provenance_sha256}


@router.get("/jobs")
def jobs(offset: int = Query(0, ge=0), limit: int = Query(20, ge=1, le=100), db: Session = Depends(get_db)):
    query = db.query(Job)
    return {"total": query.count(), "items": [service.serialize_job(db, job) for job in
            query.order_by(Job.created_at.desc(), Job.id).offset(offset).limit(limit).all()]}


@router.post("/jobs/{job_id}/{action}")
def action(job_id: str, action: Literal["pause", "resume"], tasks: BackgroundTasks, db: Session = Depends(get_db)):
    job = require_job(db, job_id)
    if action == "pause":
        # Conditional SQL prevents stale reads from overwriting terminal status.
        db.query(Job).filter(Job.id == job_id, Job.status.in_(["running", "queued"])).update(
            {"status": "paused", "updated_at": now()}, synchronize_session=False)
    else:
        require_enabled(CollectionConfig(**job.config))
        db.query(Job).filter(Job.id == job_id, Job.status.in_(["paused", "failed"])).update(
            {"status": "queued", "updated_at": now()}, synchronize_session=False)
        tasks.add_task(drain_queue)
    db.commit()
    db.refresh(job)
    return service.serialize_job(db, job)


@router.get("/questions")
def questions(job_id: str, q: str = Query("", max_length=200), status: str | None = None,
              offset: int = Query(0, ge=0), limit: int = Query(25, ge=1, le=100), db: Session = Depends(get_db)):
    require_job(db, job_id)
    query = db.query(Question).filter_by(job_id=job_id)
    if q:
        query = query.filter(Question.text.icontains(q, autoescape=True))
    if status:
        query = query.filter_by(status=status)
    return {"total": query.count(), "items": [{"id": row.id, "text": row.text, "generation": row.generation,
        "status": row.status, "error": row.error, "dispatched_at": row.dispatched_at, "collected_at": row.collected_at}
        for row in query.order_by(Question.id).offset(offset).limit(limit).all()]}


@router.get("/records")
def records(job_id: str, q: str = Query("", max_length=200), offset: int = Query(0, ge=0),
            limit: int = Query(25, ge=1, le=100), db: Session = Depends(get_db)):
    require_job(db, job_id)
    query = db.query(Record, Result, Question).join(Result, Record.result_id == Result.id).join(Question, Result.question_id == Question.id).filter(Record.job_id == job_id)
    if q:
        query = query.filter(or_(Question.text.icontains(q, autoescape=True), Result.url.icontains(q, autoescape=True)))
    return {"total": query.count(), "items": [{"id": record.id, "query": question.text, "url": result.url,
        "rank": result.rank, "provider": result.evidence["retrieval_provider"], "label": record.analysis["label"]}
        for record, result, question in query.order_by(Record.id).offset(offset).limit(limit).all()]}


@router.get("/records/{record_id}")
def record(record_id: int, db: Session = Depends(get_db)):
    row = db.get(Record, record_id)
    if row is None:
        raise HTTPException(404, "Record not found")
    return service.record_payload(db, row)


@router.post("/jobs/{job_id}/versions/seal")
def seal(job_id: str, db: Session = Depends(get_db)):
    require_job(db, job_id)
    try:
        version = service.seal_version(db, job_id)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"id": version.id, "manifest": version.manifest}


@router.get("/versions")
def versions(job_id: str, offset: int = Query(0, ge=0), limit: int = Query(25, ge=1, le=100), db: Session = Depends(get_db)):
    require_job(db, job_id)
    query = db.query(Version).filter_by(job_id=job_id)
    return {"total": query.count(), "items": [{"id": row.id, "created_at": row.created_at, "manifest": row.manifest}
        for row in query.order_by(Version.created_at.desc(), Version.id).offset(offset).limit(limit).all()]}


@router.get("/versions/{version_id}/export")
def export(version_id: str, format: Literal["jsonl", "research-jsonl", "csv", "manifest"] = "jsonl", db: Session = Depends(get_db)):
    version = db.get(Version, version_id)
    if version is None:
        raise HTTPException(404, "Dataset version not found")
    if format == "manifest":
        return {"dataset_version": version.id, "created_at": version.created_at, **version.manifest}
    def stream():
        # Own the session for the complete streaming lifetime, including disconnects.
        with SessionLocal() as export_db:
            yield from service.export_chunks(export_db, export_db.get(Version, version_id), format)
    return StreamingResponse(stream(), media_type="application/x-ndjson" if format in {"jsonl", "research-jsonl"} else "text/csv",
        headers={"Content-Disposition": f'attachment; filename="geo-{version_id}.{format}"'})
