"""Deterministic re-reading of immutable answer evidence for pilot recovery."""
from __future__ import annotations

import hashlib

from app.teacher_pipeline.provenance import provenance_hash
from app.training_data.answers import match_citations

PARSER_VERSION = "inline-source-marker-reassessment-v1"


def reassess_answer(answer_text: str, sources: list[dict]) -> dict[int, dict]:
    """Return a non-mutating label overlay derived from stored answer text.

    The answer's inline markers and exact candidate URLs are the evidence. The
    older persisted citation objects are intentionally not used as parser input:
    they contain the old parser's status and may not preserve the model's raw
    parallel JSON citation field.
    """
    citations, labels = match_citations(answer_text or "", [], sources)
    citation_by_result: dict[int, list[dict]] = {}
    for citation in citations:
        result_id = citation.get("matched_result_id")
        if result_id is not None:
            citation_by_result.setdefault(result_id, []).append(citation)
    return {
        result_id: {
            "automatic_label": label,
            "reason": reason,
            "citation_evidence": citation_by_result.get(result_id, []),
            "parser_version": PARSER_VERSION,
        }
        for result_id, (label, reason) in labels.items()
    }


def stable_reassessment_id(parent_manifest_sha256: str, transitions: list[dict]) -> str:
    """Stable identifier for the overlay version; has no wall-clock inputs."""
    digest = provenance_hash({"parent_manifest_sha256": parent_manifest_sha256,
        "parser_version": PARSER_VERSION, "transitions": transitions})
    return f"geo-wiki-cumulative-300-reassessment-{digest[:16]}"


def sha256_file(path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()
