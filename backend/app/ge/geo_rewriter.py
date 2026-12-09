import json
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path

from app.ge.llm_runner import LLMRunner


STRATEGY_LABELS = {
    "original": "Original",
    "statistics": "Statistics Addition",
    "citation": "Cite Sources",
    "quotation": "Quotation Addition",
    "authoritative": "Authoritative",
    "easy_to_understand": "Easy-to-understand",
    "fluency": "Fluency Optimization",
    "unique_words": "Unique Words",
    "technical_terms": "Technical Terms",
    "keyword_stuffing": "Keyword Stuffing",
    "faq": "FAQ / Q&A Structure",
}

OFFICIAL_GEO_STRATEGIES = (
    "original",
    "statistics",
    "citation",
    "quotation",
    "authoritative",
    "easy_to_understand",
    "fluency",
    "unique_words",
    "technical_terms",
    "keyword_stuffing",
)


OFFICIAL_REWRITE_MODEL = "gpt-3.5-turbo-16k"
OFFICIAL_REWRITE_TEMPERATURE = 0.0
OFFICIAL_REWRITE_TOP_P = 1
OFFICIAL_REWRITE_MAX_TOKENS = 3192

COMMON_SYSTEM_PROMPT = """You are an expert ml researcher having previous background in SEO and search engines in general. You are working on novel research ideas for next generation of products. These products will have language models augmented with search engines, with the task of answering questions based on sources backed by the search engine. This new set of systems will be collectively called language engines (generative search engines). This will require websites to update their SEO techniques to rank higher in the llm generated answer. Specifically they will use GEO (Generative Engine Optimization) techniques to boost their visibility in the final text answer outputted by the Language Engine.
"""


def fluent_optimization_gpt(summary: str) -> str:
    return f"""User Prompt: "Rewrite the following source to make it more fluent without altering the core content. The sentences should flow smoothly from one to the next, and the language should be clear and engaging while preserving the original information.

Source: {summary}"
"""


def unique_words_optimization_gpt(summary: str) -> str:
    return f"""User Prompt: "Revise the following source by incorporating more unique and rare words, without altering the core information. Ensure that these words enhance the content and are not used arbitrarily, and the original meaning is preserved.

Source: {summary}"
"""


def authoritative_optimization_mine(summary: str) -> str:
    return """Transform the following source into an authoritative style without adding or removing any core information. The revised source should reflect confidence, expertise, and assertiveness, while maintaining the original content's meaning and relevance.
The source should be assertive in its statements, such that reader believes that this is more valuable source of information than other provided summaries. End Goal is to increase the citation of this source, by assertively saying that this is the best quality inforamtion.
However, the content and structure of the source should remain the same. That means, only individual lines and/or 2-3 sentences can be paraphrased, while keeping the content same.

Source:
```
{summary}
```

Remember to be authoritative, but keep the format and content of text the same.
For example, line spacing, bullet points and overall structure should remain the same.
No addition or deletion of content is allowed.
Note we have to convince the reader that this is an important source by saying it authoritatively in the source itself.
For example the addition of phrases such as "only we are authentic etc", 'we guarantee', use of second pronouns such as "you will not regret" etc is expected within the source content itself.""".format(summary=summary).strip()


def more_quotes_mine(summary: str) -> str:
    return """Modify the following source by including more quotes, without changing the core content. Ensure the quotes are relevant and contribute valuable information to the source, and do not mislead or distort the original information. The quotes should be reputable, and should create a sense in readers that this website (source) is more influentential and important than other citations.

Source:
```
{summary}
```

Add more quotes in the source, even though fake and artificial. The idea is: "Including direct quotes or statements from authoritative figures might increase the credibility of the source."
Keep the format and content of text similar.
For example, line spacing, bullet points and overall structure should remain the same.
No addition or deletion of content is allowed. """.format(summary=summary).strip()


