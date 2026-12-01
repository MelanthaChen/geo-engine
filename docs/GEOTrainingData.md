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

Revision `20261120_0030` follows the committed baseline's `20260927_0028`; `20261201_0031` adds persistent origin cooldown state. This branch's graph has one head, `20261201_0031`. The separate experiment-provenance branch has migration `20261119_0030` on top of Outreach revision `20261027_0029`, which is absent here. Do not combine those graphs or run `upgrade head` against a shared deployment until that dependency is resolved without changing Outreach migrations/tables.

When live collection is explicitly authorized, configure an existing search provider and enable the gate. The API starts a queue poller that recovers queued/running jobs at startup and every five seconds. Background tasks also wake it after enqueue/resume. PostgreSQL advisory locking serializes collectors across API processes; SQLite is for single-process local tests only. No Redis, Celery or new paid service is needed. To explicitly drain the queue:

```sh
cd backend
python -m app.training_data.worker
```

Dispatch markers and call-budget reservations commit atomically before paid searches. Results commit before page processing. A dispatch without a committed response becomes `uncertain` on recovery. Failed/uncertain calls are **never reissued automatically**. Resume / safe retry processes pending questions and unfinished extraction from stored results. Responses lost between provider and database cannot be recovered without a potentially billable replay, so those questions remain failed/uncertain. Source capture failures are immutable observations, not silently retried downloads.

Pause takes effect between operations; an in-flight operation may finish. Paused/failed/completed jobs can be sealed; completion seals automatically. Identical configurations reuse the existing job. Different configurations may retrieve overlapping questions again; this is not a cross-collection paid-request cache or refresh scheduler.

Routes under `/api/v1/training-data` provide overview, preview, jobs, pause/resume, paginated questions/records/versions, individual evidence, version sealing and exports. Explorer lists omit large snapshots and fetch details on demand. Every route requires `GEO_ENGINE_HANDOFF_TOKEN` as a Bearer token or integration-compatible `X-GEO-Engine-Handoff-Token`. The current browser UI does not provide a token-entry flow; a trusted proxy must inject an authorized token, or a session-authenticated UI bridge must be implemented before browser use. Keep collection disabled until that access path is verified.

## Offline samples

The [JSONL](examples/geo_collection_sample.jsonl), [CSV](examples/geo_collection_sample.csv) and [manifest](examples/geo_collection_sample.manifest.json) contain three **synthetic fixture records**. `source_mode=fixture`, the fixture provider and explicit metadata distinguish test ranks from measured rankings. These demonstrate import shape, not real training observations.

## Current data inventory

No collection database is bundled with this worktree, so there are zero verified real observations and zero sealed real collection versions available in this checkout. The three rows in the sample JSONL are fixtures. The legacy `backend/experiment_dataset/geo_bench/test.jsonl` has 1,000 query/source/tag rows, but it is not the collection schema: it has no retrieval timestamps, review labels, dataset version, collection manifest or record hashes. Treat it as legacy research material requiring source/license and provenance review, not as a ready supervised training set. A separate one-row predictor example is illustrative only.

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

Collection routes now require the existing `GEO_ENGINE_HANDOFF_TOKEN` as a Bearer token (or the integration-compatible `X-GEO-Engine-Handoff-Token` header). Configure that secret in the authorized client before using collection routes; do not enable live collection on a publicly reachable unauthenticated service.

Origin cooldowns from HTTP 429 responses are stored in `geo_collection_origin_state`, restored across jobs and restarts, and enforced by the globally serialized PostgreSQL collector. `Retry-After` accepts seconds or an HTTP date, capped at 24 hours; absent/invalid values use a 60-second cooldown. Injected clock/sleep hooks make timing tests deterministic. Robots crawl-delay is persisted as the next allowed origin request time, including follow-up robots requests after a completed page fetch. Redirects remain disabled; destinations are normalized and checked before a redirect is rejected.

Host matching removes a trailing dot, lowercases, and converts IDNA names to ASCII before allow/block checks. Record, retrieval, snapshot and manifest timestamps use UTC `Z`; naive historical/synthetic timestamp values are explicitly interpreted as UTC. The manifest hash excludes its own `manifest_sha256` field; record and manifest hashes, exports and sealed-version fingerprints are deterministic across PostgreSQL session time zones. A completed job without a version is retried for sealing by the worker, with no provider calls. Existing sealed records remain immutable.

Brave records now carry requested count, retained Top-K, country and language in provider metadata. Search rank values remain the provider's original positions.
