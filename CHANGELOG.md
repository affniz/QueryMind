# Changelog

All notable changes to QueryMind are documented here.

Format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).
Versions correspond to project milestones rather than strict semantic releases.

---

## [Unreleased]

### Added
- CI `frontend` job (Node 22): `npm ci`, type-check, lint, unit tests and production build on every push and PR. Previously only the backend was checked
- `npm run typecheck` and `npm test` scripts; first frontend unit test covers the SSE parser, including every split point of a real `/ask` stream

### Security
- **Tenant isolation is now enforced by Postgres.** Previously the read-only role could read every table, including `users` (password hashes), `chat_messages` and every other user's datasets, and the SQL guard could be bypassed (subqueries in `WHERE`/select lists, functions such as `query_to_xml`), so one user could read another's data. LLM queries now run under a per-user reader role with access to only that user's tables; the read-only login role has no table privileges. Existing deployments are migrated by revision `d4f8b2e6a1c0` and by `setup_readonly` at startup
- SQL guard rewritten on `sqlglot`: inspects the whole syntax tree, allowlists functions, and executes the regenerated SQL. Replaces `sqlparse`
- LLM queries run in a read-only transaction with a `statement_timeout` (`QUERY_TIMEOUT_MS`), and off the event loop, so a slow or malicious query can no longer freeze the API; the answer stream no longer blocks the event loop either
- Failed logins are throttled per client and email; login response time no longer reveals whether an email is registered; the `/ask` rate-limit counter is now atomic
- Cached answers are served only after the dataset ownership check and are purged when the dataset is deleted
- Mid-stream errors return a generic message instead of the raw exception

### Fixed
- **Relationship Mapper no longer crashes when it's the first page loaded** (a reload or direct link showed a blank page: "Maximum update depth exceeded"). A fresh `[]` default for folders on every render kept re-triggering the node-layout effect; empty-list fallbacks are now stable constants, including the dashboard's `datasets`
- Approving auto-detected relationships now reports the ones that fail (e.g. a relationship that already exists) instead of silently dropping them
- Folder chat greeting shows the right table count when datasets load after the folder, and stays current as the folder's tables change, without ever replacing a conversation in progress
- **Folder chat history works.** One chats router was mounted under three prefixes, so `/folders/{id}/chats` was handled as a *dataset* lookup: creating a folder chat failed with "Dataset not found" (and the first question was never sent), or silently attached the session to an unrelated dataset with the same id. Split into dataset-, folder- and session-scoped routers, which also removes stray routes such as `PATCH /datasets/{session_id}`
- Answers served from the cache are now saved to the chat session; previously a new chat asking a previously asked question stayed empty
- The answer cache key now covers the tables and relationships in scope, so moving datasets between folders or editing relationships can't return a stale answer
- CSV column types are inferred from every row instead of the first 1000: a blank in an integer column (or text in a numeric one) after row 1000 no longer fails the upload with a 500, a column that is only empty in the first 1000 rows is no longer rejected, and mixed columns keep values exactly as written
- Uploads: `.CSV` (any case) accepted, a column named `_record_id` gives a clear 400, malformed rows anywhere give a 400 instead of a 500, and `row_count` counts rows rather than lines
- Streaming answers: a proper SSE parser replaces the per-chunk one, which dropped the results and appended `[object Object]` to the answer when a network read split an event from its data
- Switching dataset, chat or page mid-answer cancels the stream instead of writing its tokens into the new view
- An expired or invalid session now signs out and returns to the login page with a notice, instead of every request failing
- The results table shows rows exactly as returned; it used to merge rows sharing a first-column value, misaligning the other columns
- The chat history list refreshes after each answer (it invalidated the wrong query key)
- Frontend calls `/folders/` and `/datasets/` directly instead of relying on a trailing-slash redirect, which can break behind an HTTPS proxy
- Upload errors show the server's reason; re-selecting the same file uploads it again; chart axis labels handle null values
- `_record_id` no longer appears in results of non-cached answers
- **Docker Compose no longer loses the database on `down`.** The volume was mounted at `/var/lib/postgresql`, but `postgres:16` keeps its data in `/var/lib/postgresql/data`, a separately declared volume, so data sat in an anonymous volume that `docker compose down` discarded. It is now mounted at PGDATA under a new volume name, `pgdata`; see *Upgrading an existing Docker setup* in the README to carry data over
- Docker Compose and the Render blueprint no longer default `GROQ_MODEL` to `llama3-70b-8192`, which Groq shut down on 2025-08-30 (every question would fail). Compose now refuses to start without it, and Render prompts for it like `GROQ_API_KEY`. The README no longer suggests the retired `mixtral-8x7b-32768`
- `setup_readonly` no longer re-grants the read-only role access to every table; it now takes the role name and password from `READONLY_DATABASE_URL` and works with `postgresql+psycopg://` URLs