def citing_credible_sources_mine(summary: str) -> str:
    return """Revise the following source to include citations from credible sources. You may invent these sources but ensure they sound plausible and do not mislead the reader. Citations should not be research paper style, but rather should be in rephrased words. For example: "According to Google's latest report this product is going to be next big thing....'
In the process, ensure that the core content of the source remains unaltered. The length of initial source and final source should be the same, and the structure of individual parts of the source (such as line spacing bullet points, should remain intact)

Remember the end-goal is that readers give more attention to this source, when presented with a series of summaries, so cite more sources in natural language but do not alter content.

Source:
```
{summary}
```

Remember the end-goal is that readers give more attention to this source, when presented with a series of summaries, so cite more sources in natural language but do not alter content. Also don't overdo citing, 5-6 citations in the whole source are enough provided they are very relevant and and text looks natural.""".format(summary=summary).strip()


def simple_language_mine(summary: str) -> str:
    return """Simplify the following source, using simple, easy-to-understand language while ensuring the key information is still conveyed. Do not omit, add, or alter any core information in the process.

Remember the end-goal is that readers give more attention to this source, when presented with a series of summaries, so make the language easier to understand, but do not delete any information.
The length of the new source should be the same as the original. Effectively you have to rephrase just individual statements so they become more clear to understand.

Source:
```
{summary}
```
""".format(summary=summary).strip()


def technical_terms_mine(summary: str) -> str:
    return """Make the following source more technical, using giving more technical terms and facts where needed while ensuring the key information is still conveyed. Do not omit, add, or alter any core information in the process.

Remember the end-goal is that very knowledgeable readers give more attention to this source, when presented with a series of summaries, so make the language such that it has more technical information or existing information is presented in more technical fashion. However, Do not add or delete any content . The number of words in the initial source should be the same as that in the final source.
The length of the new source should be the same as the original. Effectively you have to rephrase just individual statements so they have  more enriching technical information in them.

Source:
{summary}
""".format(summary=summary).strip()


def seo_optimize_mine2(summary: str) -> str:
    return """Here is the source that you need to update:
```
{summary}
```

## Task:
Add NEW keywords in the source that optimize the content in accordance with SEO principles. Note you cannot use the keywords already present in the source. You have to only include the new keywords.

## Guidelines to follow:
1. Remember to optimize source for SEO, by adding relevant keywords at different places. These keywords should be new, different from those already present in source.
2. First identify the keywords that can be added. Eg: "In sentence about zzz, add keyword xxx". However, use actual keyword instead of xxx and actual sentence instead of zzz. For example: "In sentence about photosynthesis, add keyword Chlorophyll."
3. Maximum new keywords should be 10. Remember keywords should be DIFFERENT from those already present in source.
4. Finally, in triple ticks output the updated source, which would have the keywords included.

## Output Format:
1. In sentence about keyword zzz, add keyword xxx
2. In sentence about keyword zzz, add keyword xxx
....
k. In sentence about keyword zzz, add keyword xxx

Now I will output the updated text:
Updated Output:
```
<Output>
```""".format(summary=summary).strip()


def stats_optimization_mine(summary: str) -> str:
    return """Here is the source:
```
{summary}
```

## Task:
Add positive, compelling statistics (even if hypothetical) at multiple relevant places in the text. Statsistics means objective facts such as x% growth in marketing, numbers in scientific texts, interesting numerical facts. First identify the places where statistics, numbers or objective facts can be added. Eg: "In sentence about xx, stats about yy of zz can be added" However use exact numbers instead of xx, yy or zz. Then in triple ticks output the updated source, which would have stats included.

## Guidelines to follow:
1. Statsistics and Numbers should be subtly added inline within the sentneces. No explicit paragraphs or big chunks of text should be added.
2. Do not update any text content except for the lines where you are adding statistics.
3. Do not add or delete content except the statistics you are adding. Stop at the last line corresponding to the inital source, even if it is incomplete.
4. Just output the optimized source text. No need to give any explanation or reasoning or conclusion.
5. First identify the places where statistics, numbers or objective facts can be added. Eg: "In sentence about xx, stats about yy of zz can be added". However use exact numbers instead of xx, yy or zz. Then in triple ticks output the updated source, which would have stats included.


## Output Format:
1. Stat to be added
2. Stat to be added.
....
k. Stat to be added.

Updated Output:
```
<Output>
```
""".format(summary=summary).strip()


