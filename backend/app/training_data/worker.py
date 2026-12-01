"""Single bounded collector on the existing database, with no external queue.

Run `python -m app.training_data.worker` for startup recovery / queued work.
API starts the same drain function in its existing background-task mechanism.
"""
import threading
import logging
from contextlib import asynccontextmanager
from sqlalchemy import text
from app.core.config import settings
from app.core.database import SessionLocal, engine
from app.training_data.extraction import PolicyFetcher
from app.training_data.models import CollectionJob, CollectionVersion
from app.training_data.queries import CollectionConfig
from app.training_data.service import process_job, search_provider

_local_lock = threading.Lock()
LOCK_ID = 771403217


def drain_queue():
    if not settings.GEO_TRAINING_COLLECTION_ENABLED or not _local_lock.acquire(blocking=False):
        return
    try:
        # A dedicated connection holds the session advisory lock across commits.
        # Serializing all collection work also bounds cross-job source requests.
        with engine.connect() as lock_connection:
            postgres = engine.dialect.name == "postgresql"
            if postgres and not lock_connection.execute(text("SELECT pg_try_advisory_lock(:key)"), {"key": LOCK_ID}).scalar():
                return
            try:
                with SessionLocal() as db:
                    while True:
                        job = db.query(CollectionJob).filter(CollectionJob.status.in_(["queued", "running"])).order_by(CollectionJob.created_at).first()
                        if job is None:
                            job = db.query(CollectionJob).outerjoin(CollectionVersion, CollectionVersion.job_id == CollectionJob.id).filter(CollectionJob.status == "completed", CollectionVersion.id.is_(None)).order_by(CollectionJob.created_at).first()
                        if job is None:
                            break
                        config = CollectionConfig(**job.config)
                        process_job(db, job.id, provider=search_provider(config.provider), fetcher=PolicyFetcher(config))
            finally:
                if postgres:
                    lock_connection.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": LOCK_ID})
    finally:
        _local_lock.release()


def poll_queue(stop):
    while not stop.is_set():
        try:
            drain_queue()
        except Exception:
            logging.getLogger(__name__).exception("GEO collection queue recovery failed")
        stop.wait(5)


@asynccontextmanager
async def collection_lifespan(_app):
    # Reuse the API process and database. The gate is checked before any work;
    # polling closes the race between concurrent enqueue and a draining worker.
    stop = threading.Event()
    thread = None
    if settings.GEO_TRAINING_COLLECTION_ENABLED:
        thread = threading.Thread(target=poll_queue, args=(stop,), daemon=True, name="geo-collection")
        thread.start()
    try:
        yield
    finally:
        stop.set()


if __name__ == "__main__":
    drain_queue()
