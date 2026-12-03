"""Generate parser-ready synthetic exports offline, in an in-memory database.

APP_ENV=test DATABASE_URL=sqlite:// OPENAI_API_KEY=offline PYTHONPATH=. \
  python scripts/export_training_data_fixture.py
"""
import json
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.ge.search_provider import RetrievedDocument
from app.training_data.extraction import PolicyFetcher
from app.training_data.models import Base, CollectionVersion, now
from app.training_data.queries import CollectionConfig
from app.training_data.service import create_job, process_job, export_chunks

ROOT = Path(__file__).resolve().parents[2]


class OfflineFixtureSearch:
    provider_id = "fixture-search-no-live-rank"

    def search(self, query, top_k, **kwargs):
        return [RetrievedDocument(rank=2, title="Synthetic solar guide fixture", url="https://example.org/solar",
            plain_text="", snippet="Synthetic snippet; not an actual provider result", retrieval_provider=self.provider_id,
            retrieved_at=now(), provider_metadata={"fixture": True, "warning": "Rank is a test fixture, not measured search ranking"})]


def build(db):
    config = CollectionConfig(topic="solar panels", query_count=3, max_search_calls=3)
    html = (ROOT / "backend/tests/fixtures/geo_collection_page.html").read_bytes()
    def get(url):
        return (200, {}, b"User-agent: *\nAllow: /") if url.endswith("/robots.txt") else (200, {"Content-Type": "text/html"}, html)
    job = create_job(db, config)
    process_job(db, job.id, provider=OfflineFixtureSearch(), fetcher=PolicyFetcher(
        config, get=get, sleep=lambda _: None, load_cooldown=lambda _: 0,
        persist_cooldown=lambda *_: None,
    ), sleep=lambda _: None)
    return db.query(CollectionVersion).filter_by(job_id=job.id).one()


def main():
    engine = create_engine("sqlite://")
    tables = [table for table in Base.metadata.sorted_tables if table.name.startswith("geo_collection_")]
    Base.metadata.create_all(engine, tables=tables)
    with patch("socket.socket.connect", side_effect=AssertionError("Offline fixture only")), Session(engine) as db:
        version = build(db)
        target = ROOT / "docs/examples"
        for format in ("jsonl", "csv"):
            with (target / f"geo_collection_sample.{format}").open("w") as output:
                for chunk in export_chunks(db, version, format):
                    output.write(chunk)
        (target / "geo_collection_sample.manifest.json").write_text(json.dumps({"dataset_version": version.id, **version.manifest}, ensure_ascii=False, indent=2) + "\n")
        print(f"Exported {version.manifest['record_count']} synthetic records; no network or paid APIs.")


if __name__ == "__main__":
    main()