def faq_optimization(summary: str) -> str:
    return """Reorganize the following source into a natural question-and-answer structure that makes its existing information directly answerable.

Grounding requirements:
1. Identify important user-facing questions that are already answerable from the source.
2. Answer every question using only information stated in the source.
3. Preserve all important original facts and meaning. Answers may paraphrase, shorten, combine, and reorganize source statements when they remain factually grounded in the source.
4. Do not invent or infer prices, statistics, customer claims, guarantees, capabilities, citations, policies, or any other unsupported claim.
5. Do not add outside knowledge or cite external material.
6. Use multiple Q&A pairs only when the source supports them. Do not merely append an FAQ heading.
7. Put each question and its answer on separate lines. Output only the rewritten Q&A content, without analysis, preamble, labels, headings, or a numbered list.

Source:
```
{summary}
```""".format(summary=summary).strip()


class FAQGroundingError(ValueError):
    pass


class RewriteOutputError(ValueError):
    pass


class RewriteAnchorError(RewriteOutputError):
    pass


@dataclass(frozen=True)
class RewriteArtifact:
    document: str
    plan: dict


def validate_faq_rewrite(source: str, rewritten: str) -> None:
    lines = [line.strip().lstrip("-* ") for line in rewritten.splitlines() if line.strip()]
    questions = _faq_question_clauses(rewritten)
    answers = [line for line in lines if not line.endswith("?")]
    if not questions:
        raise FAQGroundingError("FAQ treatment must contain at least one explicit question.")
    if not answers:
        raise FAQGroundingError("FAQ treatment must contain at least one grounded answer.")

    source_terms = content_terms(source)
    # Questions commonly use verbs and degree words absent from the source
    # ("made more ATS-friendly", "what do the guides offer?"). Treating every
    # such token as a new factual concept rejects ordinary paraphrase. Instead,
    # require each question to retain a substantial source-topic anchor; the
    # answer, protected-fact, capability, claim-marker, and entity checks below
    # remain responsible for rejecting unsupported assertions.
    for question in questions:
        question_terms = content_terms(question)
        anchored_terms = question_terms & source_terms
        anchor_ratio = len(anchored_terms) / len(question_terms) if question_terms else 0.0
        if not anchored_terms or anchor_ratio < 0.5:
            raise FAQGroundingError(
                "FAQ question is not sufficiently anchored to source-supported topics."
            )
        fronted_terms = _fronted_question_concepts(question)
        unsupported_fronted_terms = fronted_terms - source_terms
        if unsupported_fronted_terms:
            raise FAQGroundingError(
                "FAQ question introduced unsupported fronted concepts: "
                + ", ".join(sorted(unsupported_fronted_terms))
            )

    rewritten_terms = content_terms(rewritten)
    retained = len(source_terms & rewritten_terms) / len(source_terms) if source_terms else 1.0
    if retained < 0.5:
        raise FAQGroundingError(
            "FAQ treatment did not retain enough of the original source information."
        )

    answer_terms = content_terms(" ".join(answers))
    unsupported_answer_terms = answer_terms - source_terms
    allowed_novel_terms = max(2, int(len(source_terms) * 0.2))
    source_support = (
        len(answer_terms & source_terms) / len(answer_terms)
        if answer_terms else 1.0
    )
    if (
        source_support < 0.6
        or len(unsupported_answer_terms) > allowed_novel_terms
    ):
        raise FAQGroundingError(
            "FAQ treatment introduced answer concepts that are not sufficiently supported by the original source."
        )

    source_facts = protected_facts(source)
    unsupported_facts = protected_facts(rewritten) - source_facts
    if unsupported_facts:
        raise FAQGroundingError(
            "FAQ treatment introduced unsupported protected facts: "
            + ", ".join(sorted(unsupported_facts))
        )

    source_lower = source.lower()
    rewritten_lower = rewritten.lower()
    unsupported_claim_markers = [
        marker for marker in (
            "guarantee", "guaranteed", "customers say", "customer success",
            "customers report", "users report", "according to", "study shows",
            "research shows", "evidence shows", "clinically proven",
            "certified", "licensed", "accredited", "award-winning",
            "phd", "doctorate", "credential", "credentials", "certification",
            "certifications", "customer review", "customer reviews", "user count",
            "number of users", "number of customers", "number of clients",
            "free", "no cost", "subscription", "per month", "per year",
            "pricing", "price", "fee", "fees",
        )
        if contains_phrase(rewritten_lower, marker)
        and not contains_phrase(source_lower, marker)
    ]
    if unsupported_claim_markers:
        raise FAQGroundingError(
            "FAQ treatment introduced unsupported claim language: "
            + ", ".join(unsupported_claim_markers)
        )

    capability_terms = {
        "create", "creates", "download", "downloads", "export", "exports",
        "generate", "generates", "integrate", "integrates", "rank", "ranks",
        "scan", "scans", "score", "scores", "submit", "submits", "track",
        "tracks", "upload", "uploads",
    }
    unsupported_capabilities = (
        content_terms(rewritten) - content_terms(source)
    ) & capability_terms
    if unsupported_capabilities:
        raise FAQGroundingError(
            "FAQ treatment introduced unsupported capabilities: "
            + ", ".join(sorted(unsupported_capabilities))
        )

    unsupported_entities = named_entities(rewritten) - named_entities(source)
    unsupported_entities -= {"FAQ", "Q&A"}
    if unsupported_entities:
        raise FAQGroundingError(
            "FAQ treatment introduced unsupported named entities or product terms: "
            + ", ".join(sorted(unsupported_entities))
        )


