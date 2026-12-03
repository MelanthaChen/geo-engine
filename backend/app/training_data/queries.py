"""Offline synthetic questions: versioned, finite and never observed search demand."""
import re
import unicodedata
import hashlib
from itertools import product
from typing import Literal

from pydantic import BaseModel, Field, field_validator
from app.teacher_pipeline.provenance import provenance_hash

POLICY = "geo-questions-v1"
INTENTS = ("informational", "comparison", "commercial", "how_to", "troubleshooting")
TEMPLATES = {
    "en": {
        "informational": ["What should I know about {topic}{context}?", "What are the benefits and limitations of {topic}{context}?", "What evidence supports using {topic}{context}?", "What are common misconceptions about {topic}{context}?"],
        "comparison": ["How do I compare options for {topic}{context}?", "What alternatives to {topic} should I consider{context}?", "Which features matter most when comparing {topic}{context}?", "What tradeoffs should I consider with {topic}{context}?"],
        "commercial": ["How much does {topic} cost{context}?", "How do I choose a provider for {topic}{context}?", "What should I ask before buying {topic}{context}?", "What hidden costs come with {topic}{context}?"],
        "how_to": ["How do I get started with {topic}{context}?", "How do I measure results from {topic}{context}?", "What steps are involved in implementing {topic}{context}?", "How can I improve my approach to {topic}{context}?"],
        "troubleshooting": ["What common problems arise with {topic}{context}?", "Why might {topic} fail{context}?", "How can I avoid mistakes with {topic}{context}?", "When should I seek help with {topic}{context}?"],
    },
    "es": {
        "informational": ["¿Qué debo saber sobre {topic}{context}?", "¿Cuáles son los beneficios y límites de {topic}{context}?", "¿Qué evidencia respalda {topic}{context}?", "¿Cuáles son los mitos sobre {topic}{context}?"],
        "comparison": ["¿Cómo comparo opciones de {topic}{context}?", "¿Qué alternativas a {topic} existen{context}?", "¿Qué características importan al comparar {topic}{context}?", "¿Qué ventajas y desventajas tiene {topic}{context}?"],
        "commercial": ["¿Cuánto cuesta {topic}{context}?", "¿Cómo elijo un proveedor de {topic}{context}?", "¿Qué debo preguntar antes de comprar {topic}{context}?", "¿Qué costos ocultos tiene {topic}{context}?"],
        "how_to": ["¿Cómo empiezo con {topic}{context}?", "¿Cómo mido los resultados de {topic}{context}?", "¿Qué pasos requiere implementar {topic}{context}?", "¿Cómo puedo mejorar el uso de {topic}{context}?"],
        "troubleshooting": ["¿Qué problemas son comunes con {topic}{context}?", "¿Por qué puede fallar {topic}{context}?", "¿Cómo evito errores con {topic}{context}?", "¿Cuándo debo buscar ayuda con {topic}{context}?"],
    },
}
CONTEXTS = {
    "en": ["", " for beginners", " on a limited budget", " for a small business", " for a growing team", " for personal use", " with limited time", " for long-term use", " when switching providers", " with privacy requirements"],
    "es": ["", " para principiantes", " con un presupuesto limitado", " para una pequeña empresa", " para un equipo en crecimiento", " para uso personal", " con poco tiempo", " a largo plazo", " al cambiar de proveedor", " con requisitos de privacidad"],
}


class CollectionConfig(BaseModel):
    topic: str = Field(min_length=2, max_length=200)
    query_count: int = Field(default=20, ge=1, le=10000)
    language: Literal["en", "es"] = "en"
    categories: list[str] = Field(default_factory=list, max_length=50)
    intents: list[Literal["informational", "comparison", "commercial", "how_to", "troubleshooting"]] = Field(default_factory=lambda: list(INTENTS), min_length=1, max_length=5)
    seed_questions: list[str] = Field(default_factory=list, max_length=10000)
    seed_metadata: list[dict] = Field(default_factory=list, max_length=1000)
    seed_dataset_version: str | None = None
    seed_ids: list[str] = Field(default_factory=list, max_length=1000)
    seed_sampling_seed: int = 1729
    seed_stratify_by: str = "category"
    seed_terms_reviewed: bool = False
    provider: Literal["exa", "brave", "google", "wikimedia"] = "exa"
    top_k: int = Field(default=5, ge=1, le=10)
    max_search_calls: int = Field(default=20, ge=1, le=10000)
    delay_seconds: float = Field(default=2, ge=1, le=60)
    allowed_domains: list[str] = Field(default_factory=list, max_length=100)
    blocked_domains: list[str] = Field(default_factory=list, max_length=100)
    source_terms_reviewed: bool = False

    @field_validator("topic")
    @classmethod
    def topic_nonempty(cls, value):
        if len(value.strip()) < 2:
            raise ValueError("Topic must contain at least two non-space characters")
        return value.strip()

    @field_validator("categories", "seed_questions", "allowed_domains", "blocked_domains")
    @classmethod
    def clean_list(cls, values):
        if any(not item.strip() or len(item) > 500 for item in values):
            raise ValueError("List entries must contain 1–500 characters")
        return list(dict.fromkeys(item.strip() for item in values))


def normalized_question(text):
    return " ".join(re.findall(r"\w+", unicodedata.normalize("NFKC", text).casefold()))


def generate_questions(config):
    seen = set()
    count = 0
    metadata_by_query = {normalized_question(str(item.get("query") or "")): item for item in config.seed_metadata}
    def candidates():
        for seed in config.seed_questions:
            metadata = metadata_by_query.get(normalized_question(seed), {})
            default_source = "geo_bench_seed" if metadata.get("provenance", {}).get("dataset") == "GEO-Bench" else "seed"
            yield seed, metadata.get("source", default_source), metadata.get("intent", "benchmark_seed"), metadata.get("category", "GEO-Bench")
        # Interleave topic/intent before varying phrasing, for diversity at small counts.
        topics = [config.topic, *[f"{config.topic}: {category}" for category in config.categories]]
        for context, variant, topic, intent in product(CONTEXTS[config.language], range(4), topics, config.intents):
            yield TEMPLATES[config.language][intent][variant].format(topic=topic, context=context), "template", intent, topic
    for text, source, intent, topic in candidates():
        normalized = normalized_question(text)
        if not normalized or normalized in seen:
            continue
        seen.add(normalized)
        seed_metadata = next((item for item in config.seed_metadata if normalized_question(str(item.get("query") or "")) == normalized), {})
        query_id = seed_metadata.get("query_id") or "q_" + hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:24]
        yield {"text": text, "fingerprint": provenance_hash({"text": normalized}), "generation": {
            "policy": POLICY, "source": source, "intent": intent, "category": topic,
            "language": config.language, "observed_search_demand": False,
            "query_id": query_id,
            **({"seed_provenance": seed_metadata.get("provenance"), "seed_tags": seed_metadata.get("tags", []),
               "sample_stratum": seed_metadata.get("sample_stratum"),
               "source_sugg_idxs": seed_metadata.get("source_sugg_idxs", []),
               "source_urls": seed_metadata.get("source_urls", []),
               "seed_license": seed_metadata.get("license")} if seed_metadata else {}),
        }}
        count += 1
        if count >= config.query_count:
            return
    raise ValueError(f"Only {count} distinct questions available. Add categories/seeds or lower the count.")
