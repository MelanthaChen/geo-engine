import csv
import hashlib
import json
import os
import re
import statistics
import uuid
from contextvars import ContextVar
from dataclasses import asdict, dataclass
from decimal import Decimal
from pathlib import Path

from app.integration.business_versions import (
    EXPERIMENT_BUSINESS_VERSION, EXPERIMENT_PILOT_VERSION, EXPERIMENT_REPAIR_VERSION,
    LEGACY_BUSINESS_VERSION, EXPERIMENT_REFINEMENT_VERSION, EXPERIMENT_DEPTH_VERSION,
    EXPERIMENT_DEPTH_RETRY_VERSION, EXPERIMENT_DEPTH_LOCKED_VERSION,
    EXPERIMENT_DEPTH_FINAL_VERSION, EXPERIMENT_GROUNDED_RETRY_VERSION, REVIEWED_STUDY_ORDER, allowed_reviewed_sources,
    ROUTINE_BUSINESS_VERSION, business_checkpoint_predecessor, is_experiment_business_job, is_supported_business_job,
)


# USD per 1M tokens; standard model rates verified against the official API
# pricing pages on 2026-11-05.
MODEL_PRICING = {
    "gpt-3.5-turbo": (0.50, 1.50),
    "gpt-3.5-turbo-0125": (0.50, 1.50),
    "gpt-3.5-turbo-1106": (1.00, 2.00),
    "gpt-3.5-turbo-16k": (3.00, 4.00),
    "gpt-3.5-turbo-16k-0613": (3.00, 4.00),
    "gpt-3.5-turbo-instruct": (1.50, 2.00),
    "gpt-3.5-turbo-instruct:20230824-v2": (1.50, 2.00),
    # Standard API USD per 1M tokens, from the official GPT-6 Luna model page.
    "gpt-6-luna": (0.10, 0.50),
}
# GPT-6 Luna Standard API USD per 1M tokens. The budget reservations use the
# highest applicable input rate (cache write) and the standard output rate.
MODEL_TOKEN_PRICING = {
    "gpt-6-luna": {
        "input": 0.10,
        "cached_input": 0.01,
        "cache_write": 0.125,
        "output": 0.50,
    }
}
DEFAULT_COST_PROFILE_PATH = (
    Path(__file__).resolve().parents[3]
    / "verification_artifacts"
    / "research_cost_profile"
    / "cost_profile.json"
)


@dataclass
class ProviderCallUsage:
    purpose: str
    requested_model: str
    actual_model: str
    prompt_tokens: int
    cached_input_tokens: int
    cache_write_tokens: int
    cache_write_usage_reported: bool
    completion_tokens: int
    total_tokens: int
    latency_ms: int
    estimated_cost_usd: float


_ACTIVE_PROFILER = ContextVar("active_geo_cost_profiler", default=None)
_ACTIVE_OUTREACH_BUDGET = ContextVar("active_outreach_provider_budget", default=None)


class ProviderBudgetBlocked(RuntimeError):
    """The bounded one-job provider budget failed closed."""