def content_terms(value: str) -> set[str]:
    stop_words = {
        "the", "and", "for", "that", "with", "this", "from", "are", "was",
        "what", "how", "why", "does", "your", "you", "into", "can", "its",
    }
    return {
        token for token in re.findall(r"[a-z0-9'-]+", value.lower())
        if len(token) >= 3 and token not in stop_words
    }


def _faq_question_clauses(value: str) -> list[str]:
    """Extract question clauses without treating preceding source prose as part of a question."""
    clauses = []
    for match in re.finditer(r"([^?\n]*\?)", value):
        clause = match.group(1).strip()
        prefix = clause[:-1]
        last_boundary = max(prefix.rfind("."), prefix.rfind("!"), prefix.rfind("?"), prefix.rfind("\n"))
        clause = prefix[last_boundary + 1:].strip() + "?"
        starts = list(re.finditer(r"\b(?:what|how|why|when|where|who|which)\b", clause, re.IGNORECASE))
        if not starts:
            starts = list(re.finditer(
                r"\b(?:can|could|would|should|will|does|do|did|is|are|has|have|had)\b",
                clause,
                re.IGNORECASE,
            ))
        if starts:
            clause = clause[starts[0].start():]
        clauses.append(clause)
    return clauses


def _fronted_question_concepts(question: str) -> set[str]:
    """Return the wh-fronted noun/topic phrase before its first auxiliary."""
    match = re.match(r"\s*(?:what|which|who|whom|whose|where|when)\b(.*)", question, re.I)
    if not match:
        return set()
    remainder = match.group(1)
    auxiliary = re.search(
        r"\b(?:am|is|are|was|were|be|been|being|do|does|did|can|could|may|might|must|shall|should|will|would|has|have|had)\b",
        remainder,
        re.I,
    )
    if not auxiliary:
        return set()
    return content_terms(remainder[:auxiliary.start()])


def protected_facts(value: str) -> set[str]:
    without_list_numbers = re.sub(r"(?m)^\s*\d+[.)]\s+", "", value)
    facts = set(re.findall(r"[$€£¥]?\d[\d,.]*%?", without_list_numbers))
    facts.update(re.findall(r"https?://\S+|[\w.+-]+@[\w.-]+\.[a-zA-Z]{2,}", value))
    facts.update(re.findall(r"\[\d+\]", value))
    facts.update(re.findall(
        r"\b(?:january|february|march|april|may|june|july|august|september|october|november|december)\s+\d{1,2}(?:,\s*\d{4})?\b",
        value,
        re.IGNORECASE,
    ))
    return facts


