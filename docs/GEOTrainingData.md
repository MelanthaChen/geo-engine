# Automated GEO training data collection

Implemented on `codex/geo-training-data`, based on `f419a9f`. See [the pre-implementation audit](GEOTrainingDataAudit.md) for the capability inventory and reuse decisions.

## Available workflow

The existing `/teacher-pipeline` page now has **Web collection** and **Controlled teacher datasets** tabs. Its single sidebar item is named **GEO Training Data**. Existing links containing `audit_id` still open controlled datasets; `?tab=teacher` also selects that tab. Collection is workspace-wide and independent of the property selector and Outreach. Mobile navigation collapses to keep the form usable on small screens.

The pipeline can import reproducible GEO-Bench query samples, retrieve search results, capture permitted source HTML, reuse Website Audit extraction, generate local Ollama answer contexts, conservatively match explicit answer citations to retrieved candidates, create automatic pair labels, collect append-only human review events, and seal/export citation-pair research data. Search rank never creates a citation label. External answer engines are not wired yet; no ChatGPT/Gemini/Claude citations or answer claims are represented by the Ollama pilot.

- **Questions:** English/Spanish, topic/categories, five intent families, seeds, normalized deduplication, policy version and timestamp. A topic alone supports 200 distinct template questions; categories/seeds expand the finite pool. Requests exceeding the pool fail before collection. Maximum: 10,000 questions, each with up to 10 results, further limited by provider configuration.
- **Search:** existing Exa, Brave and Google adapters with opt-in `hydrate=False`; experiment defaults remain unchanged. Google collection requires API credentials and never uses HTML fallback. Results retain original rank, URL, title, snippet, provider metadata and timestamps. Exa order is semantic provider retrieval order, not Google ranking. Recorded parameters include language behavior, Brave country and Google engine identifier, never API keys.
- **Capture:** public HTTPS/443 only. DNS addresses are validated and pinned with TLS hostname validation. No redirects, browser rendering, authentication or paywall bypass. A 2 MB response bound, transport/deadline limits, request spacing, robots access rules/delay/request-rate, domain restrictions and restrictive retention directives apply. Unavailable robots policies fail closed except 404/410. Each normalized URL is captured once per job. Restricted/unavailable pages remain inspectable records.
- **Extraction:** reused title/description, headings, FAQ, JSON-LD, authorship/date declarations, references, statistics and structural readability; plus main content, raw decoded HTML, byte/content hashes, HTTP metadata and capture policy evidence.
- **Analysis:** observed feature proxies, lexical query coverage and descriptive feature counts by observed rank. Source authority, factual truth, comprehensiveness and dates are not verified. Labels/confidence remain null and unreviewed.
- **Storage:** six domain-specific tables. No experiment, teacher sample, invitation or contact records are changed. Results, snapshots, records and versions have ORM immutability guards and PostgreSQL update/delete triggers. Query identity and job configuration are protected too.
- **Export:** keyset batches of 50 records stream as JSONL/CSV. Manifests include schema, parameters, quality counts and an ordered digest of record hashes. Nested CSV columns contain JSON. Versions bind immutable records to a job and maximum record ID. Later versions do not change earlier exports.
- **GEO-Bench seeds:** the bundled 1,000-row test split is read-only. Query IDs derive from normalized text, duplicates merge tags and source provenance, and seeded stratified sampling is reproducible. Source URLs, row numbers and `sugg_idx` are recorded; `sugg_idx` remains benchmark metadata, never a citation label.
- **Answers/citations:** `OllamaAnswerProvider` implements the provider-neutral interface. The Qwen prompt requests inline `[S<n>]` markers and a matching structured citation list. Valid explicit markers or exact candidate URLs are matched. Marker/list conflicts, unknown references, duplicate exact URLs and unsupported attribution become ambiguous; no extracted reference becomes unverified, not a guessed negative. Candidate-level labels are automatic and unreviewed until a person appends a correction with a note/evidence.
- **Review:** the queue prioritizes all ambiguous labels and a deterministic 10% sample of other candidates. Each review event captures authenticated reviewer ID, label, note/evidence, timestamp and hash. Corrections append; they do not overwrite automatic labels. Sealing after generation or review creates a new dataset version.
- **Training baseline:** `backend/app/training_data/baseline.py` fits CPU scikit-learn logistic regression using query text/tags, page text/title, GEO structural features, lexical overlap and original rank. It excludes answer text to prevent direct target leakage. A connected query-domain graph keeps both query and domain groups disjoint. Validation selects a threshold; held-out output reports PR-AUC, ROC-AUC, citation recall@5, nDCG@5 and keyword/rank baselines. Only human-reviewed `cited`/`uncited` labels are eligible in real-data mode.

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

No collection database is bundled with this worktree, so there are zero verified real observations and zero sealed real collection versions available in this checkout. The three rows in the old sample JSONL are fixtures. `backend/experiment_dataset/geo_bench/test.jsonl` contains 1,000 rows, 989 raw unique query strings, 988 unique IDs after normalized deduplication, 4,996 source objects, and `sugg_idx` values 0–4. The existing GEO-Bench loader accepts 997 as complete and excludes three incomplete rows. Preserve row/tag/URL/`sugg_idx` provenance; `sugg_idx` is the benchmark's suggested-source index, not an AI citation label. After source-license review, complete rows are reusable query seeds. They are not newly retrieved observations or supervised citation labels.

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

