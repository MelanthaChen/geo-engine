from typing import Literal

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, Response
from fastapi.responses import StreamingResponse
from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import get_db, SessionLocal
from app.training_data import service
from app.training_data.models import (CollectionJob as Job, CollectionQuestion as Question,
    CollectionResult as Result, CollectionRecord as Record, CollectionVersion as Version, now)
from app.training_data.queries import CollectionConfig
from app.training_data.worker import drain_queue
from app.training_data.session_auth import COOKIE, SESSION_TTL_SECONDS, mint_session, require_session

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
            "enabled": settings.GEO_TRAINING_COLLECTION_ENABLED, "scope": "workspace-wide research collections"}


@router.post("/preview")
def preview(config: CollectionConfig):
    try:
        return service.preview(config)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.post("/jobs")
def create(config: CollectionConfig, tasks: BackgroundTasks, db: Session = Depends(get_db)):
    require_enabled(config)
    try:
        job = service.create_job(db, config)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    tasks.add_task(drain_queue)
    return service.serialize_job(db, job)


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
def export(version_id: str, format: Literal["jsonl", "csv", "manifest"] = "jsonl", db: Session = Depends(get_db)):
    version = db.get(Version, version_id)
    if version is None:
        raise HTTPException(404, "Dataset version not found")
    if format == "manifest":
        return {"dataset_version": version.id, "created_at": version.created_at, **version.manifest}
    def stream():
        # Own the session for the complete streaming lifetime, including disconnects.
        with SessionLocal() as export_db:
            yield from service.export_chunks(export_db, export_db.get(Version, version_id), format)
    return StreamingResponse(stream(), media_type="application/x-ndjson" if format == "jsonl" else "text/csv",
        headers={"Content-Disposition": f'attachment; filename="geo-{version_id}.{format}"'})
