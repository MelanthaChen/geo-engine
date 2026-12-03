"""Create an immutable, deterministic label overlay and human review batches.

Example (local pilot only):
  PYTHONPATH=backend APP_ENV=test DATABASE_URL=... OPENAI_API_KEY=local \
    python3 backend/app/training_data/scripts/reassess_pilot_labels.py \
      --bundle-dir "/path/to/geo-wiki-cumulative-300-..." --output-dir "/path/to/reassessment"

This command is read-only against PostgreSQL. It never calls a search provider
or model, and it never edits original answer, label, review, or version rows.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[4]
if str(ROOT / "backend") not in sys.path:
    sys.path.insert(0, str(ROOT / "backend"))

from app.core.database import SessionLocal
from app.teacher_pipeline.provenance import canonical_json, provenance_hash
from app.training_data.models import CollectionAnswer, CollectionCandidateLabel
from app.training_data.reassessment import PARSER_VERSION, reassess_answer, sha256_file, stable_reassessment_id


def write_jsonl(path: Path, rows: list[dict]) -> dict:
    payload = "".join(canonical_json(row) + "\n" for row in rows).encode("utf-8")
    path.write_bytes(payload)
    return {"rows": len(rows), "bytes": len(payload), "sha256": hashlib.sha256(payload).hexdigest()}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--bundle-dir", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--no-citation-review-sample", type=int, default=60)
    args = parser.parse_args()
    original_path = args.bundle_dir / "research_dataset.jsonl"
    parent_manifest_path = args.bundle_dir / "manifest.json"
    if not original_path.is_file() or not parent_manifest_path.is_file():
        parser.error("bundle directory must contain research_dataset.jsonl and manifest.json")
    parent_manifest = json.loads(parent_manifest_path.read_text(encoding="utf-8"))
    parent_manifest_sha = parent_manifest["manifest_sha256"]
    if sha256_file(original_path) != parent_manifest["files"]["research_dataset.jsonl"]["sha256"]:
        parser.error("input research dataset does not match its parent manifest hash")

    db = SessionLocal()
    try:
        overlay: dict[tuple, dict] = {}
        for answer in db.query(CollectionAnswer).filter_by(status="complete").order_by(CollectionAnswer.created_at, CollectionAnswer.id):
            if not answer.source_context:
                continue
            revised = reassess_answer(answer.answer_text or "", answer.source_context)
            label_rows = db.query(CollectionCandidateLabel).filter_by(answer_id=answer.id).all()
            for label_row in label_rows:
                item = revised.get(label_row.result_id)
                if item is None:
                    raise RuntimeError(f"No reassessment for result {label_row.result_id}")
                key = (answer.job_id, answer.model_version, answer.answer_sha256, label_row.result_id)
                overlay[key] = {"original_label_id": label_row.id,
                    "original_label": label_row.automatic_label,
                    "reassessed_label": item["automatic_label"], "reason": item["reason"],
                    "citation_evidence": item["citation_evidence"],
                    "answer_sha256": answer.answer_sha256,
                    "source_context_sha256": answer.source_context_sha256,
                    "parser_version": PARSER_VERSION}
        original_rows = [json.loads(line) for line in original_path.read_text(encoding="utf-8").splitlines() if line]
        if len(original_rows) != int(parent_manifest["candidate_rows"]):
            parser.error("research dataset row count does not match parent manifest")
        transitions = []
        transition_counts = Counter()
        corrected_counts = Counter()
        before_counts = Counter()
        for row in original_rows:
            key = (row["dataset_id"], row["answer"]["model_version"], row["answer"]["answer_sha256"], row["candidate"]["result_id"])
            change = overlay.get(key)
            if change is None:
                raise RuntimeError(f"Missing reassessment for candidate key {key}")
            before_counts[change["original_label"]] += 1
            corrected_counts[change["reassessed_label"]] += 1
            if change["original_label"] != change["reassessed_label"]:
                transition_counts[(change["original_label"], change["reassessed_label"])] += 1
                transitions.append({"answer_sha256": change["answer_sha256"],
                    "result_id": row["candidate"]["result_id"], "from": change["original_label"],
                    "to": change["reassessed_label"], "reason": change["reason"]})
        transitions.sort(key=lambda r: (r["answer_sha256"], r["result_id"]))
        version_id = stable_reassessment_id(parent_manifest_sha, transitions)

        reassessed_rows = []
        review_by_kind: dict[str, list[dict]] = defaultdict(list)
        no_citation_groups: dict[tuple, list[dict]] = defaultdict(list)
        for row in original_rows:
            key = (row["dataset_id"], row["answer"]["model_version"], row["answer"]["answer_sha256"], row["candidate"]["result_id"])
            change = overlay[key]
            row = dict(row)
            original_record_hash = row.pop("record_sha256")
            row["dataset_version"] = version_id
            row["label"] = {**row["label"],
                "reassessed_automatic": change["reassessed_label"],
                "reassessment_parser_version": PARSER_VERSION,
                "reassessment_reason": change["reason"],
                "reassessment_citation_evidence": change["citation_evidence"],
                "original_automatic_label": change["original_label"],
                "original_record_sha256": original_record_hash}
            row["record_sha256"] = provenance_hash(row)
            reassessed_rows.append(row)
            if change["original_label"] == "ambiguous" or change["reassessed_label"] == "ambiguous":
                review_by_kind["ambiguous"].append(row)
            if change["reassessed_label"] == "cited":
                review_by_kind["positive"] .append(row)
            if change["reason"] == "candidate_content_unavailable_for_citation_assessment":
                review_by_kind["content_unavailable"].append(row)
            if change["reason"] == "no_explicit_citation_evidence_to_distinguish_uncited_from_unextracted":
                has_content = bool((row["candidate"].get("content") or "").strip())
                group = (row["answer"]["model_version"], "content_available" if has_content else "content_missing")
                no_citation_groups[group].append(row)

        sample_size = max(0, args.no_citation_review_sample)
        sample = []
        groups = sorted(no_citation_groups)
        if sample_size and groups:
            base, extra = divmod(sample_size, len(groups))
            for index, group in enumerate(groups):
                bucket = sorted(no_citation_groups[group], key=lambda row: hashlib.sha256(
                    f"{row['answer']['answer_sha256']}:{row['candidate']['result_id']}".encode()).hexdigest())
                sample.extend(bucket[:min(len(bucket), base + (index < extra))])
        transitions_digest = provenance_hash(transitions)
        args.output_dir.mkdir(parents=True, exist_ok=True)
        files = {
            "reassessed_research_dataset.jsonl": write_jsonl(args.output_dir / "reassessed_research_dataset.jsonl", reassessed_rows),
            "review_batch_01_ambiguous.jsonl": write_jsonl(args.output_dir / "review_batch_01_ambiguous.jsonl", review_by_kind["ambiguous"]),
            "review_batch_02_positive_examples.jsonl": write_jsonl(args.output_dir / "review_batch_02_positive_examples.jsonl", review_by_kind["positive"]),
            "review_batch_03_no_explicit_citation_sample.jsonl": write_jsonl(args.output_dir / "review_batch_03_no_explicit_citation_sample.jsonl", sample),
            "review_batch_04_content_unavailable.jsonl": write_jsonl(args.output_dir / "review_batch_04_content_unavailable.jsonl", review_by_kind["content_unavailable"]),
        }
        manifest = {
            "schema_version": "geo-citation-label-reassessment-v1",
            "dataset_version": version_id,
            "parent_dataset_version": parent_manifest["dataset_version"],
            "parent_manifest_sha256": parent_manifest_sha,
            "parent_research_dataset_sha256": parent_manifest["files"]["research_dataset.jsonl"]["sha256"],
            "candidate_rows": len(reassessed_rows),
            "answer_contexts": parent_manifest["complete_answer_contexts"],
            "parser_version": PARSER_VERSION,
            "reassessment_is_overlay": True,
            "original_answers_and_label_rows_mutated": False,
            "automatic_labels_are_human_reviewed": False,
            "paid_api_spend_usd": 0,
            "model_regeneration_or_retrieval": False,
            "original_labels": dict(sorted(before_counts.items())),
            "reassessed_labels": dict(sorted(corrected_counts.items())),
            "changed_label_count": len(transitions),
            "label_transitions": {f"{source}_to_{target}": count for (source, target), count in sorted(transition_counts.items())},
            "transition_sha256": transitions_digest,
            "review_batches": {name: meta for name, meta in files.items() if name.startswith("review_batch_")},
            "files": files,
        }
        manifest["manifest_sha256"] = provenance_hash(manifest)
        (args.output_dir / "manifest.json").write_text(canonical_json(manifest) + "\n", encoding="utf-8")
        print(json.dumps({"dataset_version": version_id, "original_labels": dict(before_counts),
            "reassessed_labels": dict(corrected_counts), "changed_labels": len(transitions),
            "files": files, "manifest_sha256": manifest["manifest_sha256"]}, sort_keys=True))
    finally:
        db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