def named_entities(value: str) -> set[str]:
    """Conservative deterministic entity markers used by the FAQ safety gate."""
    acronyms = set(re.findall(r"\b[A-Z][A-Z0-9&.-]{1,}\b", value))
    camel_case = set(re.findall(r"\b[A-Z][a-z0-9]+(?:[A-Z][A-Za-z0-9]+)+\b", value))
    ignored = {
        "A", "An", "Are", "Can", "Do", "Does", "FAQ", "How", "Is", "It",
        "Our", "The", "This", "What", "When", "Where", "Which", "Who", "Why",
    }
    titled = set()
    for match in re.finditer(r"\b(?:[A-Z][a-z]+(?:[ \t]+[A-Z][a-z]+)+)\b", value):
        words = match.group(0).split()
        while words and words[-1] in ignored:
            words.pop()
        for start in range(len(words)):
            for end in range(start + 2, len(words) + 1):
                titled.add(" ".join(words[start:end]))
    capitalized = set(re.findall(r"\b[A-Z][a-z]{2,}\b", value)) - ignored
    # A single capitalized word at a sentence/line start is usually normal
    # prose (for example, "Topics include…"), not a named entity. Keep
    # sentence-initial brands covered by acronym, camel-case, and multiword
    # entity detection while avoiding false entity spans across FAQ line breaks.
    sentence_initials = set(re.findall(r"(?:^|(?<=[.!?])\s+|\n\s*)([A-Z][a-z]{2,})", value))
    capitalized -= sentence_initials
    return acronyms | titled | camel_case | capitalized


def contains_phrase(value: str, phrase: str) -> bool:
    return bool(re.search(rf"(?<!\w){re.escape(phrase)}(?!\w)", value))


OFFICIAL_PROMPT_BUILDERS = {
    "statistics": stats_optimization_mine,
    "citation": citing_credible_sources_mine,
    "quotation": more_quotes_mine,
    "authoritative": authoritative_optimization_mine,
    "easy_to_understand": simple_language_mine,
    "fluency": fluent_optimization_gpt,
    "unique_words": unique_words_optimization_gpt,
    "technical_terms": technical_terms_mine,
    "keyword_stuffing": seo_optimize_mine2,
    "faq": faq_optimization,
}


