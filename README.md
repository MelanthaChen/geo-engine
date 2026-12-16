# GEO Engine

GEO Engine studies how a website appears in answers from generative search systems. Researchers can inspect website evidence, compare a baseline with a proposed rewrite and review mentions, citations and experiment records. A measured change in a controlled experiment is **not** evidence of a live website change.

For the recruitment study, start in **GEO Research Outreach**. Outreach manages invitations, response matching, consent, review and delivery. Engine receives an authorized profile through a server-to-server API, resolves the website, runs the bounded study and makes the result available to Outreach. Do not register a second site or start a second experiment to clear a queue.

## Where to start

| Reader | Authoritative guide |
| --- | --- |
| Professor or research assistant | [User Manual](https://github.com/MelanthaChen/geo-research-outreach-agent/blob/geo-handoff-2026-12/docs/handoff/user-manual.pdf) |
| Maintainer | [Technical and Maintenance Manual](https://github.com/MelanthaChen/geo-research-outreach-agent/blob/geo-handoff-2026-12/docs/handoff/technical-maintenance-manual.pdf) |
| Project owner | [Final Handoff Summary](https://github.com/MelanthaChen/geo-research-outreach-agent/blob/geo-handoff-2026-12/docs/handoff/final-handoff-summary.pdf) |
| Editors | [Shared package and editable sources](https://github.com/MelanthaChen/geo-research-outreach-agent/tree/geo-handoff-2026-12/docs/handoff) |
| Engine contributors | [Setup and operations](docs/operations.md) · [Research and integration reference](docs/research.md) |

The handoff is based on the **codex/outreach-durable-research** integration branch, not the older **main** frontend release. It does not change production. Confirm the serving revisions and approved frontend address with the project owner before interpreting a hosted result. The Engine browser app has no separate study login screen; restrict it to authorized users. Never enter the service token into the UI.

## Local quick start

Use an isolated development database, not a production copy. The launcher **runs migrations**; backend initialization can create tables and seed a default property. From the repository root, with Python 3.12, Node.js 22.12+ with npm, PostgreSQL client tools and Docker Compose available:

```bash
python3.12 -m venv backend/venv
backend/venv/bin/python -m pip install -r backend/requirements.txt
(cd frontend && npm ci)
test -f backend/.env || cp backend/.env.local.example backend/.env
```

Set the local database connection in `backend/.env` using the Compose values and host port **5433**. Review the [configuration and safety notes](docs/operations.md) first. Keep research disabled and leave agents stopped. Then:

```bash
docker compose up -d postgres
./start_local.sh
```

Open [the local UI](http://127.0.0.1:5173), [API health](http://127.0.0.1:8000/health) or [API reference](http://127.0.0.1:8000/docs). Use `./stop_local.sh` and `docker compose stop postgres` when finished. A healthy API alone does not verify provider access, consent or report delivery.

## Source map

- [frontend/src](frontend/src): React and TypeScript SPA, navigation, property context and API client. [frontend/vercel.json](frontend/vercel.json) supplies the SPA rewrite.
- [backend/main.py](backend/main.py): FastAPI startup, origins and routers. [backend/app/core](backend/app/core) holds settings and database wiring.
- [backend/app/integration](backend/app/integration): identity, durable jobs, evidence checkpoints and result envelopes. [Versioned schemas](schemas/geo-research-integration/v1) describe exchange objects; route and execution checks also apply.
- [backend/app/experiment](backend/app/experiment), [evaluation](backend/app/evaluation), [predictor](backend/app/predictor) and [teacher_pipeline](backend/app/teacher_pipeline): distinct experiment, evaluation and dataset paths.
- [backend/alembic/versions](backend/alembic/versions): database history. [render.yaml](render.yaml): backend deployment blueprint. [backend/tests](backend/tests): automated backend tests; top-level browser scripts are not the test suite.

Keep credentials, browser state, database exports, participant records and run output out of Git. Report suspected historical exposure privately to the research owner; removing a file from a branch does not erase its history.
