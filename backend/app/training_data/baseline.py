"""Leakage-aware CPU citation-prediction baselines and evaluation."""
from __future__ import annotations

import hashlib
import json
import math
import random
import re
from collections import defaultdict
from pathlib import Path

import numpy as np
from scipy.sparse import csr_matrix, hstack
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import (average_precision_score, brier_score_loss, roc_auc_score,
    precision_score, recall_score)
from sklearn.preprocessing import StandardScaler


def load_eligible_records(path: Path, *, allow_synthetic: bool = False) -> list[dict]:
    records = []
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            if not line.strip():
                continue
            row = json.loads(line)
            source = row.get("label", {}).get("source")
            label = row.get("label", {}).get("effective")
            synthetic = row.get("source_mode") == "fixture" or row.get("dataset_kind") == "synthetic_fixture"
            if synthetic and not allow_synthetic:
                continue
            if source != "human_review" and not (synthetic and allow_synthetic):
                continue
            if label not in {"cited", "uncited"}:
                continue
            records.append(row)
    return records


def group_ids(records: list[dict]) -> list[str]:
    """Connected components in the query-domain graph prevent both kinds of leakage."""
    parent: dict[str, str] = {}
    def find(item):
        parent.setdefault(item, item)
        while parent[item] != item:
            parent[item] = parent[parent[item]]
            item = parent[item]
        return item
    def union(left, right):
        a, b = find(left), find(right)
        if a != b:
            parent[max(a, b)] = min(a, b)
    keys = []
    for index, row in enumerate(records):
        query = str((row.get("query") or {}).get("query_id") or (row.get("query") or {}).get("text") or f"row-{index}")
        domain = str((row.get("candidate") or {}).get("domain") or "unknown-domain")
        qkey, dkey = "q:" + query, "d:" + domain.casefold().rstrip(".")
        union(qkey, dkey)
        keys.append(qkey)
    return [find(key) for key in keys]


def split_by_query_domain(records: list[dict], *, seed: int = 2027) -> tuple[list[int], list[int], list[int]]:
    groups = group_ids(records)
    unique = sorted(set(groups))
    if len(unique) < 5:
        raise ValueError("Need at least five disconnected query-domain groups for train/validation/test splits")
    random.Random(seed).shuffle(unique)
    n_test = max(1, round(len(unique) * 0.2))
    n_val = max(1, round((len(unique) - n_test) * 0.125))
    test_groups = set(unique[:n_test])
    validation_groups = set(unique[n_test:n_test + n_val])
    train_groups = set(unique[n_test + n_val:])
    split = tuple([i for i, group in enumerate(groups) if group in selected]
        for selected in (train_groups, validation_groups, test_groups))
    if any(not rows for rows in split):
        raise ValueError("Query-domain grouping did not yield nonempty train/validation/test sets")
    return split


def _numeric_features(row: dict) -> list[float]:
    query = row.get("query") or {}
    candidate = row.get("candidate") or {}
    geo = candidate.get("geo_features") or {}
    content = candidate.get("content") or ""
    query_text = query.get("text") or ""
    query_tokens = set(re.findall(r"\w+", query_text.casefold()))
    page_tokens = set(re.findall(r"\w+", content.casefold()))
    faq = geo.get("faq") or {}
    citation = geo.get("citation_structure") or {}
    headings = geo.get("headings") or {}
    authorship = geo.get("declared_authorship") or {}
    return [float(candidate.get("original_rank") or 0),
        math.log1p(len(content)), float(len(query_tokens & page_tokens)) / max(1, len(query_tokens)),
        float(geo.get("word_count") or 0), float(headings.get("heading_count") or sum(
            (headings.get("counts") or {}).values())),
        float(faq.get("detected_qa_pair_count") or 0),
        float(citation.get("reference_like_link_count") or 0),
        float(bool(authorship.get("author_name")))]


def _text(row: dict) -> str:
    query = row.get("query") or {}
    candidate = row.get("candidate") or {}
    return "\n".join([query.get("text") or "", " ".join(query.get("tags") or []),
        candidate.get("title") or "", candidate.get("content") or ""])


def _ranking_metrics(records: list[dict], scores: np.ndarray, indices: list[int], k: int = 5) -> dict:
    by_query: dict[str, list[tuple[float, int]]] = defaultdict(list)
    for index in indices:
        query_id = str((records[index].get("query") or {}).get("query_id") or (records[index].get("query") or {}).get("text"))
        by_query[query_id].append((float(scores[index]), int(records[index]["label"]["effective"] == "cited")))
    recalls, ndcgs = [], []
    for rows in by_query.values():
        positives = sum(label for _, label in rows)
        if not positives:
            continue
        ranked = sorted(rows, key=lambda item: item[0], reverse=True)
        recalls.append(sum(label for _, label in ranked[:k]) / positives)
        dcg = sum(label / math.log2(rank + 2) for rank, (_, label) in enumerate(ranked[:k]))
        ideal = sorted((label for _, label in rows), reverse=True)[:k]
        idcg = sum(label / math.log2(rank + 2) for rank, label in enumerate(ideal))
        ndcgs.append(dcg / idcg if idcg else 0.0)
    return {f"recall_at_{k}": float(np.mean(recalls)) if recalls else None,
        f"ndcg_at_{k}": float(np.mean(ndcgs)) if ndcgs else None, "queries_evaluated": len(recalls)}


