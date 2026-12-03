# Automated GEO training data collection

Implemented on `codex/geo-training-data`, based on `f419a9f`. See [the pre-implementation audit](GEOTrainingDataAudit.md) for the capability inventory and reuse decisions.

## Available workflow

The existing `/teacher-pipeline` page now has **Web collection** and **Controlled teacher datasets** tabs. Its single sidebar item is named **GEO Training Data**. Existing links containing `audit_id` still open controlled datasets; `?tab=teacher` also selects that tab. Collection is workspace-wide and independent of the property selector and Outreach. Mobile navigation collapses to keep the form usable on small screens.

The pipeline generates questions offline, retrieves real provider metadata, captures permitted source HTML, reuses Website Audit extraction, derives observational features, stores immutable evidence and seals versions. No model training, fine-tuning, causal rank attribution or inferred AI citation is implemented.

- **Questions:** English/Spanish, topic/categories, five intent families, seeds, normalized deduplication, policy version and timestamp. A topic alone supports 200 distinct template questions; categories/seeds expand the finite pool. Requests exceeding the pool fail before collection. Maximum: 10,000 questions, each with up to 10 results, further limited by provider configuration.
- **Search:** existing Exa, Brave and Google adapters with opt-in `hydrate=False`; experiment defaults remain unchanged. Google collection requires API credentials and never uses HTML fallback. Results retain original rank, URL, title, snippet, provider metadata and timestamps. Exa order is semantic provider retrieval order, not Google ranking. Recorded parameters include language behavior, Brave country and Google engine identifier, never API keys.
- **Capture:** public HTTPS/443 only. DNS addresses are validated and pinned with TLS hostname validation. No redirects, browser rendering, authentication or paywall bypass. A 2 MB response bound, transport/deadline limits, request spacing, robots access rules/delay/request-rate, domain restrictions and restrictive retention directives apply. Unavailable robots policies fail closed except 404/410. Each normalized URL is captured once per job. Restricted/unavailable pages remain inspectable records.
- **Extraction:** reused title/description, headings, FAQ, JSON-LD, authorship/date declarations, references, statistics and structural readability; plus main content, raw decoded HTML, byte/content hashes, HTTP metadata and capture policy evidence.
- **Analysis:** observed feature proxies, lexical query coverage and descriptive feature counts by observed rank. Source authority, factual truth, comprehensiveness and dates are not verified. Labels/confidence remain null and unreviewed.
- **Storage:** six domain-specific tables. No experiment, teacher sample, invitation or contact records are changed. Results, snapshots, records and versions have ORM immutability guards and PostgreSQL update/delete triggers. Query identity and job configuration are protected too.
- **Export:** keyset batches of 50 records stream as JSONL/CSV. Manifests include schema, parameters, quality counts and an ordered digest of record hashes. Nested CSV columns contain JSON. Versions bind immutable records to a job and maximum record ID. Later versions do not change earlier exports.

## Operation

Keep live collection disabled during development:

```dotenv
GEO_TRAINING_COLLECTION_ENABLED=false
```

Preview, exploration and existing exports work with the gate closed. Preview reports maximum search-call/page counts and zero generation API calls. Dollar cost is unknown because it depends on the provider plan. The operator reviews source/provider reuse terms and specifies a search-call budget before execution.

Apply the migration through the existing workflow on an authorized database:

```sh
cd backend
python -m alembic upgrade head
```

Revision `20261120_0030` follows the committed baseline's `20260927_0028`; `20261201_0031` adds persistent origin cooldown state; `20261202_0032` adds nullable identity/hash columns and a unique UUID index on GEO Engine's existing `experiments` table. The separate experiment-provenance work was based on Outreach revision `20261027_0029`, which is not in this branch. Its dependency is deliberately not imported: the additive identity migration is rebased onto this branch's actual head. Alembic currently reports one head, `20261202_0032`; no Outreach migration or table is referenced by the GEO collection migrations.

When live collection is explicitly authorized, configure an existing search provider and enable the gate. The API starts a queue poller that recovers queued/running jobs at startup and every five seconds. Background tasks also wake it after enqueue/resume. PostgreSQL advisory locking serializes collectors across API processes; SQLite is for single-process local tests only. No Redis, Celery or new paid service is needed. To explicitly drain the queue:

```sh
cd backend
python -m app.training_data.worker
```

Dispatch markers and call-budget reservations commit atomically before paid searches. Results commit before page processing. A dispatch without a committed response becomes `uncertain` on recovery. Failed/uncertain calls are **never reissued automatically**. Resume / safe retry processes pending questions and unfinished extraction from stored results. Responses lost between provider and database cannot be recovered without a potentially billable replay, so those questions remain failed/uncertain. Source capture failures are immutable observations, not silently retried downloads.

Pause takes effect between operations; an in-flight operation may finish. Paused/failed/completed jobs can be sealed; completion seals automatically. Identical configurations reuse the existing job. Different configurations may retrieve overlapping questions again; this is not a cross-collection paid-request cache or refresh scheduler.

Routes under `/api/v1/training-data` provide overview, preview, jobs, pause/resume, paginated questions/records/versions, individual evidence, version sealing and exports. The browser obtains a short-lived session from `GET /session`. A trusted identity proxy must authenticate the user, strip caller-supplied `X-GEO-Identity-*` headers, and sign `timestamp + newline + user_id + newline + email + newline + groups` with HMAC-SHA256 using the dedicated server-only `GEO_IDENTITY_PROXY_SECRET` (at least 32 characters). Send the timestamp as Unix seconds, groups as a comma-separated string, and the lowercase hex signature in `X-GEO-Identity-Signature`; corresponding names are `X-GEO-Identity-Timestamp`, `X-GEO-Identity-User`, `X-GEO-Identity-Email`, and `X-GEO-Identity-Groups`. Assertions older than 60 seconds are rejected, and `geo-research` is required. The backend verifies the assertion, then issues a 15-minute Secure, HttpOnly, SameSite=None cookie scoped to `/api/v1/training-data`; mutations require the returned CSRF token. The browser client refreshes the session after an expired-session response. The existing `GEO_ENGINE_HANDOFF_TOKEN` remains server-to-server only and is not sent to this UI. Serve the API through the same site as the frontend (or use a same-site backend-for-frontend) because browsers may block third-party cookies even with `SameSite=None`. This repository implements the backend verifier and browser session client, but does not configure or run a particular identity proxy; collection remains disabled until the deployed proxy, HTTPS, same-site routing, CORS origins and group mapping have been verified.

## Offline samples

The [JSONL](examples/geo_collection_sample.jsonl), [CSV](examples/geo_collection_sample.csv) and [manifest](examples/geo_collection_sample.manifest.json) contain three **synthetic fixture records**. `source_mode=fixture`, the fixture provider and explicit metadata distinguish test ranks from measured rankings. These demonstrate import shape, not real training observations.

## Current data inventory

No collection database is bundled with this worktree, so there are zero verified real observations and zero sealed real collection versions available in this checkout. The three rows in the sample JSONL are fixtures. `backend/experiment_dataset/geo_bench/test.jsonl` contains 1,000 rows, 989 unique query strings, 4,996 source objects, nonempty source text, and `sugg_idx` values 0–4. The GEO Bench loader accepts 997 as complete and excludes three incomplete rows. Preserve the original rows/tags/URLs and `sugg_idx` as seed provenance: `sugg_idx` identifies the benchmark's selected suggested source and is not a label that an AI answer cited that source. After source-license review, the 997 complete rows are reusable query/source seeds; deduplicate query text for sampling while retaining all row-to-source mappings. They lack collection retrieval timestamps, generated answers, AI-citation labels, review decisions and a collection manifest/hash, so they are not new collection observations or a supervised citation dataset.

Regenerate using an in-memory database and no network:

```sh
cd backend
APP_ENV=test DATABASE_URL=sqlite:// OPENAI_API_KEY=offline PYTHONPATH=. \
  python scripts/export_training_data_fixture.py
```

Standard Python ingestion:

```python
import json
with open("geo_collection_sample.jsonl", encoding="utf-8") as source:
    for line in source:
        record = json.loads(line)
        text = (record["snapshot"]["extracted"] or {}).get("main_content")
        features = record["analysis"]
        # Establish eligibility, split by URL/content, and obtain reviewed labels
        # before constructing tensors or a supervised dataset.
```