class OutreachProviderBudget:
    """Append-only provider budget ledger scoped to one durable outreach job."""

    MAX_CUMULATIVE_COST_USD = Decimal("5.00")
    # Keep the per-job monetary limit fixed while allowing one extra bounded
    # call for an exact-job resume after malformed model output.
    MAX_MODEL_CALLS = 6
    MAX_EXPERIMENT_SAMPLES = 8  # Two frozen queries, two arms, two samples per arm.
    MAX_EXPERIMENT_BUSINESS_MODEL_CALLS = 13  # 3 web + 2 semantic + 8 controlled samples.
    MAX_GROUNDED_INPUT_TOKENS = 1_050_000
    GROUNDED_WEB_COST_PER_ACTION_USD = Decimal("0.01")
    # Envelopes used for this version: 1,050,000 * $0.125 / 1M +
    # up to two $0.01 web actions + 1024 * $0.50 / 1M < $0.16.
    EXPERIMENT_REVISION_GROUNDED_RESERVATION_USD = 0.16
    # One reviewed retry may use up to 1536 output tokens; maximum input,
    # cache write pricing, and two web actions still total less than $0.16.
    GROUNDED_RETRY_MAX_OUTPUT_TOKENS = 1536
    MAX_INPUT_BYTES_PER_CALL = 48000
    MAX_INPUT_TOKENS_PER_CALL = MAX_INPUT_BYTES_PER_CALL
    MAX_OUTPUT_TOKENS_PER_CALL = 1024
    # Exa Auto Search is $7/1k requests; a request may return up to ten results
    # without additional-result charges.
    SEARCH_COST_USD = {"exa": 0.007}
    IDENTITY_CONTENTS_CAP_USD = 0.01
    MAX_SEARCH_REQUESTS = 3  # Original retrieval plus two explicitly authorized recoveries.

    def __init__(self, durable_store, job_key: str):
        self.store = durable_store
        self.job_key = job_key
        # A fresh identity for each durable advance attempt. It is stored with
        # every response before control returns to parsing code.
        self.attempt_id = str(uuid.uuid4())
        self.last_response_sequence = None
        self.experiment_id = None
        self.replayed_response_ids = set()
        self._token = None
        self.reservations = []
        self.settlements = {}
        self.search_reserved = False
        self.search_settled = False
        self._business_v3_authorized = False
        self._inherited_provider_summary = None
        self._business_v3_cost_cap = self.MAX_CUMULATIVE_COST_USD
        self._case_budget_ceiling = None
        self._final_grounded_plan = None
        self._grounded_retry_plan = None
        self._load_ledger()

    def _final_study(self) -> bool:
        return self.job_key.endswith(":" + EXPERIMENT_DEPTH_FINAL_VERSION)

    def _routine_business(self) -> bool:
        return self.job_key.endswith(":" + ROUTINE_BUSINESS_VERSION)

    @property
    def search_call_limit(self) -> int:
        return 5 if self._routine_business() else self.MAX_SEARCH_REQUESTS

    def bind_routine_queries(self, queries):
        if (not self._routine_business() or not self._business_v3_authorized or not 0 <= len(queries) <= 5
                or any(not isinstance(q, dict) or not isinstance(q.get("id"), str) or not q["id"]
                       or not isinstance(q.get("text"), str) or not q["text"] for q in queries)
                or len({q["id"] for q in queries}) != len(queries)):
            raise ProviderBudgetBlocked("Routine research must bind each distinct frozen discovery question")
        bound = tuple((q["id"], q["text"]) for q in queries)
        previous = getattr(self, "_routine_queries", None)
        if previous is not None and previous != bound:
            raise ProviderBudgetBlocked("The routine discovery binding changed")
        self._routine_queries = bound

    def _grounded_retry(self) -> bool:
        return self.job_key.endswith(":" + EXPERIMENT_GROUNDED_RETRY_VERSION)

    def bind_grounded_retry(self, query, instructions: str, failed_source_id: str):
        """Trusted retry orchestrator only: pin the exact failed query and prompt."""
        if (not self._grounded_retry() or not self._business_v3_authorized or self._inherited_provider_summary is None
                or not isinstance(query, dict)
                or any(not isinstance(value, str) or not value
                       for value in (query.get("id"), query.get("text"), instructions, failed_source_id))):
            raise ProviderBudgetBlocked("Grounded retry requires a reviewed failed query and inherited budget")
        bound = (query["id"], query["text"], instructions, failed_source_id)
        if self._grounded_retry_plan is not None and self._grounded_retry_plan != bound:
            raise ProviderBudgetBlocked("Reviewed failed-query binding changed")
        self._grounded_retry_plan = bound

    def authorize_exact_case_ceiling(self, approved_amount: str):
        """Trusted integration metadata only; never derive this grant from enrollment data."""
        if (not (self._final_study() or self._grounded_retry()) or not is_supported_business_job(self.job_key)
                or not isinstance(approved_amount, str)
                or not re.fullmatch(r"[0-9]+(?:\.[0-9]{1,2})?", approved_amount)):
            raise ProviderBudgetBlocked("This budget grant is not valid for the exact reviewed research job")
        amount = self._decimal(approved_amount, "exact case ceiling")
        if not 0 < amount <= self.MAX_CUMULATIVE_COST_USD:
            raise ProviderBudgetBlocked("Exact case ceiling is outside the permitted range")
        if self._business_v3_authorized or (self._case_budget_ceiling is not None and self._case_budget_ceiling != amount):
            raise ProviderBudgetBlocked("The approved ceiling cannot be altered during a study")
        self._case_budget_ceiling = amount

    def bind_final_grounded_queries(self, queries):
        """Only the verified frozen Exa query pair can reach the v8 web tool."""
        if (not self._final_study() or not self._business_v3_authorized or self._inherited_provider_summary is None
                or not isinstance(queries, list) or len(queries) != 2
                or any(not isinstance(q, dict) or not isinstance(q.get("id"), str) or not q["id"]
                       or not isinstance(q.get("text"), str) or not q["text"] for q in queries)
                or len({q["id"] for q in queries}) != 2):
            raise ProviderBudgetBlocked("Final grounded measurements require the exact verified expanded query pair")
        bound = tuple((query["id"], query["text"]) for query in queries)
        if self._final_grounded_plan is not None and self._final_grounded_plan != bound:
            raise ProviderBudgetBlocked("Final grounded query binding changed")
        self._final_grounded_plan = bound

    def final_study_projection(self, *, grounded=2, samples=4):
        """Conservative complete-scope hold, including all prior study ledgers."""
        if (not self._final_study() or not self._business_v3_authorized or self._inherited_provider_summary is None
                or type(grounded) is not int or not 0 <= grounded <= 2
                or type(samples) is not int or samples not in (0, 4)):
            raise ProviderBudgetBlocked("Final study requires an exact authorized, inherited business budget")
        _, model, settled, _, _ = self._load_ledger()
        unreserved_web = max(0, grounded - sum(bool(row.get("grounded_query_id")) for row in model.values()))
        unreserved_samples = max(0, samples - sum(bool(row.get("experiment_sample")) for row in model.values()))
        rates = MODEL_TOKEN_PRICING["gpt-6-luna"]
        sample = ((Decimal(self.MAX_INPUT_TOKENS_PER_CALL) * Decimal(str(max(rates["input"], rates["cache_write"])))
                   + Decimal(self.MAX_OUTPUT_TOKENS_PER_CALL) * Decimal(str(rates["output"]))) / Decimal(1_000_000))
        hold = unreserved_web * Decimal(str(self.EXPERIMENT_REVISION_GROUNDED_RESERVATION_USD)) + unreserved_samples * sample
        accounted = self._decimal(self.committed_and_reserved_cost, "accounted cost")
        cap = self._business_v3_cost_cap
        return {"accounted_usd": float(accounted), "remaining_worst_case_hold_usd": float(hold),
                "projected_max_usd": float(accounted + hold), "configured_ceiling_usd": float(cap),
                "within_ceiling": accounted + hold <= cap,
                "additional_ceiling_needed_usd": float(max(Decimal(0), accounted + hold - cap)),
                "unresolved_provider_usage": bool(set(model) - set(settled))}

    def authorize_business_v3(self):
        """Called only by the trusted Engine pipeline after durable admission."""
        if not is_supported_business_job(self.job_key):
            raise ProviderBudgetBlocked("Automatic visibility requires a versioned approved business job")
        cap = (self._case_budget_ceiling if self._case_budget_ceiling is not None else
               self._decimal(os.environ.get("GEO_OUTREACH_BUSINESS_V3_BUDGET_USD", "2.00"), "business job cap"))
        if not 0 < cap <= self.MAX_CUMULATIVE_COST_USD:
            raise ProviderBudgetBlocked("Business job cap exceeds the maximum approved budget")
        self._business_v3_authorized = True
        self._business_v3_cost_cap = cap

    def _depth_study(self) -> bool:
        return self.job_key.rpartition(":")[2] in {
            EXPERIMENT_DEPTH_VERSION, EXPERIMENT_DEPTH_RETRY_VERSION, EXPERIMENT_DEPTH_LOCKED_VERSION,
        }

    def _source_locked_study(self) -> bool:
        return self.job_key.endswith(":" + EXPERIMENT_DEPTH_LOCKED_VERSION)

    def depth_study_projection(self, *, searches, semantic, samples):
        """Report conservative remaining holds, not estimates of the final bill."""
        if (not self._depth_study() or not self._business_v3_authorized or self._inherited_provider_summary is None
                or type(searches) is not int or not 0 <= searches <= 2 or type(semantic) is not bool
                or (self.job_key.endswith(":" + EXPERIMENT_DEPTH_RETRY_VERSION) and searches != 0)
                or (self._source_locked_study() and (searches != 0 or semantic))
                or type(samples) is not int or samples not in (0, 4, 8)):
            raise ProviderBudgetBlocked("Depth study requires an exact authorized, inherited business budget")
        _, models, _, search, _ = self._load_ledger()
        unseen_search = max(0, searches - len(search))
        unseen_analysis = max(0, int(semantic) - sum(r.get("business_stage") == "analysis" for r in models.values()))
        unseen_samples = max(0, samples - sum(bool(r.get("experiment_sample")) for r in models.values()))
        pricing = MODEL_TOKEN_PRICING["gpt-6-luna"]
        def model_hold(output):
            return (Decimal(self.MAX_INPUT_TOKENS_PER_CALL) * self._decimal(max(pricing["input"], pricing["cache_write"]), "input rate")
                    + Decimal(output) * self._decimal(pricing["output"], "output rate")) / Decimal(1_000_000)
        reserve = (unseen_search * self._decimal(self.SEARCH_COST_USD["exa"], "Exa search")
                   + unseen_analysis * model_hold(2800) + unseen_samples * model_hold(self.MAX_OUTPUT_TOKENS_PER_CALL))
        current = self._decimal(self.committed_and_reserved_cost, "current hold")
        cap = self._business_v3_cost_cap
        projected = current + reserve
        extra = self._decimal(self.EXPERIMENT_REVISION_GROUNDED_RESERVATION_USD, "grounded hold")
        return {"accounted_usd": float(current), "remaining_worst_case_hold_usd": float(reserve),
                "projected_max_usd": float(projected), "configured_ceiling_usd": float(cap),
                "within_ceiling": projected <= cap, "grounded_reservation_per_query_usd": float(extra),
                "extra_ceiling_for_one_grounded_query_usd": float(max(Decimal(0), projected + extra - cap)),
                "extra_ceiling_for_two_grounded_queries_usd": float(max(Decimal(0), projected + 2 * extra - cap)),
                "authorized_new_grounded_calls": 0}

    @property
    def model_call_limit(self) -> int:
        if self._routine_business():
            return 16  # 5 grounded, 3 semantic, and at most 2 independent four-answer comparisons.
        if self._grounded_retry():
            return 1  # One retry for the exact failed and settled query only.
        if self._final_study():
            return 6  # Two exact grounded observations; one four-answer paired test.
        if self._source_locked_study():
            return 8  # New controlled observations only, on up to two exact locked edits.
        if self._depth_study():
            return 9  # One evidence synthesis and at most two independent four-answer studies.
        return (self.MAX_EXPERIMENT_BUSINESS_MODEL_CALLS
                if is_experiment_business_job(self.job_key) else self.MAX_MODEL_CALLS)

    def inherit_reviewed_study_chain(self, source_keys):
        """Account settled jobs in their proven persisted parent order, exactly once."""
        base, _, version = self.job_key.rpartition(":")
        if version not in {EXPERIMENT_DEPTH_VERSION, EXPERIMENT_DEPTH_FINAL_VERSION, EXPERIMENT_GROUNDED_RETRY_VERSION} or not source_keys:
            raise ProviderBudgetBlocked("This study does not permit a reviewed-chain handoff")
        pairs = [key.rpartition(":") for key in source_keys]
        names = [name for _, _, name in pairs]
        if (any(prefix != base or name not in REVIEWED_STUDY_ORDER for prefix, _, name in pairs)
                or version in names or len(set(names)) != len(names)
                or sorted(names, key=REVIEWED_STUDY_ORDER.index) != names
                or names[-1] not in allowed_reviewed_sources(version)
                or any(earlier not in allowed_reviewed_sources(later)
                       for earlier, later in zip(names, names[1:]))):
            raise ProviderBudgetBlocked("The handoff is not a single ordered chain for this invitation")
        summary = None
        for key in source_keys:
            source = OutreachProviderBudget(self.store, key)
            if source.has_unsettled_provider():
                raise ProviderBudgetBlocked("A prior study stage has unresolved provider usage")
            source._inherited_provider_summary = summary
            summary = source.public_spending_summary()
        self._inherited_provider_summary = summary

    def inherit_business_checkpoint(self, source_key: str, *, legacy_source_key: str | None = None,
                                    pilot_source_key: str | None = None, paired_source_key: str | None = None,
                                    analysis_source_key: str | None = None, refinement_source_key: str | None = None,
                                    depth_source_key: str | None = None):
        """Carry each proven earlier ledger into the original cumulative ceiling."""
        base, _, version = self.job_key.rpartition(":")
        prior_version = business_checkpoint_predecessor(version)
        if version == EXPERIMENT_DEPTH_LOCKED_VERSION:
            if (not is_experiment_business_job(self.job_key) or source_key != f"{base}:{prior_version}"
                    or depth_source_key != f"{base}:{EXPERIMENT_DEPTH_VERSION}"):
                raise ProviderBudgetBlocked("Source-locked testing requires the exact settled earlier correction")
            source = OutreachProviderBudget(self.store, source_key)
            source.inherit_business_checkpoint(depth_source_key, legacy_source_key=legacy_source_key,
                                               pilot_source_key=pilot_source_key, paired_source_key=paired_source_key,
                                               analysis_source_key=analysis_source_key,
                                               refinement_source_key=refinement_source_key)
            if source.has_unsettled_provider():
                raise ProviderBudgetBlocked("The earlier version has unresolved provider usage")
            self._inherited_provider_summary = source.public_spending_summary()
            return
        if depth_source_key is not None:
            raise ProviderBudgetBlocked("The extra ledger is only for source-locked testing")
        if version == EXPERIMENT_DEPTH_RETRY_VERSION:
            if (not is_experiment_business_job(self.job_key) or source_key != f"{base}:{prior_version}"
                    or refinement_source_key != f"{base}:{EXPERIMENT_REFINEMENT_VERSION}"):
                raise ProviderBudgetBlocked("Correction requires this case's exact extended-study ledger")
            source = OutreachProviderBudget(self.store, source_key)
            source.inherit_business_checkpoint(refinement_source_key, legacy_source_key=legacy_source_key,
                                               pilot_source_key=pilot_source_key, paired_source_key=paired_source_key,
                                               analysis_source_key=analysis_source_key)
            if source.has_unsettled_provider():
                raise ProviderBudgetBlocked("The earlier version has unresolved provider usage")
            self._inherited_provider_summary = source.public_spending_summary()
            return
        if refinement_source_key is not None:
            raise ProviderBudgetBlocked("The extra ledger is only for an exact study correction")
        if version == EXPERIMENT_DEPTH_VERSION:
            if (not is_experiment_business_job(self.job_key) or source_key != f"{base}:{prior_version}"
                    or analysis_source_key != f"{base}:{EXPERIMENT_BUSINESS_VERSION}"):
                raise ProviderBudgetBlocked("Extended study requires the exact earlier analysis ledger")
            source = OutreachProviderBudget(self.store, source_key)
            source.inherit_business_checkpoint(analysis_source_key, legacy_source_key=legacy_source_key,
                                               pilot_source_key=pilot_source_key, paired_source_key=paired_source_key)
            if source.has_unsettled_provider():
                raise ProviderBudgetBlocked("The earlier version has unresolved provider usage")
            self._inherited_provider_summary = source.public_spending_summary()
            return
        if analysis_source_key is not None:
            raise ProviderBudgetBlocked("The extra ledger is only for an exact extended study")
        if version == EXPERIMENT_REFINEMENT_VERSION:
            if (not is_experiment_business_job(self.job_key) or source_key != f"{base}:{prior_version}"
                    or (paired_source_key is not None and paired_source_key != f"{base}:{EXPERIMENT_REPAIR_VERSION}")
                    or (not paired_source_key and (pilot_source_key or legacy_source_key))):
                raise ProviderBudgetBlocked("Refinement cannot adopt a different experiment ledger")
            source = OutreachProviderBudget(self.store, source_key)
            if paired_source_key:
                source.inherit_business_checkpoint(paired_source_key, legacy_source_key=legacy_source_key,
                                                   pilot_source_key=pilot_source_key)
            if source.has_unsettled_provider():
                raise ProviderBudgetBlocked("The earlier version has unresolved provider usage")
            self._inherited_provider_summary = source.public_spending_summary()
            return
        if (paired_source_key is not None or not is_experiment_business_job(self.job_key) or source_key != f"{base}:{prior_version}"
                or (legacy_source_key is not None and (version not in {EXPERIMENT_REPAIR_VERSION, EXPERIMENT_BUSINESS_VERSION}
                    or legacy_source_key != f"{base}:{LEGACY_BUSINESS_VERSION}"))
                or (pilot_source_key is not None and (version != EXPERIMENT_BUSINESS_VERSION
                    or pilot_source_key != f"{base}:{EXPERIMENT_PILOT_VERSION}"))
                or (version == EXPERIMENT_BUSINESS_VERSION and legacy_source_key and not pilot_source_key)):
            raise ProviderBudgetBlocked("The inherited spend is not bound to this invitation revision")
        source = OutreachProviderBudget(self.store, source_key)
        if pilot_source_key:
            source.inherit_business_checkpoint(pilot_source_key, legacy_source_key=legacy_source_key)
        elif legacy_source_key:
            source.inherit_business_checkpoint(legacy_source_key)
        if source.has_unsettled_provider():
            raise ProviderBudgetBlocked("The earlier version has unresolved provider usage")
        self._inherited_provider_summary = source.public_spending_summary()

    def _visibility_authorized(self):
        if is_supported_business_job(self.job_key):
            return self._business_v3_authorized
        return (self.job_key.startswith("outreach-v2:inv-") and self.job_key.endswith(":business-v2")
                and os.environ.get("GEO_OUTREACH_VISIBILITY_JOB_KEY", "").strip() == self.job_key)

    @staticmethod
    def _decimal(value, description: str) -> Decimal:
        try:
            amount = Decimal(str(value))
        except Exception as exc:
            raise ProviderBudgetBlocked(f"Invalid provider ledger amount for {description}") from exc
        if not amount.is_finite() or amount < 0:
            raise ProviderBudgetBlocked(f"Invalid provider ledger amount for {description}")
        return amount

    @staticmethod
    def _field(value, *names):
        for name in names:
            if isinstance(value, dict) and name in value:
                return value[name]
            found = getattr(value, name, None)
            if found is not None:
                return found
        return None

    @classmethod
    def _usage_cost(cls, usage, prompt_tokens: int, completion_tokens: int):
        """Return conservative billed cost and auditable cache token breakdown.

        OpenAI Chat Completions reports cache reads, but not all API versions
        expose cache-write counts. When that count is absent, charge every
        non-cached input token at the higher cache-write rate for cap accounting.
        """
        pricing = MODEL_TOKEN_PRICING["gpt-6-luna"]
        details = cls._field(usage, "prompt_tokens_details", "input_tokens_details")
        cached_value = cls._field(details, "cached_tokens", "cached_input_tokens")
        if cached_value is None:
            cached_value = 0
        cached = int(cached_value or 0)
        write_value = cls._field(
            details,
            "cache_write_tokens",
            "cache_creation_tokens",
            "cache_creation_input_tokens",
        )
        if write_value is None:
            write_value = cls._field(
                usage,
                "cache_write_tokens",
                "cache_creation_tokens",
                "cache_creation_input_tokens",
            )
        write_reported = write_value is not None
        writes = int(write_value or 0) if write_reported else max(0, prompt_tokens - cached)
        if cached < 0 or writes < 0 or cached + writes > prompt_tokens:
            raise ProviderBudgetBlocked("Provider cache usage is inconsistent with prompt token usage")
        standard = prompt_tokens - cached - writes
        cost = (
            Decimal(standard) * Decimal(str(pricing["input"]))
            + Decimal(cached) * Decimal(str(pricing["cached_input"]))
            + Decimal(writes) * Decimal(str(pricing["cache_write"]))
            + Decimal(completion_tokens) * Decimal(str(pricing["output"]))
        ) / Decimal(1_000_000)
        return cost, cached, writes, write_reported

    def _load_ledger(self):
        """Rebuild authoritative reservations/settlements; malformed state blocks spend."""
        records=(self.store.records_for_job("outreach_provider_budget",self.job_key)
            if hasattr(self.store,"records_for_job") else
            [record for record in self.store.records("outreach_provider_budget")
             if record.get("job_key")==self.job_key])
        model_reservations = {}
        model_settlements = {}
        search_reservations = {}
        search_settlements = {}
        for record in records:
            event = record.get("event")
            if event == "reserve_model":
                try:
                    sequence = int(record["sequence"])
                except (KeyError, TypeError, ValueError) as exc:
                    raise ProviderBudgetBlocked("Malformed model reservation in provider ledger") from exc
                if sequence in model_reservations:
                    raise ProviderBudgetBlocked("Duplicate model reservation in provider ledger")
                model_reservations[sequence] = record
            elif event == "settle_model":
                try:
                    sequence = int(record["sequence"])
                except (KeyError, TypeError, ValueError) as exc:
                    raise ProviderBudgetBlocked("Malformed model settlement in provider ledger") from exc
                if sequence in model_settlements:
                    raise ProviderBudgetBlocked("Duplicate model settlement in provider ledger")
                model_settlements[sequence] = record
            elif event == "reserve_search":
                try:
                    sequence = int(record.get("sequence") or 1)
                except (TypeError, ValueError) as exc:
                    raise ProviderBudgetBlocked("Malformed search reservation in provider ledger") from exc
                if sequence in search_reservations:
                    raise ProviderBudgetBlocked("Duplicate search reservation in provider ledger")
                search_reservations[sequence] = record
            elif event == "settle_search":
                try:
                    sequence = int(record.get("sequence") or 1)
                except (TypeError, ValueError) as exc:
                    raise ProviderBudgetBlocked("Malformed search settlement in provider ledger") from exc
                if sequence in search_settlements:
                    raise ProviderBudgetBlocked("Duplicate search settlement in provider ledger")
                search_settlements[sequence] = record

        if self._final_study():
            grounded = [r for r in model_reservations.values() if r.get("grounded_query_id")]
            if (search_reservations or len(grounded) > 2 or len(model_reservations) - len(grounded) > 4
                    or any(r.get("business_stage") or bool(r.get("grounded_query_id")) == bool(r.get("experiment_sample"))
                           for r in model_reservations.values())
                    or len({r.get("grounded_query_id") for r in grounded}) != len(grounded)
                    or len({r.get("grounded_sequence") for r in grounded}) != len(grounded)
                    or any(type(r.get("grounded_sequence")) is not int or r["grounded_sequence"] not in (1, 2)
                           for r in grounded)):
                raise ProviderBudgetBlocked("Final study provider ledger exceeds the exact two-web/four-sample scope")
        if self._grounded_retry() and (
                search_reservations or len(model_reservations) > 1
                or any(r.get("business_stage") or r.get("experiment_sample") or not r.get("grounded_query_id")
                       or not r.get("grounded_retry_of") or r.get("grounded_sequence") != 1
                       for r in model_reservations.values())):
            raise ProviderBudgetBlocked("Retry ledger permits only the one bound failed-query request")
        if len(search_reservations) > self.search_call_limit:
            raise ProviderBudgetBlocked("Provider ledger exceeds the three-request exact-job recovery allowance")
        if set(search_settlements) - set(search_reservations):
            raise ProviderBudgetBlocked("Search settlement has no matching reservation")
        for sequence, reserved_search in search_reservations.items():
            if reserved_search.get("provider") != "exa":
                raise ProviderBudgetBlocked("Search reservation provider is outside the authorized budget")
            reserved_search_cost = self._decimal(
                reserved_search.get("worst_case_cost_usd"), "search reservation"
            )
            if sequence in search_settlements:
                settled_search = search_settlements[sequence]
                if settled_search.get("provider") != reserved_search.get("provider"):
                    raise ProviderBudgetBlocked("Search settlement does not match its reservation")
                if self._decimal(settled_search.get("actual_cost_usd"), "search settlement") > reserved_search_cost:
                    raise ProviderBudgetBlocked("Search settlement exceeds its reservation")
        if set(model_settlements) - set(model_reservations):
            raise ProviderBudgetBlocked("Model settlement has no matching reservation")
        if len(model_reservations) > self.model_call_limit:
            raise ProviderBudgetBlocked(f"Provider ledger exceeds the {self.model_call_limit} model-call allowance")
        samples = [r["experiment_sample"] for r in model_reservations.values() if "experiment_sample" in r]
        if (any(not isinstance(s, str) or not re.fullmatch(r"[0-9a-f]{64}", s) for s in samples)
                or len(samples) > self.MAX_EXPERIMENT_SAMPLES or len(samples) != len(set(samples))
                or (samples and not is_experiment_business_job(self.job_key))):
            raise ProviderBudgetBlocked("The experiment sample ledger is invalid")
        for sequence, settlement in model_settlements.items():
            reservation = model_reservations[sequence]
            actual, reserved = settlement.get("model"), reservation.get("model")
            if actual != reserved and not (reserved == "gpt-6-luna" and
                                          isinstance(actual, str) and actual.startswith("gpt-6-luna-")):
                raise ProviderBudgetBlocked("Model settlement does not match its reservation")
            settled_cost = self._decimal(settlement.get("actual_cost_usd"), "model settlement")
            reserved_cost = self._decimal(reservation.get("worst_case_cost_usd"), "model reservation")
            if settled_cost > reserved_cost:
                raise ProviderBudgetBlocked("Model settlement exceeds its reservation")
            if reservation.get("experiment_sample") != settlement.get("experiment_sample"):
                raise ProviderBudgetBlocked("The settled sample does not match its experimental reservation")
        self.reservations = [model_reservations[key] for key in sorted(model_reservations)]
        self.settlements = model_settlements
        self.search_reserved = bool(search_reservations)
        self.search_settled = bool(search_reservations) and set(search_reservations) == set(search_settlements)
        self.search_reservations = search_reservations
        self.search_settlements = search_settlements
        return records, model_reservations, model_settlements, search_reservations, search_settlements

    def __enter__(self):
        self._token = _ACTIVE_OUTREACH_BUDGET.set(self)
        return self

    def __exit__(self, *_):
        _ACTIVE_OUTREACH_BUDGET.reset(self._token)

    @property
    def committed_and_reserved_cost(self):
        _, reservations, settlements, search_reservations, search_settlements = self._load_ledger()
        inherited = self._inherited_provider_summary or {}
        total = self._decimal(inherited.get("reserved_or_accounted_usd", 0), "inherited business spend")
        for sequence, reservation in search_reservations.items():
            settlement = search_settlements.get(sequence)
            if settlement is None:
                total += self._decimal(reservation.get("worst_case_cost_usd"), "search reservation")
            else:
                total += self._decimal(settlement.get("actual_cost_usd"), "search settlement")
        for sequence, reservation in reservations.items():
            settlement = settlements.get(sequence)
            if settlement is None:
                total += self._decimal(reservation.get("worst_case_cost_usd"), "model reservation")
                continue
            recorded = self._decimal(settlement.get("actual_cost_usd"), "model settlement")
            prompt = int(settlement.get("prompt_tokens", 0) or 0)
            completion = int(settlement.get("completion_tokens", 0) or 0)
            cached = int(settlement.get("cached_input_tokens", 0) or 0)
            write_value = settlement.get("cache_write_tokens")
            writes = int(write_value) if write_value is not None else max(0, prompt - cached)
            if cached < 0 or writes < 0 or cached + writes > prompt:
                raise ProviderBudgetBlocked("Persisted model cache usage is inconsistent")
            pricing = MODEL_TOKEN_PRICING["gpt-6-luna"]
            conservative = (
                Decimal(prompt - cached - writes) * Decimal(str(pricing["input"]))
                + Decimal(cached) * Decimal(str(pricing["cached_input"]))
                + Decimal(writes) * Decimal(str(pricing["cache_write"]))
                + Decimal(completion) * Decimal(str(pricing["output"]))
            ) / Decimal(1_000_000)
            total += max(recorded, conservative)
        return float(total)

    def public_spending_summary(self):
        """Counts and locally estimated usage; never claims a provider invoice."""
        _, model, model_done, search, search_done = self._load_ledger()
        rates = MODEL_TOKEN_PRICING["gpt-6-luna"]
        by_surface = {}
        for surface, contents in (("exa_search", False), ("exa_contents", True)):
            keys = {key for key, row in search.items() if bool(row.get("identity_url_sha256")) == contents}
            if contents and not keys:
                continue
            settled = [s for key, s in search_done.items() if key in keys]
            by_surface[surface] = {"requests_reserved": len(keys), "responses_settled": len(settled),
                                   "estimated_usd_by_known_usage": round(sum(float(s["actual_cost_usd"])
                                                                            for s in settled), 6)}
        for surface, kind in (("openai_semantic", "business_stage"),
                              ("openai_web_recommendations", "grounded_query_id"),
                              ("openai_controlled_experiment", "experiment_sample")):
            reserved = {key for key, record in model.items() if record.get(kind)}
            known = [row for key, row in model_done.items() if key in reserved]
            estimate = (sum(float(row["actual_cost_usd"]) for row in known) if kind != "grounded_query_id" else
                        sum(int(row.get("web_tool_calls") or 0) * .01
                            + (int(row.get("prompt_tokens") or 0) * max(rates["input"], rates["cache_write"])
                               + int(row.get("completion_tokens") or 0) * rates["output"]) / 1_000_000 for row in known))
            by_surface[surface] = {
                "requests_reserved": len(reserved), "responses_settled": len(known),
                "estimated_usd_by_known_usage": round(estimate, 6),
                "input_tokens": sum(int(row.get("prompt_tokens") or 0) for row in known),
                "output_tokens": sum(int(row.get("completion_tokens") or 0) for row in known),
            }
        inherited = self._inherited_provider_summary
        if inherited:
            for surface, fields in inherited["surfaces"].items():
                by_surface.setdefault(surface, {})
                for field, count in fields.items():
                    by_surface[surface][field] = round(by_surface[surface].get(field, 0) + count, 6)
        return {"currency": "USD", "surfaces": by_surface,
                "reused_earlier_checkpoint": inherited is not None,
                "inherited_accounted_usd": inherited["reserved_or_accounted_usd"] if inherited else 0,
                "estimated_usd_by_known_usage": round(sum(row["estimated_usd_by_known_usage"]
                                                           for row in by_surface.values()), 6),
                "reserved_or_accounted_usd": round(self.committed_and_reserved_cost, 6),
                "configured_ceiling_usd": float(self._business_v3_cost_cap),
                "unresolved_provider_usage": self.has_unsettled_provider(), "is_invoice": False}

    def _ensure_capacity(self, additional_cost: float):
        current = self._decimal(self.committed_and_reserved_cost, "cumulative budget")
        additional = self._decimal(additional_cost, "new reservation")
        cap = self._business_v3_cost_cap if self._business_v3_authorized else self.MAX_CUMULATIVE_COST_USD
        if current + additional > cap:
            raise ProviderBudgetBlocked(
                f"The ${cap:.2f} combined Exa/OpenAI job budget would be exceeded "
                f"(settled and reserved: ${current:.6f}; requested reserve: ${additional:.6f})"
            )

    def recovery_search_authorized(self) -> bool:
        configured = {
            item.strip() for item in os.environ.get("GEO_OUTREACH_RECOVERY_SEARCH_ALLOWLIST", "").split(",")
            if item.strip()
        }
        _, _, _, reservations, settlements = self._load_ledger()
        return (
            configured == {self.job_key}
            and 1 <= len(reservations) < self.MAX_SEARCH_REQUESTS
            and set(reservations) == set(settlements)
            and sorted(reservations) == list(range(1, len(reservations) + 1))
            and all(reservations[n].get("provider") == "exa" for n in reservations)
            # An authorization event without a reservation is safe to resume:
            # the provider call cannot start until reserve_search persists the
            # reservation. reserve_search will reuse that event idempotently.
        )

    def visibility_search_pending(self, sequence: int, query_id: str) -> bool:
        _, _, _, reservations, settlements = self._load_ledger()
        prior = reservations.get(sequence)
        if not prior or prior.get("visibility_query_id") != query_id:
            raise ProviderBudgetBlocked("Visibility checkpoint and search reservation do not match")
        return sequence not in settlements

    def reserve_identity_contents(self, listing_url: str, observation_id: str) -> int:
        """Allow one exact listing fetch, distinct from a new search or recommendation."""
        from urllib.parse import urlsplit
        parsed = urlsplit(listing_url)
        if (not self._business_v3_authorized or self._inherited_provider_summary is None
                or not self.job_key.endswith(":" + EXPERIMENT_REFINEMENT_VERSION)
                or parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
                or not isinstance(observation_id, str) or not observation_id
                or self.has_unsettled_provider() or self.search_reservations):
            raise ProviderBudgetBlocked("Listing evidence requires an unused, inherited, settled refinement budget")
        self._ensure_capacity(self.IDENTITY_CONTENTS_CAP_USD)
        event = {"record_id": f"outreach-budget:{self.job_key}:search:1:reserve", "event": "reserve_search",
                 "job_key": self.job_key, "provider": "exa", "max_results": 1, "sequence": 1,
                 "worst_case_cost_usd": self.IDENTITY_CONTENTS_CAP_USD,
                 "identity_url_sha256": hashlib.sha256(listing_url.encode()).hexdigest(),
                 "identity_observation_id": observation_id}
        self.store.append("outreach_provider_budget", event)
        if self._load_ledger()[3].get(1) != event:
            raise ProviderBudgetBlocked("Listing evidence reservation could not be persisted")
        return 1

    def identity_contents_pending(self, sequence: int, listing_url: str, observation_id: str) -> bool:
        _, _, _, reserved, settled = self._load_ledger()
        event = reserved.get(sequence) or {}
        if (event.get("identity_url_sha256") != hashlib.sha256(listing_url.encode()).hexdigest()
                or event.get("identity_observation_id") != observation_id):
            raise ProviderBudgetBlocked("Listing response does not match the reserved source")
        return sequence not in settled

    def settle_identity_contents(self, sequence: int, returned_documents: int, cost_usd=None):
        _, _, _, reserved, settled = self._load_ledger()
        event = reserved.get(sequence) or {}
        cost = self._decimal(self.IDENTITY_CONTENTS_CAP_USD if cost_usd is None else cost_usd, "listing usage")
        if (not event.get("identity_url_sha256") or sequence in settled or type(returned_documents) is not int
                or returned_documents not in (0, 1) or cost > self._decimal(event["worst_case_cost_usd"], "listing reserve")):
            raise ProviderBudgetBlocked("Listing response exceeded or did not match its bound")
        self.store.append("outreach_provider_budget", {
            "record_id": f"outreach-budget:{self.job_key}:search:{sequence}:settle", "event": "settle_search",
            "job_key": self.job_key, "provider": "exa", "sequence": sequence, "returned_documents": returned_documents,
            "actual_cost_usd": float(cost), "identity_url_sha256": event["identity_url_sha256"],
            "cost_basis": "conservative_listing_cap" if cost_usd is None else "reported_listing_usage"})
        self._load_ledger()

    def reserve_search(self, provider_name: str, *, visibility_query_id: str | None = None,
                       visibility_sequence: int | None = None):
        provider = provider_name.lower()
        if (self.job_key.endswith(":" + EXPERIMENT_DEPTH_RETRY_VERSION) or self._source_locked_study()
                or self._final_study() or self._grounded_retry()):
            raise ProviderBudgetBlocked("The exact depth continuation cannot perform new searches")
        if self.job_key.endswith(":" + EXPERIMENT_REFINEMENT_VERSION):
            raise ProviderBudgetBlocked("Refinement cannot replay discovery searches")
        if provider != "exa":
            raise ProviderBudgetBlocked("This durable job is restricted to Exa search requests")
        records, _, _, reservations, settlements = self._load_ledger()
        if set(reservations) - set(settlements):
            raise ProviderBudgetBlocked("A previous search has an unresolved billable outcome; recovery search is forbidden")
        sequence = len(reservations) + 1
        if self._depth_study() and (
                self._inherited_provider_summary is None or not self._business_v3_authorized
                or sequence > 2 or visibility_query_id is None or visibility_sequence != sequence):
            raise ProviderBudgetBlocked("Depth discovery is restricted to two new planned Exa queries")
        if sequence > self.search_call_limit:
            raise ProviderBudgetBlocked("This durable job has exhausted its three-request exact-job recovery allowance")
        visibility = visibility_query_id is not None
        if self._routine_business():
            plan = getattr(self, "_routine_queries", ())
            if (not self._business_v3_authorized or type(visibility_sequence) is not int
                    or not 1 <= visibility_sequence <= len(plan) or visibility_sequence != sequence
                    or plan[visibility_sequence - 1][0] != visibility_query_id):
                raise ProviderBudgetBlocked("Routine search must match the exact frozen query and slot")
        if is_experiment_business_job(self.job_key) and not visibility:
            raise ProviderBudgetBlocked("Experimental business retrieval requires a frozen visibility query")
        if visibility:
            revision = is_experiment_business_job(self.job_key)
            slots = {r.get("visibility_sequence", r.get("sequence")) for r in reservations.values()}
            if (not visibility_query_id or type(visibility_sequence) is not int
                    or not 1 <= visibility_sequence <= self.search_call_limit
                    or (not revision and sequence != visibility_sequence)
                    or visibility_sequence in slots or not self._visibility_authorized()
                    or self.has_unsettled_model()
                    or any(not row.get("visibility_query_id") or row["visibility_query_id"] == visibility_query_id
                           for row in reservations.values())):
                raise ProviderBudgetBlocked("New visibility searches require an exact versioned job and a unique planned query")
        elif any(row.get("visibility_query_id") for row in reservations.values()):
            raise ProviderBudgetBlocked("Legacy recovery and versioned discovery searches cannot share a provider budget")
        elif sequence > 1:
            if not self.recovery_search_authorized():
                raise ProviderBudgetBlocked("An additional search requires an exact-job recovery allowlist and fully reconciled prior searches")
            prior = reservations[sequence - 1]
            if sequence - 1 not in settlements:
                raise ProviderBudgetBlocked("The previous search outcome is unresolved; recovery search is forbidden")
            # Append explicit authorization evidence before reserving or calling Exa.
            if not any(record.get("event") == "authorize_search_recovery" and record.get("sequence") == sequence for record in records):
                self.store.append("outreach_provider_budget", {
                    "record_id": f"outreach-budget:{self.job_key}:search-recovery:{sequence}:authorized",
                    "event": "authorize_search_recovery", "job_key": self.job_key,
                    "sequence": sequence, "prior_sequence": sequence - 1,
                    "prior_settlement_record_id": settlements[sequence - 1].get("record_id"),
                    "authorization_source": "GEO_OUTREACH_RECOVERY_SEARCH_ALLOWLIST",
                    "recovery_basis": "prior_search_settled_but_retrieval_evidence_failed_the_configured_quality_threshold",
                })
        cost = self.SEARCH_COST_USD[provider]
        self._ensure_capacity(cost)
        self.store.append("outreach_provider_budget", {
            "record_id": f"outreach-budget:{self.job_key}:search:{sequence}:reserve", "event": "reserve_search",
            "job_key": self.job_key, "provider": provider, "max_results": 10,
            "sequence": sequence,
            "worst_case_cost_usd": cost,
            **({"visibility_query_id": visibility_query_id, "visibility_sequence": visibility_sequence}
               if visibility and is_experiment_business_job(self.job_key)
               else {"visibility_query_id": visibility_query_id} if visibility else {}),
        })
        self._load_ledger()
        return sequence

    def settle_search(self, provider_name: str, returned_documents: int):
        provider = provider_name.lower()
        _, _, _, reservations, settlements = self._load_ledger()
        pending = [sequence for sequence in reservations if sequence not in settlements]
        if len(pending) != 1 or provider not in self.SEARCH_COST_USD:
            raise ProviderBudgetBlocked("Search usage cannot be settled against this job's reservation")
        sequence = pending[0]
        reservation = reservations[pending[0]]
        if reservation.get("identity_url_sha256"):
            raise ProviderBudgetBlocked("Only the bound contents handler may settle listing evidence")
        if int(returned_documents) < 0 or int(returned_documents) > int(reservation.get("max_results") or 5):
            raise ProviderBudgetBlocked("Search response exceeded its reserved result limit")
        self.store.append("outreach_provider_budget", {
            "record_id": f"outreach-budget:{self.job_key}:search:{sequence}:settle",
            "event": "settle_search", "job_key": self.job_key,
            "provider": provider, "sequence": sequence, "returned_documents": int(returned_documents),
            "actual_cost_usd": self.SEARCH_COST_USD[provider],
        })
        self._load_ledger()

    def reserve_model(self, model: str, messages: list[dict], max_output_tokens: int, *,
                      grounded_query_id: str | None = None, grounded_sequence: int | None = None,
                      business_stage: str | None = None, experiment_sample: str | None = None) -> int:
        _, existing_reservations, existing_settlements, search_reservations, search_settlements = self._load_ledger()
        if model != "gpt-6-luna":
            raise ProviderBudgetBlocked("Outreach research is restricted to the bounded GPT-6 Luna model path")
        if self._grounded_retry():
            bound = self._grounded_retry_plan
            if (not self._business_v3_authorized or self._inherited_provider_summary is None or not bound
                    or business_stage is not None or experiment_sample is not None
                    or type(grounded_sequence) is not int or grounded_sequence != 1 or len(messages) != 2
                    or (grounded_query_id, messages[1].get("content"), messages[0].get("content")) != bound[:3]):
                raise ProviderBudgetBlocked("Grounded retry permits only the exact previously failed query")
        if self._final_study():
            if (not self._business_v3_authorized or self._inherited_provider_summary is None or business_stage is not None):
                raise ProviderBudgetBlocked("Final study requires an inherited budget and forbids semantic calls")
            if experiment_sample is None:
                if (not self._final_grounded_plan or type(grounded_sequence) is not int or grounded_sequence not in (1, 2)
                        or len(messages) != 2
                        or (grounded_query_id, messages[1].get("content")) != self._final_grounded_plan[grounded_sequence - 1]):
                    raise ProviderBudgetBlocked("Grounded request is not in the exact expanded query plan")
            elif sum(bool(row.get("experiment_sample")) for row in existing_reservations.values()) >= 4:
                raise ProviderBudgetBlocked("Final study permits only one four-answer paired plan")
        if self._source_locked_study() and (business_stage is not None or not experiment_sample):
            raise ProviderBudgetBlocked("The source-locked continuation permits only the exact candidate samples")
        if self._depth_study() and (
                not self._business_v3_authorized or self._inherited_provider_summary is None
                or grounded_query_id is not None or grounded_sequence is not None
                or (business_stage is not None and business_stage != "analysis")
                or (business_stage is None and not experiment_sample)):
            raise ProviderBudgetBlocked("Depth study allows one funded analysis and bounded candidate samples only")
        refinement = self.job_key.endswith(":" + EXPERIMENT_REFINEMENT_VERSION)
        if refinement and (not self._inherited_provider_summary or grounded_query_id or experiment_sample
                or business_stage not in {"analysis", "analysis_correction"}):
            raise ProviderBudgetBlocked("Refinement permits only the missing analysis, not new discovery or paired samples")
        if (is_experiment_business_job(self.job_key)
                and (not self._business_v3_authorized
                     or not any((grounded_query_id, business_stage, experiment_sample)))):
            raise ProviderBudgetBlocked("Research revision calls require a trusted, explicit stage or sample binding")
        if set(search_reservations) - set(search_settlements):
            raise ProviderBudgetBlocked("An earlier search request has an unresolved billable outcome; reconciliation is required")
        if any(sequence not in existing_settlements for sequence in existing_reservations):
            raise ProviderBudgetBlocked("An earlier model request has an unresolved billable outcome; reconciliation is required")
        if len(existing_reservations) >= self.model_call_limit:
            raise ProviderBudgetBlocked(f"The durable job has exhausted its {self.model_call_limit} model-call allowance")
        output_cap = (self.GROUNDED_RETRY_MAX_OUTPUT_TOKENS if self._grounded_retry() else
                      2800 if business_stage and self._business_v3_authorized else self.MAX_OUTPUT_TOKENS_PER_CALL)
        if max_output_tokens < 1 or max_output_tokens > output_cap:
            raise ProviderBudgetBlocked("Model output token cap exceeds the one-job budget")
        input_bytes = sum(len(str(message.get("content") or "").encode("utf-8")) for message in messages)
        if input_bytes > self.MAX_INPUT_BYTES_PER_CALL:
            raise ProviderBudgetBlocked("Model input exceeds the one-job token cap")
        pricing = MODEL_TOKEN_PRICING[model]
        worst = (
            self.MAX_INPUT_TOKENS_PER_CALL / 1_000_000 * max(pricing["input"], pricing["cache_write"])
            + max_output_tokens / 1_000_000 * pricing["output"]
        )
        if experiment_sample is not None:
            samples = {row.get("experiment_sample") for row in existing_reservations.values()
                       if row.get("experiment_sample")}
            if (not is_experiment_business_job(self.job_key) or not self._business_v3_authorized
                    or grounded_query_id is not None or grounded_sequence is not None or business_stage is not None
                    or not isinstance(experiment_sample, str) or not re.fullmatch(r"[0-9a-f]{64}", experiment_sample)
                    or experiment_sample in samples or len(samples) >= self.MAX_EXPERIMENT_SAMPLES):
                raise ProviderBudgetBlocked("The requested sample does not match the authorized controlled plan")
        elif business_stage is not None:
            stages = {row.get("business_stage") for row in existing_reservations.values()}
            if (not self._business_v3_authorized or grounded_query_id is not None
                    or (business_stage not in {"understanding", "analysis"}
                        and not ((refinement or self._routine_business()) and business_stage == "analysis_correction" and "analysis" in stages))
                    or business_stage in stages
                    or (business_stage == "understanding" and existing_reservations)
                    or (business_stage == "analysis" and "understanding" not in stages
                        and self._inherited_provider_summary is None)):
                raise ProviderBudgetBlocked("Semantic stage does not match the authorized business plan")
        elif grounded_query_id is not None:
            prior_grounded = [row for row in existing_reservations.values() if row.get("grounded_query_id")]
            next_grounded = len(prior_grounded) + 1
            revision = is_experiment_business_job(self.job_key)
            limit = 5 if self._routine_business() else 3
            if self._routine_business():
                plan = getattr(self, "_routine_queries", ())
                if (type(grounded_sequence) is not int or not 1 <= grounded_sequence <= len(plan)
                        or len(messages) != 2 or grounded_sequence != next_grounded
                        or plan[grounded_sequence - 1] != (grounded_query_id, messages[1].get("content"))):
                    raise ProviderBudgetBlocked("Routine grounding must match the exact frozen query and slot")
            if (not grounded_query_id or not self._visibility_authorized()
                    or os.environ.get("GEO_OUTREACH_OPENAI_WEB_MODEL", "").strip() != model
                    or not 1 <= next_grounded <= limit or type(grounded_sequence) is not int
                    or not 1 <= grounded_sequence <= limit or (not revision and grounded_sequence != next_grounded)
                    or any(row["grounded_query_id"] == grounded_query_id or row.get("grounded_sequence") == grounded_sequence
                           for row in prior_grounded)
                    or any(not row.get("grounded_query_id") and row.get("business_stage") != "understanding"
                           for row in existing_reservations.values())):
                raise ProviderBudgetBlocked("Grounded measurement requires an approved versioned job and unspent query")
            worst = self.EXPERIMENT_REVISION_GROUNDED_RESERVATION_USD if revision else 0.50
        elif any(record.get("grounded_query_id") or record.get("business_stage") or record.get("experiment_sample")
                 for record in existing_reservations.values()):
            raise ProviderBudgetBlocked("Legacy model requests cannot share the business research allowance")
        self._ensure_capacity(worst)
        sequence = max(existing_reservations.keys() or [0]) + 1
        self.store.append("outreach_provider_budget", {
            "record_id": f"outreach-budget:{self.job_key}:model:{sequence}:reserve",
            "event": "reserve_model", "job_key": self.job_key, "sequence": sequence,
            "model": model, "input_token_limit": self.MAX_INPUT_TOKENS_PER_CALL,
            "output_token_limit": max_output_tokens, "worst_case_cost_usd": worst,
            **({"grounded_query_id": grounded_query_id, "grounded_sequence": grounded_sequence}
               if grounded_query_id is not None else {}),
            **({"business_stage": business_stage} if business_stage is not None else {}),
            **({"experiment_sample": experiment_sample} if experiment_sample is not None else {}),
            **({"grounded_retry_of": self._grounded_retry_plan[3]} if self._grounded_retry() else {}),
        })
        self.reservations.append({"sequence": sequence, "input_token_limit": self.MAX_INPUT_TOKENS_PER_CALL,
                                  "output_token_limit": max_output_tokens,
                                  "worst_case_cost_usd": worst})
        return sequence

    def settle_model(self, sequence: int, model: str, usage):
        if usage is None or (model not in MODEL_TOKEN_PRICING and not model.startswith("gpt-6-luna-")):
            raise ProviderBudgetBlocked("Provider usage or pricing is unavailable; reservation remains charged")
        _, reservations, settlements, _, _ = self._load_ledger()
        reservation = reservations.get(int(sequence))
        if reservation is None or int(sequence) in settlements or reservation.get("grounded_query_id"):
            raise ProviderBudgetBlocked("Model usage cannot be settled against this job's reservation")
        if model != reservation.get("model") and not model.startswith("gpt-6-luna-"):
            raise ProviderBudgetBlocked("Actual model does not match the reserved model")
        prompt = int(getattr(usage, "prompt_tokens", 0) or 0)
        completion = int(getattr(usage, "completion_tokens", 0) or 0)
        if prompt > int(reservation["input_token_limit"]) or completion > int(reservation["output_token_limit"]):
            raise ProviderBudgetBlocked("Actual provider usage exceeded its reserved token bound")
        cost, cached, writes, write_reported = self._usage_cost(usage, prompt, completion)
        reserved = self._decimal(reservation.get("worst_case_cost_usd"), "model reservation")
        if cost > reserved:
            raise ProviderBudgetBlocked("Actual provider cost exceeded its reservation; reservation remains charged")
        self.store.append("outreach_provider_budget", {
            "record_id": f"outreach-budget:{self.job_key}:model:{sequence}:settle",
            "event": "settle_model", "job_key": self.job_key, "sequence": sequence,
            "model": model, "prompt_tokens": prompt, "cached_input_tokens": cached,
            "cache_write_tokens": writes, "cache_write_usage_reported": write_reported,
            "completion_tokens": completion, "actual_cost_usd": float(cost),
            "cost_basis": "provider_usage_with_conservative_cache_write_assumption",
            **({"experiment_sample": reservation["experiment_sample"]} if reservation.get("experiment_sample") else {}),
        })
        self.settlements[sequence] = {"actual_cost_usd": float(cost)}

    def has_unsettled_model(self) -> bool:
        _, reservations, settlements, _, _ = self._load_ledger()
        return bool(set(reservations) - set(settlements))

    def has_unsettled_provider(self) -> bool:
        _, model, model_settled, search, search_settled = self._load_ledger()
        return bool(set(model) - set(model_settled) or set(search) - set(search_settled))

    def only_unsettled_controlled_samples(self) -> bool:
        """A previously archived experiment may be replayed, never re-requested."""
        _, reservations, settlements, searches, search_settlements = self._load_ledger()
        pending = set(reservations) - set(settlements)
        return bool(pending and not (set(searches) - set(search_settlements))
                    and all(reservations[seq].get("experiment_sample") for seq in pending))

    def experiment_sample_reservation(self, sample_id: str):
        _, reservations, _, _, _ = self._load_ledger()
        return next((seq for seq, row in reservations.items() if row.get("experiment_sample") == sample_id), None)

    def experiment_sample_pending(self, sequence: int, sample_id: str) -> bool:
        _, reservations, settlements, _, _ = self._load_ledger()
        if not reservations.get(sequence) or reservations[sequence].get("experiment_sample") != sample_id:
            raise ProviderBudgetBlocked("The experimental response does not match its immutable sample reservation")
        return sequence not in settlements

    def semantic_model_pending(self, sequence: int, stage: str) -> bool:
        _, reservations, settlements, _, _ = self._load_ledger()
        if not reservations.get(sequence) or reservations[sequence].get("business_stage") != stage:
            raise ProviderBudgetBlocked("Semantic checkpoint does not match its reservation")
        return sequence not in settlements

    def has_unsettled_grounded_model(self) -> bool:
        _, reservations, settlements, _, _ = self._load_ledger()
        return any(record.get("grounded_query_id") and seq not in settlements
                   for seq, record in reservations.items())

    def grounded_model_pending(self, sequence: int, query_id: str) -> bool:
        _, reservations, settlements, _, _ = self._load_ledger()
        if not reservations.get(sequence) or reservations[sequence].get("grounded_query_id") != query_id:
            raise ProviderBudgetBlocked("Grounded evidence does not match a reserved query")
        return sequence not in settlements

    @property
    def grounded_web_action_limit(self) -> int:
        # A single Responses request may expose search plus a follow-up page
        # action. The v3 authorization and monetary reservation stay unchanged.
        return 2 if self._business_v3_authorized else 1

    def settle_grounded_model(self, sequence, query_id, observation):
        if not self.grounded_model_pending(sequence, query_id):
            raise ProviderBudgetBlocked("Grounded query already settled")
        _, reservations, _, _, _ = self._load_ledger()
        reservation = reservations[sequence]
        usage = observation.get("provider_usage") or {}
        prompt, completion = usage.get("input_tokens"), usage.get("output_tokens")
        model, tools = observation.get("model"), observation.get("web_tool_calls")
        response_id = observation.get("provider_response_id")
        # Usage reconciliation is independent of whether the captured answer
        # met evidence rules. Never rewrite an UNAVAILABLE observation to spend.
        if (observation.get("query_id") != query_id or not isinstance(response_id, str) or not response_id.strip()
                or not isinstance(model, str) or not (model == "gpt-6-luna" or model.startswith("gpt-6-luna-"))
                or type(tools) is not int or not 0 <= tools <= self.grounded_web_action_limit
                or type(prompt) is not int or not 0 <= prompt <= self.MAX_GROUNDED_INPUT_TOKENS
                or type(completion) is not int or not 0 <= completion <= reservation["output_token_limit"]):
            raise ProviderBudgetBlocked("Provider usage is incomplete; the full grounded reservation stays charged")
        if is_experiment_business_job(self.job_key):
            pricing = MODEL_TOKEN_PRICING["gpt-6-luna"]
            estimate = ((Decimal(prompt) * Decimal(str(max(pricing["input"], pricing["cache_write"])))
                         + Decimal(completion) * Decimal(str(pricing["output"]))) / Decimal(1_000_000)
                        + Decimal(tools) * self.GROUNDED_WEB_COST_PER_ACTION_USD)
            if estimate > self._decimal(reservation["worst_case_cost_usd"], "grounded reservation"):
                raise ProviderBudgetBlocked("Reported web usage exceeded its held reservation")
        self.store.append("outreach_provider_budget", {
            "record_id": f"outreach-budget:{self.job_key}:model:{sequence}:settle",
            "event": "settle_model", "job_key": self.job_key, "sequence": sequence,
            "model": reservation["model"], "prompt_tokens": prompt, "completion_tokens": completion,
            "grounded_query_id": query_id, "provider_response_id": observation["provider_response_id"],
            "web_tool_calls": tools, "actual_cost_usd": reservation["worst_case_cost_usd"],
            "cost_basis": "bounded_conservative_grounded_allowance_not_invoice",
        })
        self._load_ledger()

    @staticmethod
    def request_fingerprint(model: str, messages: list[dict], purpose: str, parameters=None) -> str:
        material = json.dumps({"model": model, "messages": messages, "purpose": purpose,
                               "parameters": parameters or {}},
                              ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(material.encode("utf-8")).hexdigest()

    def replay_model_response(self, model: str, messages: list[dict], purpose: str, count: int = 1, parameters=None):
        """Return an exact prior response for this experiment without provider spend."""
        if self.experiment_id is None:
            return None
        fingerprint = self.request_fingerprint(model, messages, purpose, parameters)
        _, reservations, settlements, _, _ = self._load_ledger()
        response_records=(self.store.records_for_job("outreach_model_response",self.job_key)
            if hasattr(self.store,"records_for_job") else self.store.records("outreach_model_response"))
        records = sorted(
            (row for row in response_records
             if row.get("job_key") == self.job_key
             and row.get("experiment_id") == self.experiment_id
             and row.get("request_fingerprint") == fingerprint
             and row.get("purpose") == purpose
             and row.get("model") == model
             and row.get("attempt_id") != self.attempt_id
             and row.get("record_id") not in self.replayed_response_ids
             and int(row.get("reservation_sequence", 0)) in reservations
             and int(row.get("reservation_sequence", 0)) in settlements),
            key=lambda row: int(row.get("reservation_sequence", 0)),
        )
        for row in records:
            outputs = row.get("raw_outputs") or []
            if len(outputs) == count:
                self.replayed_response_ids.add(row["record_id"])
                self.last_response_sequence = int(row["reservation_sequence"])
                self.last_response_record = row
                return outputs
        return None

    def persist_model_response(self, sequence: int, response, model: str, messages: list[dict], purpose: str, parameters=None):
        """Archive provider output before parsing; unresolved archive writes fail closed."""
        _, reservations, _, _, _ = self._load_ledger()
        reservation = reservations.get(int(sequence))
        if reservation is None or int(sequence) in self.settlements:
            raise ProviderBudgetBlocked("Provider response has no unsettled model reservation")
        choices = sorted(getattr(response, "choices", []) or [], key=lambda choice: choice.index)
        outputs = [choice.message.content or "" for choice in choices]
        finish_reasons = [getattr(choice, "finish_reason", None) for choice in choices]
        usage = getattr(response, "usage", None)
        usage_data = None
        if usage is not None:
            details = self._field(usage, "prompt_tokens_details", "input_tokens_details")
            usage_data = {
                "prompt_tokens": int(self._field(usage, "prompt_tokens") or 0),
                "completion_tokens": int(self._field(usage, "completion_tokens") or 0),
                "total_tokens": int(self._field(usage, "total_tokens") or 0),
                "cached_input_tokens": int(self._field(details, "cached_tokens", "cached_input_tokens") or 0),
                "cache_write_tokens": self._field(details, "cache_write_tokens", "cache_creation_tokens"),
            }
        request_id = getattr(response, "id", None)
        response_record = {
            "record_id": f"outreach-response:{self.job_key}:model:{sequence}",
            "job_key": self.job_key,
            "attempt_id": self.attempt_id,
            "experiment_id": self.experiment_id,
            "provider_request_id": request_id,
            "request_fingerprint": self.request_fingerprint(model, messages, purpose, parameters),
            "purpose": purpose,
            "reservation_sequence": int(sequence),
            "model": str(getattr(response, "model", None) or model),
            "usage": usage_data,
            "raw_outputs": outputs,
            "finish_reasons": finish_reasons,
            "parser_status": "pending",
        }
        self.store.append("outreach_model_response", response_record)
        self.last_response_sequence = int(sequence)
        self.last_response_record = response_record

    def record_response_validation(self, status: str, *, result=None):
        """Append parser/application outcome without duplicating raw provider text."""
        sequence = self.last_response_sequence
        if sequence is None:
            return
        from hashlib import sha256
        raw=getattr(self,"last_response_record",None)
        if raw is None:
            response_records=(self.store.records_for_job("outreach_model_response",self.job_key)
                if hasattr(self.store,"records_for_job") else self.store.records("outreach_model_response"))
            raw=next((item for item in response_records if item.get("reservation_sequence")==sequence),None)
        if raw is None:
            raise ProviderBudgetBlocked("The durable provider response archive is missing")
        result_text = None
        result_digest = ""
        if result is not None:
            result_text = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False, sort_keys=True)
            result_digest = sha256(result_text.encode("utf-8")).hexdigest()
        payload = {
            "record_id": f"outreach-response:{self.job_key}:model:{sequence}:validation:{self.attempt_id}:{status}:{result_digest}",
            "job_key": self.job_key,
            "attempt_id": self.attempt_id,
            "source_attempt_id": raw["attempt_id"],
            "provider_request_id": raw.get("provider_request_id"),
            "reservation_sequence": sequence,
            "raw_output_sha256": sha256("\n".join(raw.get("raw_outputs") or []).encode("utf-8")).hexdigest(),
            "parser_status": status,
        }
        if result is not None:
            payload["transformed_result"] = result_text
            payload["transformed_result_sha256"] = result_digest
        self.store.append("outreach_model_response_validation", payload)

