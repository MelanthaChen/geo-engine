"""Reproducible, read-only GEO-Bench query seed selection."""
from __future__ import annotations

import hashlib
import json
import random
import re
import unicodedata
from collections import defaultdict
from pathlib import Path

DATASET_VERSION = "geo-bench-test-v1"
DATA_PATH = Path(__file__).resolve().parents[2] / "experiment_dataset" / "geo_bench" / "test.jsonl"
RESEARCHER_SEED_PATH = Path(__file__).resolve().parent / "data" / "researcher_authored_wiki_pilot_v1.json"
INTENT_TAGS = {"informational", "comparison", "commercial", "transactional", "navigational", "how_to", "troubleshooting"}


def normalize_query(text: str) -> str:
    value = unicodedata.normalize("NFKC", str(text)).casefold()
    return " ".join(re.findall(r"[\w]+", value, flags=re.UNICODE))


def stable_query_id(text: str) -> str:
    return "geobench_" + hashlib.sha256(normalize_query(text).encode("utf-8")).hexdigest()[:24]


def load_researcher_seed_set(path: Path = RESEARCHER_SEED_PATH) -> dict:
    """Load a fixed, locally authored seed set without consulting GEO-Bench."""
    payload = json.loads(path.read_text(encoding="utf-8"))
    seed_set_id = str(payload["seed_set_id"])
    items, seen = [], set()
    for item in payload.get("items", []):
        query = str(item.get("query") or "").strip()
        normalized = normalize_query(query)
        if not normalized or normalized in seen:
            raise ValueError("Researcher seed set contains an empty or duplicate query")
        seen.add(normalized)
        items.append({"query": query, "query_id": "researcher_" + hashlib.sha256(normalized.encode()).hexdigest()[:24],
            "category": str(item.get("category") or "general"), "intent": str(item.get("intent") or "informational"),
            "source": "researcher_authored", "license": payload.get("license_note"),
            "provenance": {"seed_set_id": seed_set_id, "source": "researcher_authored",
                "authorship": payload.get("authorship"), "authored_for": payload.get("authored_for"),
                "seed_set_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                "third_party_query_dataset": None}})
    if not items:
        raise ValueError("Researcher seed set is empty")
    return {"seed_set_id": seed_set_id, "items": items, "authorship": payload.get("authorship"),
        "license_note": payload.get("license_note"),
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}


def load_seeds(path: Path = DATA_PATH) -> list[dict]:
    merged: dict[str, dict] = {}
    with path.open(encoding="utf-8") as handle:
        for row_number, line in enumerate(handle, 1):
            if not line.strip():
                continue
            row = json.loads(line)
            query = str(row.get("query") or "").strip()
            normalized = normalize_query(query)
            if not normalized:
                continue
            key = stable_query_id(query)
            tags = sorted({str(tag).strip().casefold() for tag in (row.get("tags") or []) if str(tag).strip()})
            sources = row.get("sources") or []
            valid_sources = [source for source in sources[:5]
                if str(source.get("url") or "").strip() and str(source.get("cleaned_text") or source.get("raw_text") or "").strip()]
            complete = len(sources) >= 5 and len(valid_sources) == 5
            if key not in merged:
                merged[key] = {"query_id": key, "query": query, "normalized_query": normalized,
                    "tags": tags, "category": _primary_category(tags), "row_numbers": [],
                    "source_urls": [], "source_contents": [], "source_sugg_idxs": [],
                    "complete_source_set": complete, "dataset": DATASET_VERSION}
            item = merged[key]
            item["row_numbers"].append(row_number)
            item["tags"] = sorted(set(item["tags"]) | set(tags))
            item["category"] = _primary_category(item["tags"])
            item["complete_source_set"] = item["complete_source_set"] or complete
            item["source_urls"].extend(str(source.get("url") or "").strip() for source in sources[:5] if source.get("url"))
            # Keep only source references in seed metadata; source full text is retained
            # in the read-only benchmark file and is not copied into paid collection jobs.
            item["source_sugg_idxs"].append(row.get("sugg_idx"))
    output = list(merged.values())
    for item in output:
        item["row_numbers"] = sorted(set(item["row_numbers"]))
        item["source_urls"] = list(dict.fromkeys(item["source_urls"]))
        item["source_sugg_idxs"] = sorted({idx for idx in item["source_sugg_idxs"] if isinstance(idx, int)})
        item["provenance"] = {"dataset": "GEO-Bench", "dataset_version": DATASET_VERSION,
            "split": "test", "row_numbers": item["row_numbers"],
            "sugg_idx_semantics": "benchmark suggested-source index; never an AI citation label"}
    return sorted(output, key=lambda item: item["query_id"])


def _primary_category(tags: list[str]) -> str:
    return next((tag for tag in tags if tag in INTENT_TAGS), "other")


def stratified_sample(*, count: int, seed: int, stratify_by: str = "category", path: Path = DATA_PATH) -> dict:
    if not 1 <= count <= 1000:
        raise ValueError("Seed sample count must be from 1 to 1000")
    rows = load_seeds(path)
    if count > len(rows):
        raise ValueError(f"Only {len(rows)} unique GEO-Bench queries are available")
    groups: dict[str, list[dict]] = defaultdict(list)
    for row in rows:
        if stratify_by == "category":
            group = row["category"]
        elif stratify_by == "none":
            group = "all"
        else:
            group = stratify_by if stratify_by in row["tags"] else "other"
        groups[group].append(row)
    rng = random.Random(seed)
    for group_rows in groups.values():
        rng.shuffle(group_rows)
    selected: list[dict] = []
    group_names = sorted(groups)
    # Round-robin allocation prevents the largest tag group from dominating.
    while len(selected) < count:
        progressed = False
        rng.shuffle(group_names)
        for group in group_names:
            if groups[group]:
                row = groups[group].pop()
                selected.append({**row, "sample_stratum": group})
                progressed = True
                if len(selected) == count:
                    break
        if not progressed:
            break
    return {"dataset": "GEO-Bench", "dataset_version": DATASET_VERSION, "seed": seed,
        "stratify_by": stratify_by, "requested_count": count,
        "available_unique_queries": len(rows), "items": selected}