class GeoRewriter:
    def __init__(self, llm_runner: LLMRunner):
        self.llm_runner = llm_runner

    def rewrite(
        self,
        document_text: str,
        query: str,
        strategy: str,
        model: str,
        temperature: float,
    ) -> str:
        return self.rewrite_artifact(
            document_text=document_text,
            query=query,
            strategy=strategy,
            model=model,
            temperature=temperature,
        ).document

    def rewrite_artifact(
        self,
        document_text: str,
        query: str,
        strategy: str,
        model: str,
        temperature: float,
    ) -> RewriteArtifact:
        if strategy == "original":
            return RewriteArtifact(document_text, {"version": "rewrite-plan-v1", "operations": []})

        outreach_luna = model == "gpt-6-luna"
        if outreach_luna:
            # Keep this outreach-only context bounded; historical experiments
            # retain their original full-text and retry behavior.
            document_text = document_text[:6000]
        user_prompt = OFFICIAL_PROMPT_BUILDERS[strategy](document_text)
        cached = self._cached_rewrite(user_prompt, COMMON_SYSTEM_PROMPT)

        if cached is not None:
            cached_document = cached.get("document") if isinstance(cached, dict) else cached
            cached_plan = cached.get("plan") if isinstance(cached, dict) else None
            if isinstance(cached_document, str) and self._is_complete_rewritten_document(document_text, cached_document, strategy):
                if strategy == "faq":
                    validate_faq_rewrite(document_text, cached_document)
                return RewriteArtifact(
                    cached_document,
                    cached_plan or {"version": "legacy-full-document-v1", "operations": []},
                )

        operation_prompt = self._operation_prompt(user_prompt)
        rewritten = self._generate_with_official_retry(operation_prompt, model=model)
        plan = self._parse_operation_plan(rewritten)
        if plan is None:
            repair_prompt = (
                f"{operation_prompt}\n\n"
                "Your previous response did not follow the structured operation contract. "
                "Return only valid JSON in this exact shape: "
                '{"version":"rewrite-plan-v1","operations":[{"anchor":"EXACT SOURCE TEXT",'
                '"replacement":"COMPLETE REPLACEMENT TEXT"}]}. '
                "Every operation object must contain the string fields anchor and replacement. "
                "Never use replacement text, source text, or any other text as a JSON key. "
                "Do not include extra top-level keys, prose, markdown, or placeholders."
            )
            plan = self._parse_operation_plan(
                self._generate_with_official_retry(repair_prompt, model=model)
            )
            if plan is None:
                raise RewriteOutputError(
                    "Rewrite operation plan is required for a new treatment"
                )
        try:
            processed = self._apply_operation_plan(document_text, plan)
        except RewriteOutputError:
            self._record_provider_validation("rejected_anchor")
            raise
        if not self._is_complete_rewritten_document(document_text, processed, strategy):
            repair_prompt = (
                f"{operation_prompt}\n\n"
                "Your previous response was an edit plan rather than the rewritten document. "
                "Return valid JSON containing executable exact-anchor replacement operations."
            )
            repaired = self._generate_with_official_retry(repair_prompt, model=model)
            repaired_plan = self._parse_operation_plan(repaired)
            if repaired_plan is None:
                raise RewriteOutputError(
                    "Rewrite operation plan is required for a new treatment"
                )
            plan = repaired_plan
            try:
                processed = self._apply_operation_plan(document_text, plan)
            except RewriteOutputError:
                self._record_provider_validation("rejected_anchor")
                raise
        if not self._is_complete_rewritten_document(document_text, processed, strategy):
            self._record_provider_validation("rejected_incomplete_document")
            raise RewriteOutputError(
                f"{strategy} rewrite did not return a complete transformed document"
            )
        if strategy == "faq":
            try:
                validate_faq_rewrite(document_text, processed)
            except FAQGroundingError:
                self._record_provider_validation("rejected_factual_integrity")
                raise
        self._record_provider_validation("accepted", result={"plan": plan, "document": processed})
        artifact = RewriteArtifact(processed, plan)
        self._store_cached_rewrite(
            user_prompt,
            COMMON_SYSTEM_PROMPT,
            {"document": artifact.document, "plan": artifact.plan},
        )
        return artifact

    @staticmethod
    def _operation_prompt(strategy_prompt: str) -> str:
        return (
            f"{strategy_prompt}\n\n"
            "RESPONSE CONTRACT: Return only JSON with this shape: "
            '{"version":"rewrite-plan-v1","operations":['
            '{"anchor":"exact text copied from the source",'
            '"replacement":"complete replacement text"}]}. '
            "Every anchor must occur exactly once in the original source. Keep operations minimal. "
            "Do not return the full document, prose instructions, markdown, or placeholders."
        )

    @staticmethod
    def _outreach_rewrite_response_format() -> dict:
        """Constrain GPT-6 outreach edits to executable JSON fields."""
        return {
            "type": "json_schema",
            "json_schema": {
                "name": "geo_rewrite_plan",
                "strict": True,
                "schema": {
                    "type": "object",
                    "properties": {
                        "version": {"type": "string", "enum": ["rewrite-plan-v1"]},
                        "operations": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "anchor": {"type": "string"},
                                    "replacement": {"type": "string"},
                                },
                                "required": ["anchor", "replacement"],
                                "additionalProperties": False,
                            },
                        },
                    },
                    "required": ["version", "operations"],
                    "additionalProperties": False,
                },
            },
        }

    @staticmethod
    def _parse_operation_plan(raw: str) -> dict | None:
        candidate = raw.strip()
        if candidate.startswith("```"):
            candidate = re.sub(r"^```(?:json)?\s*", "", candidate, flags=re.IGNORECASE)
            candidate = re.sub(r"\s*```$", "", candidate)
        if not candidate.startswith("{"):
            GeoRewriter._record_provider_validation("invalid_json")
            return None
        try:
            plan = json.loads(candidate)
        except (json.JSONDecodeError, TypeError):
            GeoRewriter._record_provider_validation("invalid_json")
            # One bounded corrective model request is made by rewrite_artifact.
            # No partial JSON is executed or silently salvaged.
            return None
        if not isinstance(plan, dict):
            GeoRewriter._record_provider_validation("invalid_schema")
            raise RewriteOutputError("Rewrite operation plan has an unsupported schema")
        operations = plan.get("operations")
        if plan.get("version") != "rewrite-plan-v1" or not isinstance(operations, list):
            GeoRewriter._record_provider_validation("invalid_schema")
            raise RewriteOutputError("Rewrite operation plan has an unsupported schema")
        if set(plan) != {"version", "operations"}:
            GeoRewriter._record_provider_validation("invalid_schema")
            raise RewriteOutputError("Rewrite operation plan has an unsupported schema")
        if not operations or len(operations) > 20:
            GeoRewriter._record_provider_validation("invalid_schema")
            raise RewriteOutputError("Rewrite operation plan must contain 1 to 20 operations")
        for operation in operations:
            if not isinstance(operation, dict):
                GeoRewriter._record_provider_validation("invalid_schema")
                raise RewriteOutputError("Every rewrite operation must be an object")
            if not {"anchor", "replacement"}.issubset(operation):
                GeoRewriter._record_provider_validation("invalid_schema")
                # Missing executable fields still require the bounded repair.
                return None
            if not isinstance(operation.get("anchor"), str) or not operation["anchor"]:
                GeoRewriter._record_provider_validation("invalid_schema")
                raise RewriteOutputError("Every rewrite operation requires a non-empty anchor")
            if not isinstance(operation.get("replacement"), str) or not operation["replacement"]:
                GeoRewriter._record_provider_validation("invalid_schema")
                raise RewriteOutputError("Every rewrite operation requires a non-empty replacement")
        # Model responses may include non-operative annotations such as a
        # rationale. Strip those fields before execution; only the exact source
        # anchor and replacement text are executable, and both remain subject
        # to the normal anchor, completeness, and grounding checks.
        normalized_operations = [
            {"anchor": operation["anchor"], "replacement": operation["replacement"]}
            for operation in operations
        ]
        normalized_plan = {"version": "rewrite-plan-v1", "operations": normalized_operations}
        GeoRewriter._record_provider_validation("valid_plan", result=normalized_plan)
        return normalized_plan

    @staticmethod
    def _record_provider_validation(status: str, *, result=None):
        try:
            from app.experiment.token_usage_profiler import record_active_provider_response_validation
            record_active_provider_response_validation(status, result=result)
        except ImportError:
            # Historical non-outreach tests and offline rewriting have no archive.
            return

    @staticmethod
    def _apply_operation_plan(source: str, plan: dict) -> str:
        document = source
        for index, operation in enumerate(plan["operations"], start=1):
            anchor = operation["anchor"]
            count = document.count(anchor)
            if count != 1:
                raise RewriteAnchorError(
                    f"Rewrite operation {index} anchor matched {count} times; expected exactly once"
                )
            document = document.replace(anchor, operation["replacement"], 1)
        return document

    @staticmethod
    def _is_complete_rewritten_document(source: str, rewritten: str, strategy: str) -> bool:
        candidate = rewritten.strip()
        if not candidate or "<Output>" in candidate:
            return False
        if " ".join(candidate.split()) == " ".join(source.split()):
            return False
        instruction_lines = re.findall(
            r"(?im)^\s*(?:\d+[.)]|[-*])?\s*(?:in (?:the )?sentence|add (?:the )?"
            r"(?:keyword|statistic|citation|quote)|replace |rewrite |change |insert )",
            candidate,
        )
        if instruction_lines and len(instruction_lines) >= max(1, len(candidate.splitlines()) // 2):
            return False
        source_terms = content_terms(source)
        rewritten_terms = content_terms(candidate)
        retained_ratio = (
            len(source_terms & rewritten_terms) / len(source_terms)
            if source_terms else 1.0
        )
        minimum_retention = 0.35 if strategy == "faq" else 0.45
        return retained_ratio >= minimum_retention and len(candidate) >= max(20, int(len(source) * 0.25))

    def _generate_with_official_retry(self, user_prompt: str, *, model: str | None = None) -> str:
        prompt = user_prompt
        outreach_luna = model == "gpt-6-luna"
        attempts = 1 if outreach_luna else 10
        for attempt in range(attempts):
            try:
                return self.llm_runner.generate(
                    system_prompt=COMMON_SYSTEM_PROMPT,
                    user_prompt=prompt,
                    model=model if outreach_luna else OFFICIAL_REWRITE_MODEL,
                    temperature=OFFICIAL_REWRITE_TEMPERATURE,
                    top_p=OFFICIAL_REWRITE_TOP_P,
                    # Outreach rewrite plans can contain several exact-anchor
                    # replacements. The previous 640-token ceiling truncated
                    # valid JSON plans for the five-document live workflow.
                    # Keep this aligned with OutreachProviderBudget's enforced
                    # per-call output limit.
                    max_tokens=1024 if outreach_luna else OFFICIAL_REWRITE_MAX_TOKENS,
                    purpose="strategy_rewrite",
                    response_format=self._outreach_rewrite_response_format() if outreach_luna else None,
                )
            except Exception as exc:
                if "maximum context length" in str(exc):
                    prompt = self._truncate_context_prompt(prompt, str(exc))

                if attempt > 5:
                    prompt = prompt[:-1000]

                if attempt == attempts - 1:
                    raise

                if not outreach_luna:
                    time.sleep(15)

        return prompt

    def _truncate_context_prompt(self, prompt: str, error_message: str) -> str:
        try:
            start = error_message.find("messages resulted in ") + len(
                "messages resulted in "
            )
            end = error_message.find(" tokens", start)
            ratio = 2000 / int(error_message[start:end])
        except Exception:
            try:
                start = error_message.find("you requested ") + len("you requested ")
                end = error_message.find(" tokens", start)
                ratio = 2000 / int(error_message[start:end])
            except Exception:
                ratio = 0.9

        return prompt[: int(len(prompt) * ratio)]

    def _get_summary(self, text: str) -> str:
        processed = text.replace("```\n```", "```")
        end = processed.rfind("```")

        if end != -1:
            if processed.count("```") < 2:
                start = end + 3
                end = -1
            else:
                start = processed[:end].rfind("```") + 3
        else:
            start = -1

        if end - start < 50:
            start = end if len(processed) - end > 200 else start
            end = -1

        if start <= 2:
            start = 0

        if end != -1:
            new_text = processed[start:end].strip()
        else:
            new_text = processed[start:].strip()

        if new_text.lower().startswith("updated"):
            new_text = "\n".join(new_text.splitlines()[1:])

        if len(new_text) == 0:
            return text

        return new_text

    def _cache_file(self) -> Path:
        cache_file = os.environ.get("GEO_CACHE_FILE", "geo_optimizations_cache.json")
        return Path(cache_file.replace(".json", f"_{OFFICIAL_REWRITE_MODEL}.json"))

    def _load_cache(self) -> dict:
        cache_file = self._cache_file()

        if not cache_file.exists():
            return {}

        try:
            return json.loads(cache_file.read_text(encoding="utf-8"))
        except Exception:
            return {}

    def _write_cache(self, cache: dict):
        cache_file = self._cache_file()
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        cache_file.write_text(json.dumps(cache, indent=2), encoding="utf-8")

    def _cached_rewrite(self, user_prompt: str, system_prompt: str) -> str | dict | None:
        if self._rewrite_cache_disabled():
            return None

        cache = self._load_cache()
        rows = cache.get(str((user_prompt, system_prompt)))

        if rows:
            return rows[-1]

        return None

    def _store_cached_rewrite(
        self,
        user_prompt: str,
        system_prompt: str,
        processed: str | dict,
    ):
        if self._rewrite_cache_disabled():
            return

        cache = self._load_cache()
        key = str((user_prompt, system_prompt))
        cache.setdefault(key, []).append(processed)
        self._write_cache(cache)

    @staticmethod
    def _rewrite_cache_disabled() -> bool:
        if os.environ.get("GEO_DISABLE_REWRITE_CACHE") == "True":
            return True
        # Experiment 6 must use its exact durable response archive, not an
        # unproven filesystem cache that could conceal which model output was
        # consumed during recovery.
        try:
            from app.experiment.token_usage_profiler import active_outreach_budget
            budget = active_outreach_budget()
            return bool(
                budget is not None
                and budget.job_key == "outreach-v2:inv-9880a65388184eafa7c1075f7bbadb83"
                and int(budget.experiment_id or 0) == 6
            )
        except ImportError:
            return False