## Verification

| Check | Result |
|---|---|
| Collection PostgreSQL regressions | 4 passed: immutability/streaming, restart sealing, UTC/New York hash and export equality, persisted 429 and robots delay, concurrent idempotence/queue lock |
| Complete frontend suite | 33 passed, including five new collection workflow/sidebar tests |
| TypeScript and production Vite build | Passed; existing large-bundle and Browserslist-age warnings remain |
| ESLint on changed workflow components/API | Passed |
| PostgreSQL clean migration replay | Collection migration and cooldown migration passed on isolated local PostgreSQL 16 |
| Migration on isolated empty schemas | Passed; unique job races and cross-connection advisory locking tested |
| Desktop/mobile Playwright smoke | Rendered at 1440 px and 390 px; explorer, exports and mobile navigation passed; no browser errors or horizontal overflow |
| Broad backend regression run | Current: 213 passed, 7 failed, 4 skipped. Untouched `e050ee3`: 206 passed, the same 7 failed, 2 skipped. The additional passes are feature regressions; PostgreSQL tests are opt-in and run separately. |

The seven backend baseline failures concern audit-less teacher context fixtures, teacher target/fingerprint expectations, and teacher grouping/eligibility:

- `test_brave_search_provider.py::test_generic_provider_freezes_once_per_context_and_records_injected_target`
- `test_brave_search_provider.py::test_target_provenance_records_real_provider_result`
- `test_teacher_dataset_integrity.py::test_dataset_membership_grouping_is_keyed_by_context_not_sample_id`
- `test_teacher_distinct_contexts.py::test_one_hundred_samples_means_one_hundred_unique_queries_and_contexts`
- `test_teacher_distinct_contexts.py::test_frozen_context_preserves_one_ordered_source_set`
- `test_teacher_distinct_contexts.py::test_one_hundred_generated_contexts_have_distinct_formal_fingerprints`
- `test_teacher_distinct_contexts.py::test_demo_only_provenance_can_be_excluded_from_training_export`

Run focused checks with an explicitly disposable local PostgreSQL URL (tests create/drop unique schemas only):

```sh
APP_ENV=test DATABASE_URL=sqlite:// OPENAI_API_KEY=offline \
  GEO_TEST_POSTGRES_URL=postgresql://TEST_USER@127.0.0.1:TEST_PORT/postgres \
  PYTHONPATH=backend python -m pytest \
  backend/tests/test_training_data.py backend/tests/test_training_data_postgres.py -q
npm test --prefix frontend
VITE_API_BASE_URL=http://127.0.0.1:8000 npm run build --prefix frontend
```

Screenshots: `verification_artifacts/training_data/desktop.png` and `mobile.png`. No production database, live paid collection, deployment or Outreach workflow was used.

## Remaining research work

A custom model still needs reviewed target labels or controlled experiment outcomes, a sampling protocol, source-license assessment, leakage-safe splits, an objective, training implementation, evaluation and artifact/version management. Template questions are synthetic and do not establish real demand. Current languages are English/Spanish; deduplication uses normalized lexical identity, not semantic equivalence. Capture is serial and conservative: HTTP sites, redirects, JavaScript-only content and restricted pages may remain unavailable. Corpus storage planning, retention review, a high-throughput worker fleet and multilingual semantic relevance models remain future work.

## Reliability and access-control update

Collection routes now require the signed-proxy session described above. Keep both `GEO_TRAINING_COLLECTION_ENABLED=false` and paid-provider calls off until a proxy operator configures the assertion protocol and access group. Never place `GEO_IDENTITY_PROXY_SECRET`, provider keys, or `GEO_ENGINE_HANDOFF_TOKEN` in frontend settings, browser storage or browser-visible requests.

Origin cooldowns from HTTP 429 responses are stored in `geo_collection_origin_state`, restored across jobs and restarts, and enforced by the globally serialized PostgreSQL collector. `Retry-After` accepts seconds or an HTTP date, capped at 24 hours; absent/invalid values use a 60-second cooldown. Injected clock/sleep hooks make timing tests deterministic. Robots crawl-delay is persisted as the next allowed origin request time, including follow-up robots requests after a completed page fetch. Redirects remain disabled; destinations are normalized and checked before a redirect is rejected.

