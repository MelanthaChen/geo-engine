# Engine research and integration reference

[Engine home](../README.md) · [Operations](operations.md)

## Distinguish the research paths

**Outreach study:** authorized invitation → versioned business profile → durable Engine job → property and audit → controlled comparison → result envelope → Outreach administrator review. The Engine does not collect forms, send mail, publish a recommendation to the business website or prove an improvement in commercial search rankings.

**Standalone Engine:** [browser routes](../frontend/src/App.tsx) expose a property dashboard, Website Audit, Experiment Lab, Teacher Pipeline, Predictor, content, publishing, citations, history and settings. The [client](../frontend/src/api/client.ts) reads the selected property ID from local storage and adds it to most requests. A property selection scopes views; it is not authentication. Do not assume all exports are restricted to that selection.

## Durable API contract

The [FastAPI integration router](../backend/app/api/v1/integration_routes.py) uses the prefix `/api/v1/integration`. Use server-side bearer authorization with the shared handoff credential. Do not put tokens in URLs, browser builds, issue reports or shell history. This table describes application calls, **not** a sequence of probes: both POST operations below write state and advancement may spend money.

| Method and relative route | Contract |
| --- | --- |
| GET /health | Unauthenticated registration-only readiness, not a research test. The root /health endpoint reports general service health. |
| GET /outreach-capabilities | Reports the outreach-durable/v1 contract, enabled flag and presence of credentials. Connectivity is explicitly unverified. Does not establish eligibility, ledger capacity or access to a particular job. |
| POST /outreach-jobs | Full authorized profile plus Idempotency-Key. A new job is queued; the same key and identical payload return existing state. A changed payload under that key is rejected. |
| GET /outreach-jobs/{job_key} | Returns job ID, status, property/audit/experiment IDs, opportunity IDs, result, error and timestamps. Authenticate first and keep the response private. |
| POST /outreach-advance/{job_key} | One bounded synchronous attempt. An external caller must coordinate progress. A timeout does not mean the attempt had no effect. |
| GET /research-results/{source_profile_id} | Reads a durable result. Supply the matching source_profile_version query parameter; omitting it can select a newer profile's result. Evidence is checked against persisted documents. |

Compatibility paths are not interchangeable with the durable protocol. `POST /profile-import` uses a local append-only JSONL store and registers a property; it is not a job completion signal. `POST /research-run` uses the durable workflow but requires exactly one matching allowlisted key. The [v1 schema bundle](../schemas/geo-research-integration/v1) describes records, not proof that every lifecycle stage is automated.

## Job safety and recovery

1. **Validate provenance.** [Profile normalization](../backend/app/integration/contracts.py) requires a profile ID, official identity, verified consent ID, version and research scope. Expired consent is rejected. Durable submission also requires an HTTPS website, exact scope, explicit research authorization and an accepted interest value (YES or NOT_ASKED). At advancement, the invitation, submission and identity evidence must match. An audited invitation and form match is not proof of mailbox ownership. Never override a mismatch to move the queue.
2. **Keep the same job.** The key is `outreach-v2:` followed by the invitation ID beginning with `inv-` (180 characters maximum for the entire key). PostgreSQL stores the payload hash, job state and result in `outreach_research_jobs`; `outreach_research_records` holds profiles, checkpoints, provider-ledger events and exports. The [durable coordinator](../backend/app/integration/durable_outreach.py) uses session advisory locks on jobs and site imports. Never regenerate an invitation to retry.
3. **Check execution policy.** The enable switch must be true and the authorized key must match. Prefer a single approved job key. The durable path recognizes a wildcard, which broadens access; a list of several exact keys is not treated as multiple permissions. Keep recovery permission separate. Verify authorization again after interruptions.
4. **Read before retrying.** QUEUED means accepted; RUNNING means work may still be in progress or resumable. A concurrent attempt can simply return current state. RETRY_PENDING preserves the job after an error. BLOCKED_CONFIGURATION includes policy, evidence and budget failures; resolve the original reason with the owner. COMPLETED refers only to Engine output. Verify profile version and experiment identity in Outreach before report review.
5. **Preserve evidence and cost records.** An approved recovery may reuse a hash-checked retrieval checkpoint or matching strategy results. A prior unsettled search is not permission to call the provider again. Reconcile bills and ledger events first. Never delete rows, loosen consent or edit the payload merely to bypass validation.