def train_and_evaluate(records: list[dict], *, seed: int = 2027) -> dict:
    if len(records) < 25:
        raise ValueError("At least 25 reviewed or explicit synthetic-fixture pairs are required")
    labels = np.array([int(row["label"]["effective"] == "cited") for row in records])
    if len(set(labels)) < 2:
        raise ValueError("Both cited and uncited target labels are required")
    train_idx, val_idx, test_idx = split_by_query_domain(records, seed=seed)
    if len(set(labels[train_idx])) < 2:
        raise ValueError("Training split needs both cited and uncited examples; add data or change the fixed split seed")
    vectorizer = TfidfVectorizer(ngram_range=(1, 2), min_df=1, max_features=30000, sublinear_tf=True)
    train_text = [_text(records[i]) for i in train_idx]
    train_sparse = vectorizer.fit_transform(train_text)
    all_sparse = vectorizer.transform([_text(row) for row in records])
    numeric = np.asarray([_numeric_features(row) for row in records], dtype=float)
    scaler = StandardScaler()
    numeric_train = scaler.fit_transform(numeric[train_idx])
    numeric_all = scaler.transform(numeric)
    features = hstack([all_sparse, csr_matrix(numeric_all)], format="csr")
    model = LogisticRegression(C=1.0, class_weight="balanced", max_iter=1000, random_state=seed)
    model.fit(features[train_idx], labels[train_idx])
    scores = model.predict_proba(features[test_idx])[:, 1]
    validation_scores = model.predict_proba(features[val_idx])[:, 1]
    thresholds = [step / 20 for step in range(2, 19)]
    threshold = max(thresholds, key=lambda candidate: _f1(labels[val_idx], validation_scores, candidate))
    predictions = (scores >= threshold).astype(int)
    test_labels = labels[test_idx]
    rank_score = np.array([-float(_numeric_features(row)[0]) for row in records])
    keyword_score = np.array([_numeric_features(row)[2] for row in records])
    result = {
        "experiment": "geo-citation-logistic-v1", "seed": seed,
        "dataset_kind": "synthetic_fixture" if any(row.get("dataset_kind") == "synthetic_fixture" or row.get("source_mode") == "fixture" for row in records) else "human_reviewed_real",
        "target": "effective human-reviewed candidate cited / uncited (synthetic labels only in fixture mode)",
        "counts": {"records": len(records), "train": len(train_idx), "validation": len(val_idx), "test": len(test_idx),
            "queries": len({(row.get("query") or {}).get("query_id") for row in records}),
            "domains": len({(row.get("candidate") or {}).get("domain") for row in records})},
        "splits": {"train_query_ids": sorted({(records[i].get("query") or {}).get("query_id") for i in train_idx}),
            "validation_query_ids": sorted({(records[i].get("query") or {}).get("query_id") for i in val_idx}),
            "test_query_ids": sorted({(records[i].get("query") or {}).get("query_id") for i in test_idx})},
        "metrics": {"logistic_regression": {"pr_auc": float(average_precision_score(test_labels, scores)),
                "roc_auc": float(roc_auc_score(test_labels, scores)) if len(set(test_labels)) > 1 else None,
                "precision": float(precision_score(test_labels, predictions, zero_division=0)),
                "recall": float(recall_score(test_labels, predictions, zero_division=0)),
                "brier": float(brier_score_loss(test_labels, scores)),
                "threshold_selected_on_validation": threshold,
                **_ranking_metrics(records, _scatter_scores(len(records), test_idx, scores), test_idx)},
            "keyword_overlap": _ranking_metrics(records, keyword_score, test_idx),
            "search_rank": _ranking_metrics(records, rank_score, test_idx)},
        "model": model, "vectorizer": vectorizer, "scaler": scaler,
    }
    return result


def _scatter_scores(size: int, indices: list[int], values: np.ndarray) -> np.ndarray:
    output = np.zeros(size, dtype=float)
    output[indices] = values
    return output


def _f1(labels, scores, threshold):
    predicted = scores >= threshold
    tp = int(np.sum(predicted & (labels == 1)))
    fp = int(np.sum(predicted & (labels == 0)))
    fn = int(np.sum((~predicted) & (labels == 1)))
    return 2 * tp / max(1, 2 * tp + fp + fn)