## Research dataset and first pilot

The production path is implemented: seed query → candidate search → webpage extraction → local answer generation → explicit citation matching → candidate labels → append-only review → immutable versioned `research-jsonl` export. A citation pair includes query ID/text/category/intent/tags and seed provenance; answer engine/model, exact answer, prompt/configuration versions, timestamps and hashes; retrieved candidate URL/domain/original rank, retrieval metadata, extracted content and GEO features; citation attribution evidence; automatic and effective labels; and review provenance. `schemas/geo-training-data/v1/citation_pair.schema.json` defines the exported shape. `sugg_idx` and search rank are retained only as provenance/retrieval features, never treated as citation labels. Local Qwen citations are observations about that local model only.

**Initial pilot (proposed, not run):** sample 20 unique GEO-Bench queries using fixed-seed category stratification; run each against Exa and Brave, retaining five candidates per provider response. This yields at most 40 search requests, 200 candidate-pair rows, and 40 answer contexts. At the currently listed $7/1,000 Exa requests and $5/1,000 Brave requests, estimated search cost is about **$0.24**, before plan credits, taxes or add-ons. Page retrieval is direct and has no search-provider fee, but is subject to site terms and availability. Local Ollama Qwen3 4B has no per-request API charge; allow roughly **15–60 minutes** for 40 generations on a typical CPU, with wide hardware/content-length variation. Allow **30–90 minutes** for serialized search and extraction and **15–45 reviewer-minutes** for the deterministic 10% sample plus all ambiguous/unverified cases, followed by targeted adjudication if needed. Exa and Brave cost assumptions come from their [pricing pages](https://exa.ai/pricing) and [Brave Search API page](https://brave.com/search/api/); local model availability is listed in [Ollama's Qwen3 library](https://ollama.com/library/qwen3). No paid request has been made.

Accept the pilot only if all exported pairs have stable record/provenance hashes; every source context points to retained extracted content and its hash; automatic labels preserve `cited`, `uncited`, `ambiguous`, or `unverified`; no unresolved case is silently converted to a negative; all ambiguous cases receive review; the representative review sample has at least 90% label agreement before adjudication; and every record traces to the query, provider, original rank, answer context and dataset version. Twenty queries are a pipeline/quality feasibility pilot, not enough for a defensible research claim or model result. If the pilot passes, expand collection and review until the dataset has at least 1,000 candidate pairs and 100 reviewed positive pairs before interpreting a first baseline.

**First model experiment (implemented, not trained on research data):** binary candidate citation prediction. A positive is a human-reviewed source cited by the answer; a negative is a retrieved source reviewed as uncited; ambiguous/unverified and automatic-only labels are excluded. The CPU scikit-learn logistic baseline uses query and page text/tags, title, lexical overlap, original rank and structured GEO features; answer text is excluded to prevent target leakage. It compares logistic regression with keyword-overlap and search-rank baselines, uses fixed-seed connected query/domain components to prevent query/domain leakage, selects a decision threshold on validation, and reports PR-AUC, ROC-AUC, precision/recall, Brier score, citation Recall@5 and NDCG@5 on held-out groups. The 60-row fixture is only a pipeline check; its metrics are explicitly marked synthetic and are not research findings. Once enough reviewed real labels exist, run `python -m app.training_data.scripts.train_citation_baseline --input <reviewed-research-jsonl> --output-dir <artifact-directory>`.

## Starting an authorized pilot

Live collection remains disabled by default. Do not change `GEO_TRAINING_COLLECTION_ENABLED=false` until the source/license review, proxy authorization, provider budget and collection scope have been approved. Configure search keys only on the backend (`EXA_API_KEY` and/or `BRAVE_SEARCH_API_KEY`). Install Ollama on the backend host, pull `qwen3:4b`, then set `OLLAMA_BASE_URL=http://127.0.0.1:11434`, `GEO_TRAINING_ANSWER_MODEL=qwen3:4b` and `GEO_TRAINING_ANSWER_GENERATION_ENABLED=true`. Apply current migrations with `cd backend && python -m alembic upgrade head`. Keep all secrets out of the frontend.

In **GEO Training Data**, select 20 GEO-Bench seeds, stratify by category, keep the fixed sampling seed, confirm the source-terms review box, select a search provider and Top-K 5, and preview. After the pilot is explicitly authorized and the server collection gate is enabled, start collection. Repeat with the same seed sample and the other provider to obtain comparable candidate sets. When each collection finishes, use **Generate / retry local Qwen answers**, inspect the ambiguous/unverified plus representative review queue, enter evidence notes and append reviewer labels, then export the sealed `research-jsonl` version. Ollama citation observations must remain labeled as the Ollama engine/model and must not be presented as ChatGPT, Gemini or Claude results. Search calls, live page capture and answer generation were not run as part of this implementation.