| Failure | Safe next check |
| --- | --- |
| 401 or 403 | Service credential alignment, server-side Authorization forwarding, feature gate and exact job scope. Never paste credentials into tickets. |
| 404 on job or result | Confirm service revision, database, original key, profile version and whether the result has actually been exported. |
| 422 on submission | Compare original request identity, exact URL, consent and existing key binding. Keep the original record. |
| 409 on result | Source integrity mismatch. Hold the report and investigate the saved evidence with the maintainer. |
| Insufficient sources or provider block | Review eligibility of references, evidence hashes, quota and reservation state. The approved outcome may be “insufficient evidence,” not a forced retry. |

## What a result supports

The coordinator reuses the latest completed same-host property audit if at most 30 days old. Otherwise it requests an audit with page, candidate and sample limits of 10 and browser fallback off. Inspect [audit evidence](../backend/app/services/website_audit) before interpreting a missing score: extraction failure or limited coverage is not a negative finding.

The [research pipeline](../backend/app/integration/research_pipeline.py) selects an evidence-backed opportunity and a frozen query, then compares the original with one strategy. [Website validation](../backend/app/experiment/new_website_validation.py) requires four external reference sources. The bounded run uses Exa search and the configured OpenAI path for gpt-6-luna. The [ledger](../backend/app/experiment/token_usage_profiler.py) caps combined estimated reservations and settled cost at USD 5 per job, up to six model calls and three searches including recoveries. These are software limits, not a guarantee about vendor invoices. Additional searches require fully reconciled prior searches and the exact key in GEO_OUTREACH_RECOVERY_SEARCH_ALLOWLIST.

Check the property, audit, opportunity and experiment identifiers together. Match observed URL, source order, stored hashes, target text, baseline and treatment answers, metrics, provider and model. Retrieved documents need not have been cited. The export can omit an unsupported or overlong quote or revision; do not invent one. A proposed revision remains a hypothesis, not a deployment receipt.

## Standalone research assets

- **Experiment Lab:** `/api/v1/experiment-lab/runs/{experiment_id}` exposes a run; `/api/v1/experiment-lab/experiments/{experiment_id}/export.json` and its CSV counterpart provide exports. Preserve inputs, snapshots, provider and model configuration, prompts, seeds, strategy order, sample counts, evaluator versions and missing evidence with any authorized analysis.
- **Official replication:** the [runner](../backend/app/experiment/official_replication_runner.py) samples smaller stages using seed 42. The [stage definitions](../backend/app/experiment/trend_validation.py) specify 30, 100, 300 and 997 queries with trend thresholds of 80%, 85%, 90% and 90%. Stop on incomplete evidence or a failed gate and seek separate budget approval. Unsupported claims in the [claim set](../backend/app/experiment/paper_conclusions.json) remain NOT_TESTED. Similar trends do not prove numerical reproduction of a historical model or calibration of a subjective evaluator.
- **Operational files:** the stage planner reads `verification_artifacts/research_cost_profile/cost_profile.json`. Treat its rates as historical. The [replication service](../backend/app/experiment/official_replication_service.py) serves per-experiment evidence from `replication_artifacts/<experiment_id>/` and reads claim verification there. Retain the served evidence with its matching experiment; do not substitute another run's files. Store new output privately, outside the public repository.
- **Teacher Pipeline:** the [dataset models](../backend/app/teacher_pipeline/models.py) link immutable training samples to experiment runs and audits, with versions and membership. The [router](../backend/app/teacher_pipeline/router.py) exposes status, samples and latest dataset export in JSONL or CSV. Confirm export scope and reuse permissions before release: the latest dataset endpoint does not take a property filter. A dataset export is not a trained model or proof of publication rights.
- **Predictor:** [current implementation](../backend/app/predictor/predictor_service.py) supports dataset work but does not implement trained prediction. Keep this separate from observed audit evidence and measured experiment outcomes.