def active_outreach_budget():
    return _ACTIVE_OUTREACH_BUDGET.get()


def record_active_provider_response_validation(status: str, *, result=None):
    budget = active_outreach_budget()
    if budget is not None:
        budget.record_response_validation(status, result=result)


class TokenUsageProfiler:
    def __init__(self):
        self.calls = []
        self._token = None

    def __enter__(self):
        self._token = _ACTIVE_PROFILER.set(self)
        return self

    def __exit__(self, *_):
        _ACTIVE_PROFILER.reset(self._token)

    def record(self, *, purpose, requested_model, actual_model, usage, latency_ms):
        prompt = int(getattr(usage, "prompt_tokens", 0) or 0)
        completion = int(getattr(usage, "completion_tokens", 0) or 0)
        pricing = MODEL_PRICING.get(actual_model) or MODEL_PRICING.get(requested_model)
        if pricing is None and actual_model.startswith("gpt-6-luna-"):
            pricing = MODEL_PRICING["gpt-6-luna"]
        if pricing is None:
            raise ValueError(f"No verified pricing configured for actual model {actual_model!r}")
        if actual_model == "gpt-6-luna" or actual_model.startswith("gpt-6-luna-"):
            accounted_cost, cached, cache_writes, cache_write_reported = OutreachProviderBudget._usage_cost(
                usage, prompt, completion
            )
            cost = float(accounted_cost)
        else:
            cached, cache_writes, cache_write_reported = 0, 0, False
            cost = prompt / 1_000_000 * pricing[0] + completion / 1_000_000 * pricing[1]
        self.calls.append(ProviderCallUsage(
            purpose=purpose,
            requested_model=requested_model,
            actual_model=actual_model,
            prompt_tokens=prompt,
            cached_input_tokens=cached,
            cache_write_tokens=cache_writes,
            cache_write_usage_reported=cache_write_reported,
            completion_tokens=completion,
            total_tokens=prompt + completion,
            latency_ms=latency_ms,
            estimated_cost_usd=cost,
        ))

    def summary(self):
        grouped = {}
        for call in self.calls:
            grouped.setdefault(call.purpose, []).append(call)
        result = []
        for purpose, calls in sorted(grouped.items()):
            result.append({
                "purpose": purpose,
                "models": sorted({call.actual_model for call in calls}),
                "calls": len(calls),
                "average_prompt_tokens": statistics.fmean(call.prompt_tokens for call in calls),
                "average_cached_input_tokens": statistics.fmean(call.cached_input_tokens for call in calls),
                "average_cache_write_tokens": statistics.fmean(call.cache_write_tokens for call in calls),
                "average_completion_tokens": statistics.fmean(call.completion_tokens for call in calls),
                "average_total_tokens": statistics.fmean(call.total_tokens for call in calls),
                "average_latency_ms": statistics.fmean(call.latency_ms for call in calls),
                "average_cost_usd": statistics.fmean(call.estimated_cost_usd for call in calls),
                "actual_cost_usd": sum(call.estimated_cost_usd for call in calls),
            })
        return result

    def export(self, output_dir: Path):
        output_dir.mkdir(parents=True, exist_ok=True)
        rows = [asdict(call) for call in self.calls]
        with (output_dir / "provider_calls.csv").open("w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=list(rows[0]) if rows else ["purpose"])
            writer.writeheader(); writer.writerows(rows)
        (output_dir / "provider_calls.json").write_text(json.dumps(rows, indent=2), encoding="utf-8")


def record_provider_usage(**kwargs):
    profiler = _ACTIVE_PROFILER.get()
    if profiler is not None:
        profiler.record(**kwargs)


def measured_stage_projection(stage: str, *, subjective: bool = True, profile_path: Path | None = None):
    """Aggregate the persisted real-pipeline token profile for one stage."""
    path = profile_path or DEFAULT_COST_PROFILE_PATH
    if not path.is_file():
        raise FileNotFoundError(
            f"Measured cost profile not found at {path}. "
            "Run profile_geo_replication_cost.py first."
        )
    payload = json.loads(path.read_text(encoding="utf-8"))
    rows = [
        row for row in payload.get("projections", [])
        if row.get("stage") == stage
        and (subjective or row.get("purpose") != "subjective_evaluation")
    ]
    if not rows:
        raise ValueError(f"Measured cost profile contains no projection for {stage!r}.")
    by_purpose = {row["purpose"]: row for row in rows}
    return {
        "profile_path": str(path),
        "profile_queries": payload.get("profile_queries"),
        "rows": rows,
        "answer_calls": by_purpose.get("answer_generation", {}).get("provider_calls", 0),
        "rewrite_calls": by_purpose.get("strategy_rewrite", {}).get("provider_calls", 0),
        "subjective_judge_calls": by_purpose.get("subjective_evaluation", {}).get("provider_calls", 0),
        "total_calls": sum(row["provider_calls"] for row in rows),
        "prompt_tokens": sum(row["prompt_tokens"] for row in rows),
        "completion_tokens": sum(row["completion_tokens"] for row in rows),
        "total_tokens": sum(row["total_tokens"] for row in rows),
        "runtime_seconds": sum(row["estimated_runtime_seconds"] for row in rows),
        "cost_usd": sum(row["estimated_cost_usd"] for row in rows),
    }
