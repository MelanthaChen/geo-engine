"""Train/evaluate the CPU citation baseline; synthetic mode is fixture-only."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

import joblib

from app.training_data.baseline import load_eligible_records, train_and_evaluate

FIXTURE = Path(__file__).resolve().parents[3] / "tests" / "fixtures" / "citation_pairs_synthetic.jsonl"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--input", type=Path)
    parser.add_argument("--synthetic-fixture", action="store_true")
    parser.add_argument("--seed", type=int, default=2027)
    parser.add_argument("--output-dir", type=Path, default=Path("artifacts/citation-baseline"))
    args = parser.parse_args()
    if args.synthetic_fixture and args.input:
        parser.error("Use either --input or --synthetic-fixture")
    source = args.input or (FIXTURE if args.synthetic_fixture else None)
    if source is None:
        parser.error("Provide a reviewed research-jsonl file with --input, or opt into --synthetic-fixture")
    records = load_eligible_records(source, allow_synthetic=args.synthetic_fixture)
    result = train_and_evaluate(records, seed=args.seed)
    args.output_dir.mkdir(parents=True, exist_ok=True)
    model_path = args.output_dir / "citation-logistic.joblib"
    joblib.dump({key: result[key] for key in ("model", "vectorizer", "scaler")}, model_path)
    metrics = {key: value for key, value in result.items() if key not in {"model", "vectorizer", "scaler"}}
    metrics["input_sha256"] = hashlib.sha256(source.read_bytes()).hexdigest()
    metrics["model_sha256"] = hashlib.sha256(model_path.read_bytes()).hexdigest()
    metrics["interpretation"] = ("Synthetic pipeline validation only; not research evidence." if args.synthetic_fixture
                                 else "Human-reviewed held-out research evaluation.")
    (args.output_dir / "metrics.json").write_text(json.dumps(metrics, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps(metrics, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