Host matching removes a trailing dot, lowercases, and converts IDNA names to ASCII before allow/block checks. Record, retrieval, snapshot and manifest timestamps use UTC `Z`; naive historical/synthetic timestamp values are explicitly interpreted as UTC. The manifest hash excludes its own `manifest_sha256` field; record and manifest hashes, exports and sealed-version fingerprints are deterministic across PostgreSQL session time zones. A completed job without a version is retried for sealing by the worker, with no provider calls. Existing sealed records remain immutable.

Brave records now carry requested count, retained Top-K, country and language in provider metadata. Search rank values remain the provider's original positions.

## Research record design and first pilot

The collection tables currently capture offline query generation, search results, extracted pages, structural GEO features, timestamps and integrity hashes. They do **not** yet generate AI answers, store citations parsed from those answers, or support reviewed citation labels. The research extension should retain the existing immutable observation record and add a linked answer-evidence record with: query ID/text, category/intent and query policy; answer provider/model/version, prompt/config hash and generated timestamp; cited source URLs plus answer spans; retrieved-but-uncited candidate URL/domain/original rank and retrieval timestamp; extraction snapshot ID/content hash and structured feature hash; two reviewer labels, reviewer IDs/timestamps, adjudication and evidence notes; and sealed dataset version/record/manifest hashes. Never derive citation labels from organic rank. Keep provider output and human review separate; label `cited`, `uncited`, `ambiguous`, or `not assessable`, and exclude unresolved labels from training.

**Seeded pilot proposal (not run):** sample 200 unique GEO-Bench queries, stratified by preserved category/intent tags; use Exa and Brave for 200 queries each, retaining five original-rank candidates per response (400 search calls, up to 2,000 query-candidate pairs). Generate one grounded answer for each query-provider pair (400 answers) with a local Ollama `qwen3:4b` or `qwen3.5:4b` model; answer generation via remote APIs is not budgeted. Public price pages list Exa Search at $7/1,000 requests for up to ten results and Brave Search at $5/1,000 requests, so the estimated search total is about $2.40 before taxes/add-ons, assuming one billable search request per query/provider and currently available plans/credits. This estimate excludes page-capture cost (the collector fetches public webpages directly) and local compute. [Exa pricing](https://exa.ai/pricing), [Brave pricing and credits](https://brave.com/search/api/), [Ollama Qwen3 sizes](https://ollama.com/library/qwen3). No paid API call was made. Google Custom Search is not a new-customer option and is scheduled to discontinue January 1, 2027, so it is not a pilot dependency. [Google notice](https://developers.google.com/custom-search/v1/overview).

Budget roughly 22 reviewer-hours for two independent reviews of 2,000 candidates at 20 seconds each, plus about three hours for adjudication and QA (approximately 25 staff-hours). Search and extraction should take around 1–3 machine-hours with conservative per-origin spacing; 400 local generations are hardware-dependent and likely add several hours. Plan two working days for a two-reviewer annotation pass. Accept the pilot only when all records have provenance and content hashes, all answer citations resolve to a source or are explicitly marked external/unmatched, original rank is preserved separately, at least 150 adjudicated positive pairs and 500 negatives exist, and agreement reaches Cohen's kappa ≥0.80 on a double-reviewed subset. Extend collection if the positive-count threshold is missed.

**First model experiment (planned, not trained):** binary source-citation prediction for each `(generated answer, retrieved candidate)` pair. Positive means a reviewer verifies that the answer cites that candidate; negative means it was retrieved but uncited; ambiguous/unassessable is excluded. Start with a CPU scikit-learn logistic-regression baseline over word/character TF-IDF for query and page text plus normalized GEO structure features and query intent. Compare against majority and query/page lexical-overlap baselines. Do not use domain identity as a feature; use it only for leakage control. Split by connected query/domain groups so a query, URL or domain cannot cross train/validation/test; reserve 20% of domains for final test and use grouped validation within the remaining domains. Report PR-AUC, ROC-AUC, Recall@5, nDCG@5, Brier score and query-group bootstrap intervals. A pilot minimum of 200 queries / 2,000 candidate pairs is for a first feasibility baseline only; the positive-count and annotation-agreement gates above determine whether results are interpretable.
