# Engine operations

[Engine home](../README.md) · [Research contracts](research.md)

This is the service-level reference. For coordination with Outreach, ownership, credential transfer and the broader recovery plan, use the shared technical manual linked from the README.

## Set up a private workspace

1. Follow the [local quick start](../README.md#local-quick-start). Use a new local database and an isolated host. The [Compose service](../docker-compose.yml) runs PostgreSQL 16 on host port 5433, uses a named volume and contains development-only credentials. Never reuse those values on hosted services or expose this database to a network.
2. The [launcher](../start_local.sh) sources **backend/.env** as shell input. Review it first. Use trusted, shell-safe assignments; remove inherited production variables. The [database helper](../scripts/setup_local_db.sh) checks for PostgreSQL tools and reachability, not target safety. Verify the host, database and user privately before startup. The launcher does not create a PostgreSQL role or start Docker.
3. The launcher applies Alembic from the backend directory, then starts Uvicorn and Vite. The backend loads its own .env outside production; pre-existing process variables take precedence. Set APP_ENV in the process when launching directly. The React app uses port 5173 by default; the launcher explicitly selects the API at 127.0.0.1:8000.
4. Check the browser's selected domain and the API host before using any feature. An empty local database may have only a seeded property. Do not copy participant records to populate a development UI. Development SQL logging can contain sensitive values; keep logs private.

For a manual start instead of the launcher, provision the local database first and use two terminals, each starting at the project root. These commands target the environment you configured; never run them as readiness probes on a shared database.

```bash
cd backend
venv/bin/python -m alembic upgrade head
venv/bin/python -m uvicorn main:app --host 127.0.0.1 --port 8000
```

```bash
cd frontend
npm run dev -- --host 127.0.0.1
```

Stop manual processes with Ctrl+C. Launcher logs and PID files are under `.local/`; stopping the launcher does not stop separately started agents or the database.

## Configuration contract

Start with [backend/.env.local.example](../backend/.env.local.example) and [frontend/.env.example](../frontend/.env.example). The backend [settings class](../backend/app/core/config.py) and integration modules define the actual requirements. Production values belong in the service's private environment settings, never the browser build or a committed file.

| Names | Meaning and checks |
| --- | --- |
| APP_ENV, DATABASE_URL | development, test or production; use a PostgreSQL URL. Live research needs session advisory locks. Confirm session affinity before using a pooler. |
| BACKEND_URL, DEMO_TARGET_URL, FRONTEND_ORIGINS | Server used by agents, demo target and comma-separated UI origins. Production needs a non-loopback backend, public HTTPS demo URL and explicit allowed origins. CORS is not access control. |
| VITE_API_BASE_URL | Public API origin at frontend build time, no path suffix. Development defaults to 127.0.0.1:8000. Only public values belong in Vite variables. |
| OPENAI_API_KEY, SEARCH_PROVIDER | Model credential field must be defined. A blank local field is not provider access. The durable budget permits Exa search only; keep execution disabled for local inspection. |
| EXA_API_KEY, EXA_SEARCH_RESULT_COUNT; BRAVE_SEARCH_API_KEY, BRAVE_SEARCH_RESULT_COUNT; GOOGLE_SEARCH_API_KEY, GOOGLE_SEARCH_ENGINE_ID | Search credentials and result limits. General experiments support exa, brave or google. Exa accepts 1–100 results and Brave 1–20 in settings. Keep the durable workflow's narrower budget limits. |
| GEO_ENGINE_HANDOFF_TOKEN, GEO_ENGINE_INTEGRATION_STORE | Shared service secret and compatibility JSONL directory. A blank secret rejects service calls. Durable records live in PostgreSQL, not just on the disk. |
| GEO_OUTREACH_RESEARCH_ENABLED, GEO_OUTREACH_RESEARCH_JOB_ALLOWLIST, GEO_OUTREACH_RECOVERY_SEARCH_ALLOWLIST | Execution switch, authorized job and separately approved recovery search. Default to disabled and empty. See [research gates](research.md#job-safety-and-recovery). |
| WEBSITE_AUDIT_* | Page, candidate and sample counts; browser fallback switch, concurrency, timeout and fallback limit. Exact names and defaults are in the backend template. Candidate count must cover the sample. |
| GEO_CACHE_FILE, GEO_DISABLE_REWRITE_CACHE | Local rewrite cache location and case-sensitive bypass value `True`. Keep cached material out of Git. |
| ACCOUNT_ID, AGENT_NAME, BACKEND_URL, GITHUB_TOKEN, REDDIT_USERNAME, REDDIT_PASSWORD, PUBLISH_DRY_RUN | Optional agent and publishing settings. Do not assume a dry-run flag prevents external activity. Leave agents stopped unless separately authorized. |
| XIAOHONGSHU_RETRIEVAL_COMMAND, XIAOHONGSHU_RETRIEVAL_TIMEOUT_SECONDS, XIAOHONGSHU_RETRIEVAL_LIMIT | Optional external retrieval command and bounds. Use only an approved local command; protect browser profiles. |

## Release and database safeguards

The [Render blueprint](../render.yaml) describes the Python web service **geo-engine**, root **backend**, install command `pip install -r requirements.txt`, health path `/health`, and a 1 GB disk at `/var/data` with the compatibility store under `/var/data/integration`. Its startup command is:

```text
alembic upgrade head && uvicorn main:app --host 0.0.0.0 --port $PORT
```

- **Check the actual service first.** The blueprint disables automatic deployment and does not pin a branch. It omits some required production settings above. Confirm the Render branch, last successful SHA, database target, origin list, model/search configuration and disk mount with the owner. Do not use the frontend deployment record as backend evidence.
- **Frontend:** Vercel should use the frontend directory, `npm run build`, output `dist` and the [SPA rewrite](../frontend/vercel.json). Verify the public API origin before an approved build. A preview is not production. The GitHub Vercel production record reviewed for this handoff was at `e503f4d`; the integration snapshot is `a979383`. Neither establishes the current Render revision.
- **Before an authorized release**, save the prior service revisions and configuration references. Confirm an owner-controlled Neon restore point and a restricted logical backup. Back up the integration disk and evidence exports separately. Rehearse restore on an isolated database, with jobs and external calls disabled; verify schema revision, counts, job IDs and evidence links without exporting payloads to logs.
- **Schema:** from backend with the intended environment, `venv/bin/python -m alembic current` reports the database revision; `venv/bin/python -m alembic heads` reports source heads. Expected here: `20261027_0029`. Never rewrite an applied migration, stamp away drift, rely on metadata creation to repair a schema, or run the reset helper against shared data. New corrections are forward migrations. Review both clean replay and upgrade from the previous schema in an isolated environment before a future schema release.
- **Rollback:** pause dispatch first. Restore a compatible prior application revision only after checking its startup migration behavior. Revision 0029 [explicitly refuses downgrade](../backend/alembic/versions/20261027_0029_outreach_durable_jobs.py). If rollback requires old data, restore to a separate target, validate it and reconcile newer consent, jobs and billing records with Outreach before an owner-approved cutover. Never replay submissions blindly.

## Diagnose by symptom

| Symptom | Check first |
| --- | --- |
| API fails to start | Inspect local backend logs or private Render logs. Verify database host, PostgreSQL reachability, revision and production settings. Importing main creates metadata and seeds a default property, so do not import it just to inspect configuration. |
| UI appears empty or blocked | Confirm the active property, frontend API origin, HTTPS and exact origin in FRONTEND_ORIGINS. Check the built frontend's environment, not just the current server settings. |
| Job appears stuck | [Read the existing job](research.md#job-safety-and-recovery). Distinguish configuration, identity and budget blocks from a transient error. No Engine scheduler is defined in this checkout. |
| Retrieval or publishing stalls | Distinguish an external research search from a browser queue. For an authorized local agent, check its target backend, profile purpose, session expiry and queue ownership. Never copy a signed-in browser profile. |
| Projection or artifact is missing | Restore the corresponding approved cost profile or experiment directory. Do not run a paid benchmark to replace a missing file. |

## Optional workers and browser state

These are separate from the server-to-server study. The launcher does **not** start them. Under explicit authorization only, use the backend virtual environment in **backend/**. Browser tasks may need `python -m playwright install chromium` and desktop Chrome. Use `python save_platform_state.py xiaohongshu --purpose web` for retrieval, not the separate `--purpose creator` publishing profile. Reddit has its own profile. Sign in individually; never commit sessions, screenshots or local storage.

- `retriever_agent.py` polls for platform retrieval tasks. `publisher_agent.py` polls pending publishing work. Verify target, account scope and permissions before running either; do not infer authorization to publish from research consent.
- `teacher_pipeline_agent.py` processes completed experiments every 30 seconds when independently launched. It can write dataset records. It is not an Outreach queue consumer.
- Prior development artifacts can remain in Git history. If old profiles, exports or credentials may have been shared, inform the owner privately, invalidate affected sessions, rotate exposed keys at the issuer, review access logs and follow institutional data-response procedures. History cleanup or changes in access require separate coordination.
