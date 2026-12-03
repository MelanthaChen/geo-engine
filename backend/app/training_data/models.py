from datetime import datetime, timezone
from uuid import uuid4

from sqlalchemy import Column, DateTime, ForeignKey, Integer, JSON, String, Text, UniqueConstraint, event, inspect
from app.core.database import Base


def now():
    return datetime.now(timezone.utc)


def uid():
    return str(uuid4())


class CollectionJob(Base):
    __tablename__ = "geo_collection_jobs"
    id = Column(String(36), primary_key=True, default=uid)
    fingerprint = Column(String(64), nullable=False, unique=True)
    config = Column(JSON, nullable=False)
    status = Column(String(24), nullable=False, default="queued", index=True)
    calls_used = Column(Integer, nullable=False, default=0)
    error = Column(Text)
    created_at = Column(DateTime(timezone=True), nullable=False, default=now)
    updated_at = Column(DateTime(timezone=True), nullable=False, default=now)


class CollectionQuestion(Base):
    __tablename__ = "geo_collection_questions"
    __table_args__ = (UniqueConstraint("job_id", "fingerprint", name="uq_geo_question"),)
    id = Column(Integer, primary_key=True)
    job_id = Column(String(36), ForeignKey("geo_collection_jobs.id"), nullable=False, index=True)
    text = Column(Text, nullable=False)
    fingerprint = Column(String(64), nullable=False)
    generation = Column(JSON, nullable=False)
    status = Column(String(24), nullable=False, default="pending", index=True)
    error = Column(Text)
    dispatched_at = Column(DateTime(timezone=True))
    collected_at = Column(DateTime(timezone=True))


class CollectionResult(Base):
    __tablename__ = "geo_collection_results"
    __table_args__ = (UniqueConstraint("question_id", "rank", name="uq_geo_result_rank"),)
    id = Column(Integer, primary_key=True)
    job_id = Column(String(36), ForeignKey("geo_collection_jobs.id"), nullable=False, index=True)
    question_id = Column(Integer, ForeignKey("geo_collection_questions.id"), nullable=False, index=True)
    rank = Column(Integer, nullable=False)
    url = Column(Text, nullable=False)
    url_hash = Column(String(64), nullable=False, index=True)
    evidence = Column(JSON, nullable=False)


class CollectionSnapshot(Base):
    __tablename__ = "geo_collection_snapshots"
    __table_args__ = (UniqueConstraint("job_id", "url_hash", name="uq_geo_snapshot_url"),)
    id = Column(String(36), primary_key=True, default=uid)
    job_id = Column(String(36), ForeignKey("geo_collection_jobs.id"), nullable=False, index=True)
    url_hash = Column(String(64), nullable=False)
    url = Column(Text, nullable=False)
    evidence = Column(JSON, nullable=False)
    content_hash = Column(String(64), nullable=False, index=True)


class CollectionRecord(Base):
    __tablename__ = "geo_collection_records"
    id = Column(Integer, primary_key=True)
    job_id = Column(String(36), ForeignKey("geo_collection_jobs.id"), nullable=False, index=True)
    result_id = Column(Integer, ForeignKey("geo_collection_results.id"), nullable=False, unique=True)
    snapshot_id = Column(String(36), ForeignKey("geo_collection_snapshots.id"), nullable=False)
    analysis = Column(JSON, nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False, default=now)


class CollectionVersion(Base):
    __tablename__ = "geo_collection_versions"
    id = Column(String(36), primary_key=True, default=uid)
    job_id = Column(String(36), ForeignKey("geo_collection_jobs.id"), nullable=False, index=True)
    fingerprint = Column(String(64), nullable=False, unique=True)
    max_record_id = Column(Integer, nullable=False)
    manifest = Column(JSON, nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False, default=now)


class CollectionAnswer(Base):
    __tablename__ = "geo_collection_answers"
    __table_args__ = (UniqueConstraint("question_id", "engine", "model_version", "attempt_number", name="uq_geo_answer_attempt"),)
    id = Column(String(36), primary_key=True, default=uid)
    job_id = Column(String(36), ForeignKey("geo_collection_jobs.id"), nullable=False, index=True)
    question_id = Column(Integer, ForeignKey("geo_collection_questions.id"), nullable=False, index=True)
    engine = Column(String(80), nullable=False)
    model_version = Column(String(160), nullable=False)
    status = Column(String(24), nullable=False, default="requesting", index=True)
    attempt_number = Column(Integer, nullable=False, default=1)
    answer_text = Column(Text)
    citations = Column(JSON, nullable=False, default=list)
    source_context = Column(JSON, nullable=False)
    prompt_version = Column(String(80), nullable=False)
    configuration = Column(JSON, nullable=False)
    generated_at = Column(DateTime(timezone=True))
    prompt_sha256 = Column(String(64), nullable=False)
    answer_sha256 = Column(String(64))
    source_context_sha256 = Column(String(64), nullable=False)
    provenance_sha256 = Column(String(64))
    error = Column(Text)
    created_at = Column(DateTime(timezone=True), nullable=False, default=now)