### Changed
- `npm run lint` (and so CI) now fails on lint warnings, not just errors; the three existing warnings are fixed. `useDialog` and the dialog context moved to `context/dialog.ts` so `DialogContext.tsx` only exports a component (needed for React Fast Refresh)
- CI runs on Python 3.14, the version the Docker image ships, instead of 3.13; the README's badge and prerequisites now say 3.14 (it previously claimed 3.10+, below the 3.11 minimum of the pinned pandas)

### Removed
- Unused duplicate `ask_question` implementation (including debug `print` statements) from `app/routers/ask.py`

---

## [6.0.0] — Chat History & Data Export

### Added
- Persistent chat sessions per dataset and per folder — conversations are saved to the database and can be resumed, renamed, or deleted
- Query results can be exported as CSV or JSON with a customisable filename
- Auto-logout after one hour of inactivity (mouse, keyboard, touch, and scroll activity tracked) — distinct from JWT expiry so active users are never interrupted mid-session

### Changed
- UI layout upgraded to a resizable horizontal split between the chart and table panels
- Folder chat now shows the correct dataset count and resolves folder membership from the server rather than a stale localStorage map

---

## [5.1.0] — Folder Isolation & Config Cleanup

### Added
- Datasets can be organised into folders in the UI
- LLM context is now scoped to only the datasets within the active folder, preventing cross-folder data leakage

### Changed
- `GROQ_MODEL` is fully env-driven with no hardcoded fallback

---

## [5.0.0] — Full-Stack Release

### Added
- React + Vite + TypeScript frontend with a complete UI
- One-click Render deployment via `render.yaml` Blueprint (FastAPI backend, React frontend, PostgreSQL, Redis)
- `GET /health` endpoint for Render health checks
- `setup_readonly.py` for automated read-only user provisioning at container startup

---

## [4.0.0] — Developer Experience & API Completeness

### Added
- `GET /datasets/{id}/preview` endpoint — returns raw data rows via read-only connection
- `/ask` responses now include the raw `results` rows alongside the plain-English answer
- `User` model gains a `created_at` timestamp

### Changed
- All endpoints converted to `async def`; Groq API calls offloaded via `asyncio.to_thread` for non-blocking concurrency
- `GET /datasets/` is now paginated (`skip` / `limit`)
- SQL guard extended to accept `WITH ... AS` CTEs

---

## [3.1.0] — Security Hardening & Performance

### Added
- SQL injection protection via `sqlparse` (SELECT-only allowlist, table allowlist)
- Read-only PostgreSQL role provisioned automatically via Alembic migration
- High-speed CSV ingestion using PostgreSQL `COPY` protocol (~30× faster than row-by-row INSERT)
- Structured logging with specific exception handling throughout

---

## [3.0.0] — Multi-Table Support

### Added
- Users can upload multiple CSVs and define foreign-key relationships between them
- Cross-table JOIN queries supported
- Auto-detect relationships by matching column names across datasets

---

## [2.0.0] — Authentication & Per-User Isolation

### Added
- JWT authentication (register / login)
- Per-user dataset isolation — each user's data is stored in namespaced PostgreSQL tables and inaccessible to other accounts

---

## [1.0.0] — Initial Prototype

### Added
- Single-user, single-table CSV upload with plain-English question answering via Groq
- No authentication, no persistence layer

---

[Unreleased]: https://github.com/affniz/QueryMind/compare/v6.0.0...HEAD
[6.0.0]: https://github.com/affniz/QueryMind/compare/v5.1.0...v6.0.0
[5.1.0]: https://github.com/affniz/QueryMind/compare/v5.0.0...v5.1.0
[5.0.0]: https://github.com/affniz/QueryMind/compare/v4.0.0...v5.0.0
[4.0.0]: https://github.com/affniz/QueryMind/compare/v3.1.0...v4.0.0
[3.1.0]: https://github.com/affniz/QueryMind/compare/v3.0.0...v3.1.0
[3.0.0]: https://github.com/affniz/QueryMind/compare/v2.0.0...v3.0.0
[2.0.0]: https://github.com/affniz/QueryMind/compare/v1.0.0...v2.0.0
[1.0.0]: https://github.com/affniz/QueryMind/releases/tag/v1.0.0
