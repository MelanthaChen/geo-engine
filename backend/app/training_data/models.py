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


def immutable(*_):
    raise ValueError("Collection evidence and sealed versions are immutable")


for model in (CollectionResult, CollectionSnapshot, CollectionRecord, CollectionVersion):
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
event.listen(CollectionJob, "before_update", preserve_job_configuration)
event.listen(CollectionJob, "before_delete", immutable)


class CollectionOriginState(Base):
    __tablename__ = "geo_collection_origin_state"
    origin = Column(String(512), primary_key=True)
    cooldown_until = Column(DateTime(timezone=True), nullable=False)