class CollectionCandidateLabel(Base):
    __tablename__ = "geo_collection_candidate_labels"
    __table_args__ = (UniqueConstraint("answer_id", "result_id", name="uq_geo_candidate_label"),)
    id = Column(String(36), primary_key=True, default=uid)
    job_id = Column(String(36), ForeignKey("geo_collection_jobs.id"), nullable=False, index=True)
    answer_id = Column(String(36), ForeignKey("geo_collection_answers.id"), nullable=False, index=True)
    result_id = Column(Integer, ForeignKey("geo_collection_results.id"), nullable=False, index=True)
    automatic_label = Column(String(24), nullable=False)
    attribution_status = Column(String(32), nullable=False)
    evidence = Column(JSON, nullable=False)
    provenance_sha256 = Column(String(64), nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False, default=now)


class CollectionCitation(Base):
    __tablename__ = "geo_collection_citations"
    __table_args__ = (UniqueConstraint("answer_id", "citation_index", name="uq_geo_answer_citation"),)
    id = Column(String(36), primary_key=True, default=uid)
    answer_id = Column(String(36), ForeignKey("geo_collection_answers.id"), nullable=False, index=True)
    citation_index = Column(Integer, nullable=False)
    reference_text = Column(Text, nullable=False)
    reference_type = Column(String(24), nullable=False)
    matched_result_id = Column(Integer, ForeignKey("geo_collection_results.id"))
    match_status = Column(String(24), nullable=False)
    answer_span = Column(Text)
    provenance_sha256 = Column(String(64), nullable=False)


class CollectionReviewEvent(Base):
    __tablename__ = "geo_collection_review_events"
    id = Column(Integer, primary_key=True)
    candidate_label_id = Column(String(36), ForeignKey("geo_collection_candidate_labels.id"), nullable=False, index=True)
    reviewer_id = Column(String(200), nullable=False)
    label = Column(String(24), nullable=False)
    note = Column(Text)
    evidence = Column(JSON, nullable=False, default=dict)
    provenance_sha256 = Column(String(64), nullable=False)
    reviewed_at = Column(DateTime(timezone=True), nullable=False, default=now)


def immutable(*_):
    raise ValueError("Collection evidence and sealed versions are immutable")


for model in (CollectionResult, CollectionSnapshot, CollectionRecord, CollectionVersion,
              CollectionCitation, CollectionCandidateLabel, CollectionReviewEvent):
    event.listen(model, "before_update", immutable)
    event.listen(model, "before_delete", immutable)


def preserve_query_identity(_mapper, _connection, target):
    for name in ("job_id", "text", "fingerprint", "generation"):
        if inspect(target).attrs[name].history.has_changes():
            raise ValueError("Question identity and generation evidence are immutable")


def preserve_job_configuration(_mapper, _connection, target):
    for name in ("fingerprint", "config", "created_at"):
        if inspect(target).attrs[name].history.has_changes():
            raise ValueError("Collection configuration is immutable")


event.listen(CollectionQuestion, "before_update", preserve_query_identity)
event.listen(CollectionQuestion, "before_delete", immutable)
event.listen(CollectionAnswer, "before_delete", immutable)


def preserve_answer_artifact(_mapper, _connection, target):
    if getattr(target, "_allow_evidence_finalize", False) and target.status == "complete":
        delattr(target, "_allow_evidence_finalize")
        return
    state = inspect(target)
    for name in ("job_id", "question_id", "engine", "model_version", "answer_text", "citations",
                 "source_context", "prompt_version", "configuration", "generated_at", "prompt_sha256",
                 "answer_sha256", "source_context_sha256", "provenance_sha256", "created_at"):
        if inspect(target).attrs[name].history.has_changes():
            raise ValueError("Generated answer evidence is immutable")


event.listen(CollectionAnswer, "before_update", preserve_answer_artifact)
event.listen(CollectionJob, "before_update", preserve_job_configuration)
event.listen(CollectionJob, "before_delete", immutable)


class CollectionOriginState(Base):
    __tablename__ = "geo_collection_origin_state"
    origin = Column(String(512), primary_key=True)
    cooldown_until = Column(DateTime(timezone=True), nullable=False)
