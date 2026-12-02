# Order Ops Copilot — Progress Log

## Current status

**Phase 3 — Domain Services and Tools: IN PROGRESS (Step 3.6)**

Working agreement: application code is shown in chat and typed in by hand. Only documentation is written directly to the repo.

## Completed phases

### Phase 0 — Requirements and Architecture ✅ (signed off 2026-11-21)

- **What we built:** the architecture ([architecture.md](architecture.md)), data model ([data-model.md](data-model.md)), API specification ([api.md](api.md)), roadmap ([roadmap.md](roadmap.md)) and 13 ADRs ([adr/](adr/)). The base document is [archive/phase0-plan-recovered.md](archive/phase0-plan-recovered.md).
- **Concepts covered:**
  - The model proposes and the server decides (the LLM is not a principal).
  - Confused-deputy risk.
  - Tenant isolation with RLS via `set_config(..., true)`.
  - Responses API replay with `store=false`, including reasoning items.
  - Hash-bound maker-checker approvals.
  - Idempotency keys and the outbox pattern.
  - Pause/resume through checkpoints.
  - Redis delivery vs. Postgres ownership (leases).
  - Time-of-check vs. time-of-use (TOCTOU) re-validation.
- **Decisions:** ADR-0001 to ADR-0013, plus OD-1 to OD-10, all accepted.
- **Tests:** none (design phase).
- **Remaining issues:**
  - The understanding-check questions (RLS when tests run as a superuser; model pinning on resume; a duplicate worker delivery) are still unanswered. They'll be revisited in Phases 2 and 4.

### Phase 1 — Project Foundation and Database ✅ (signed off 2026-11-25)

- **What we built:** a running skeleton. It has:
  - typed settings
  - a FastAPI app factory with structured logging, request ids and one error envelope
  - an async Postgres engine and a Redis client, managed by the lifespan
  - `/health/live` and `/health/ready`
  - Docker Compose: Postgres 17 + pgvector, and Redis
  - two database roles
  - 15 typed models
  - Alembic migrations (a baseline schema, plus append-only audit privileges)
  - a deterministic seed: 2 tenants, 8 users and 16 INR orders, including injection fixtures
- **Concepts covered:**
  - Settings and secrets: fail-fast typed settings, `SecretStr`, and validation errors that never echo input.
  - Logging and requests: structlog through the stdlib with contextvars; pure ASGI middleware vs. `BaseHTTPMiddleware`; one error envelope.
  - Health checks: liveness vs. readiness; lazy pools; the caller owns the deadline (`asyncio.wait_for`).
  - Least privilege: `app_owner` vs. `app_user`, default privileges, and a separate `MigrationSettings` so the runtime never holds the owner credential.
  - Schema rules in the database:
    - a naming convention
    - TIMESTAMPTZ everywhere
    - VARCHAR + CHECK instead of native enums
    - composite tenant-scoped (and currency-scoped) foreign keys
    - invariants as CHECKs (stop reason iff terminal, maker-checker, step shape)
    - `clock_timestamp()` vs. `now()`
    - NULL semantics in UNIQUE constraints and composite FKs
    - JSONB
    - pgvector HNSW
  - Migrations: transactional DDL, `lock_timeout`, offline `--sql` review, and autogenerate's blind spots (CHECK changes, privileges, third-party types).
  - Testing:
    - structural tests over metadata
    - a stairway test with schema+privilege snapshots
    - a models-vs-migrations drift test
    - negative *and* positive privilege tests
    - **mutation testing** to prove that each test can fail
  - Seed data: deterministic uuid5 ids; idempotency via `ON CONFLICT (id)` only; Argon2id with a salt per user; adversarial fixtures.
- **Decisions:**
  - uv and `uv.lock`; Postgres on port 5433 (127.0.0.1).
  - Alembic configured in `pyproject.toml`, with sequential revision ids.
  - Privileges are narrowed in migrations.
  - The seed is deterministic, idempotent and RLS-ready, and refused in prod.
  - No `relationship()` in the models (async lazy-load trap).
  - Refunds require an approval at the schema level (`approval_id NOT NULL`).
- **Tests and results:**
  - **153 tests** (138 unit, 15 integration); ruff clean.
  - Real-Postgres checks: 11 + 18 constraint violations rejected.
  - Mutation runs: 8/8 for migrations and 8/8 for the seed, each re-run on the user's own files.
  - Roadmap exit criteria met:
    - `docker compose up` works.
    - Migrations apply cleanly from empty and downgrade exactly (stairway).
    - Health and database tests pass.
- **Bugs caught in review:**
  - Step 1.4: a zero connect timeout was accepted.
  - Step 1.5b: an FK type mismatch passed 112 unit tests but could not be created in Postgres. This led to the FK type-match test.
  - Step 1.6: two downgrade defects escaped the first stairway test, which led to the snapshot-based stairway.
- **Remaining issues:** none blocking. The optional items are listed under Pending tasks.
- **Next:** Phase 2, Auth and isolation:
  - Argon2 login via tenant slug
  - JWT issue and verify
  - an `AuthContext` dependency
  - a tenant-scoped session helper
  - **RLS policies with FORCE**
  - ownership checks
  - security tests: buyer A can't read buyer B's order; tenant A can't see tenant B even with a missing application filter; no tenant context means zero rows

### Phase 2 — Auth and Isolation ✅ (signed off 2026-11-28, last commit `cac3514`)

- **What we built:**
  - Row-level security on the 14 tenant-owned tables (ENABLE + FORCE, one `tenant_isolation` policy), and `tenant_session()` as the only way to open a tenant-scoped transaction.
  - Argon2id password checks (off the event loop, the same cost for unknown users) and HS256 access tokens with pinned algorithm, issuer, audience and required claims.
  - `POST /auth/login` via tenant slug (OD-1) with one uniform 401, rehash on login, `GET /auth/me`.
  - The Bearer `AuthContext` dependency, per-role scopes and `require_scope` (403).
  - The first service, `services/orders.py`, with one ownership rule, and the first protected read, `GET /orders/{id}` (404 for anything the caller may not see).
  - A named security suite: `uv run pytest -m security`.
- **Concepts covered:**
  - RLS: ENABLE vs. FORCE, USING vs. WITH CHECK, `NULLIF(current_setting(..., true), '')` to fail closed, transaction-local `set_config(..., true)` with pooled connections, and who bypasses RLS anyway (superusers, BYPASSRLS roles, table owners without FORCE).
  - Passwords: Argon2id parameters and rehash, `asyncio.to_thread` for CPU-bound work, timing-safe unknown users (dummy hash), compare-and-swap updates.
  - Tokens: why the server pins the algorithm (`alg: none`, algorithm confusion), `iss`/`aud`, required claims, scopes capped by the role, rejection reasons logged but never sent.
  - 401 vs. 403 vs. 404, and the order they are checked in; ownership as part of the query, so "not yours" and "does not exist" are the same answer.
  - Defence in depth only counts if each layer is tested alone (the application tenant filter vs. RLS).
  - Fail-closed inventories: tables without RLS, routes without a token, roles not yet known (`is not SUPPORT`) all fail or restrict by default.
  - SQLAlchemy async: `expire_on_commit=False`, `DetachedInstanceError` vs. `MissingGreenlet`.
  - Testing: positive controls against vacuous passes, spies, patching where a name is used, simulated races, log-leak canaries, exact response key sets, mutation testing.
- **Decisions:** see the decisions log for 2026-11-25 to 2026-11-28 (RLS policy, tokens, login, ownership in services, exact response fields, the security suite).
- **Tests and results:**
  - **230 tests** (184 unit, 46 integration); **74 in the security suite**; ruff clean.
  - Mutation runs: 2.1 8/8, 2.2 14/14, 2.3 14/14, 2.4 10/11 (1 equivalent by design), 2.5 6/6.
  - Roadmap exit criteria met:
    - Buyer A can't read buyer B's order by id: `test_an_order_the_caller_may_not_see_does_not_exist[another-buyers-order]`, and end to end with an edited token: `test_a_token_edited_to_claim_another_buyer_is_rejected`.
    - Tenant A can't see tenant B even with a missing application filter: `test_a_tenant_sees_only_its_own_rows_even_without_a_filter`, `test_another_tenants_row_is_invisible_even_by_its_id`, and the reverse (only the application filter working) in `test_the_service_filters_by_tenant_even_when_rls_would_not`.
    - No tenant context means zero rows: `test_without_tenant_context_nothing_is_visible` (and writes rejected).
  - Phase 0's open question "RLS when tests run as a superuser" is answered by `test_the_runtime_role_cannot_bypass_rls`: a superuser would skip every policy, so the role the app connects as is checked.
- **Bugs caught in review:**
  - Step 2.1: a seed test passed vacuously over zero rows once RLS hid them; fixed with tenant-scoped queries and a row count.
  - Step 2.2: an unkillable mutant (`return known_user`) exposed a missing test (the dummy hash matching).
  - Step 2.4: `OrderResponse` was missing `delivered_at` and every test still passed; fixed with an exact-keys assertion.
- **Remaining issues:** none blocking. Open items under Pending tasks: `is_active` is checked only at login, no login rate limit yet, the API docs are public in every environment, and dropping only a route's scope (keeping the token check) is not observable until some role lacks `orders:read`.
- **Next:** Phase 3, Domain services and tools: order, shipment and refund services (eligibility, remainder, locking), the email outbox, a mock carrier, policy ingestion with hybrid retrieval, the `ToolSpec` registry with strict schemas, the 7 tools, and the REST read endpoints.

## Phase 1 plan

| Step | Scope | Status |
|---|---|---|
| 1.1 | Project layout, dependency management (uv: `pyproject.toml` + `uv.lock`), `.gitignore`, `.env.example`, typed settings (`pydantic-settings`), first unit tests, ruff | ✅ Done (commit 8359c22) |
| 1.2 | Docker Compose: Postgres + pgvector, Redis, database roles (`app_owner`, `app_user`) init script | ✅ Done (verified 2026-11-22) |
| 1.3 | FastAPI app factory, structured JSON logging (structlog), request-id middleware, error envelope | ✅ Done (commit 836d71f) |
| 1.4 | Async SQLAlchemy engine and session, Redis client, lifespan management, `/health/live`, `/health/ready` | ✅ Done (commit d339780 + fix commit) |
| 1.5a | Base, naming convention, column helpers; identity + commerce models (tenants, users, orders, order_items, shipments, shipment_events, refunds); structural tests | ✅ Done (commit dcae748) |
| 1.5b | Agent and approval models (conversations, messages, agent_runs, agent_steps, approvals, approval_audit, audit_log, memories + pgvector); refunds gain approval and run links | ✅ Done (commit b82f158) |
| 1.6 | Alembic (async env, run as `app_owner`), baseline migration, upgrade/downgrade test; audit tables append-only for `app_user` | ✅ Done (commit 6ad0393) |
| 1.7 | Seed script (2 tenants, buyers, support staff, orders in INR), integration tests against real Postgres | ✅ Done (commit 4acb286) |

## Phase 2 plan

| Step | Scope | Status |
|---|---|---|
| 2.1 | Row-level security: migration 0003 (ENABLE + FORCE + `tenant_isolation` policy on the 14 tenant-owned tables), `db/session.py` (`tenant_session`), RLS integration tests; existing tests made tenant-aware | ✅ Committed (`76e61dc`) |
| 2.2 | `app/auth.py`: Argon2id verify (off the event loop) and rehash, HS256 JWT issue and verify, `AuthContext`; JWT settings | ✅ Committed (`0e890a7`) |
| 2.3 | `POST /auth/login` via tenant slug (OD-1) with a uniform 401 for every failure, rehash on login, `GET /auth/me`, the Bearer `AuthContext` dependency (moved here from 2.4: `/auth/me` needs it), session factory in the lifespan | ✅ Committed (`1eaeb53`) |
| 2.4 | `require_scope` (403), `ForbiddenError`, the first service (`services/orders.py`: one ownership rule, application tenant filter as well as RLS), `seed_test_database` test helper; the first protected read (`GET /orders/{id}`): 404 for anything the caller may not see. `is_active` on sensitive endpoints is deferred to the first sensitive endpoint (refunds, Phase 3) | ✅ Committed (`b3b3077`) |
| 2.5 | Security suite: a `security` marker over the existing security tests (`uv run pytest -m security`), plus three new tests: every route needs a token unless it is on the public list; the runtime role cannot bypass RLS; an edited token cannot read another buyer's order end to end. Phase 2 wrap-up | ✅ Committed (`cac3514`), applied on request |

## Phase 3 plan

Each new table arrives in the step that first uses it (as with `relationship()`: nothing before a service needs it).

| Step | Scope | Status |
|---|---|---|
| 3.1 | Order and shipment reads: `services/orders.list_recent_orders` (keyset pagination), `services/shipments.get_shipments`; `GET /orders` and `GET /orders/{id}/shipments`; `Money` moves to `app/schemas.py`; `InvalidRequestError` (422) | ✅ Committed (`17f77a7`) |
| 3.2 | Refund eligibility and the refundable remainder: pure rules plus a loader in `services/refunds.py`; `GET /orders/{id}/refund-eligibility`. Exit criterion: unit tests for eligibility and remainder. Rules agreed 2026-11-28 | ✅ Committed (`6980412`); written to the repo from the verified scratch copy at the user's request (287 tests; 16/16 mutations caught) |
| 3.3 | ✅ Exit criterion met (idempotency and concurrency tests). Refund execution: `execute_refund` consumes an approved approval exactly once, locks the order (`FOR UPDATE`), re-checks the remainder, writes with `idempotency_key = sha256(run_id ‖ call_id)` and returns the existing refund on conflict; `is_active` re-check. Exit criterion: refund idempotency tests, plus a concurrency test. Split in two for typing (verified together in scratch: 328 tests; 26/26 mutations caught) | |
| 3.3a | `services/keys.py` (`canonical_json`, `args_hash`, `idempotency_key`); in `services/refunds.py`: `RefundRequest` (the `create_refund` arguments), `Refusal`, `RefundRefused`, `check_request`; unit tests | Reviewed 2026-11-30: typed code identical to scratch (docstrings and comments left out); 310 tests; 10/10 mutations caught on the typed code. ✅ Committed (`16ae500`) |
| 3.3b | `execute_refund` (approval lock → hash → replay → status, expiry, `is_active` → order lock → `check_request` → refund + consumed approval + audit row), `assess_order` shared with the eligibility read; the `refund_call_rows`/`add_refund_call` test helpers (`add_refund` rebuilt on them); integration tests including two concurrency tests | Done: written to the repo from the verified scratch copy at the user's request (328 tests; 18/18 mutations caught). ✅ Committed (`995874e`) |
| 3.4 | Email outbox: migration 0004 (`email_outbox` + RLS), `services/email.py` (idempotent enqueue, recipient allow-list as a domain rule), a dispatcher with a mock mailer (`FOR UPDATE SKIP LOCKED`, attempts and backoff) per tenant; the cross-tenant claim waits for OD-2 (Phase 4). Exit criterion: email idempotency tests. Verified in scratch: 373 tests; 20 of 24 mutations caught, 4 equivalent (two through RLS, two by construction). The table and migration 0004 were typed first and committed (`57f8382`, reviewed); the rest (`enqueue_email`, `deliver_next`, `MockMailer`, the email tests) followed (reviewed: 16/16 mutations caught on the typed code) | ✅ Committed (`57f8382`, `6c57aea`) |
| 3.5 | Mock carrier over httpx: a small carrier app, `services/carrier.py` (timeouts, bounded retries for reads only), refreshing a shipment's events; carrier text stays untrusted data | Done: written to the repo from the verified scratch copy at the user's request (423 tests; 27/27 mutations caught, 3 of them after tests were added); awaiting commit |
| 3.6 | Policy corpus and ingestion: migration 0005 (`policy_documents`, `policy_chunks` with generated `tsvector`, HNSW + GIN, RLS), 8–12 synthetic INR policy documents (some versioned or conflicting, OD-7), chunking, embeddings through the first piece of `agent/llm_gateway.py` (the only `openai` importer), `POST /admin/policies` with a new `policies:manage` scope; a deterministic fake embedder for tests | In progress: verified in scratch on `db38c8a` (482 tests; 26/26 mutations caught, one after a test was added; one more is equivalent by design) |
| 3.7 | Hybrid retrieval: pgvector + full-text search fused with reciprocal rank fusion, the current version of each document only, tenant-filtered (explicit filter + RLS + iterative index scans). Exit criterion: retrieval is tenant-filtered; plus a small labelled retrieval check | Pending |
| 3.8 | `tools/registry.py`: `ToolSpec`, `ToolContext`, the `{ok, result | error}` envelope, the Pydantic → OpenAI strict-schema converter, exposure filtered by scopes. Exit criterion: the converter passes OpenAI strict-mode rules | Pending |
| 3.9 | The 7 tools as thin adapters over the services: `get_order`, `list_recent_orders`, `get_shipments`, `get_refund_eligibility`, `search_policies`, `create_refund` (approval-gated), `send_email`. A test proves no argument schema carries identity (ADR-0005) | Pending |
| 3.10 | Security-suite additions and the Phase 3 wrap-up | Pending |

**Refund-eligibility rules (agreed by the user 2026-11-28, as proposed; implemented in Step 3.2):**

| Order situation (seed order) | Eligible? | Reason the model can use |
|---|---|---|
| Delivered ≤ 30 days ago (ORD-1001, ORD-1008) | Yes: damaged, wrong item, other | — |
| Delivered > 30 days ago (ORD-1006) | No | `OUTSIDE_RETURN_WINDOW` |
| Shipped and lost (ORD-1007) | Yes: not delivered | — |
| Shipped, ETA passed by ≥ 3 days (ORD-1003) | Yes: not delivered | — |
| Shipped and on time (ORD-1002) | No | `IN_TRANSIT` |
| Placed, not shipped (ORD-1004) | No | `NOT_SHIPPED` (cancel instead) |
| Cancelled (ORD-1005) | No | `CANCELLED` |
| Nothing left to refund | No | `FULLY_REFUNDED` |
| Delivered, but no delivery date recorded (not in the seed) | No, fail closed | `DELIVERY_DATE_UNKNOWN` (added in 3.2: the schema does not force `delivered_at`) |

## Implemented features

- **Typed settings** (`app/config.py`): loaded once and validated at startup. Secrets (including database and Redis URLs) are `SecretStr`, input is hidden in validation errors, and settings are frozen.
- **App factory** (`app/main.py`): `create_app(settings)`, run with `uvicorn app.main:create_app --factory`.
- **Structured logging** (`app/logging_config.py`): structlog and stdlib logging share one pipeline. JSON in test/prod, console in dev. Every line includes `request_id` (via contextvars) and the logger name. Tracebacks are plain text with no local variables.
- **Request context middleware** (`app/middleware.py`): pure ASGI. Validates or generates `X-Request-ID`, writes one access log line per request (path only), and returns a safe 500 for unexpected exceptions.
- **Error envelope** (`app/errors.py`): every error is `{"error": {code, message, request_id, details?}}`. Validation errors never echo the submitted input. Framework headers (e.g. `Allow`) are preserved.
- **ORM models, identity and commerce** (`db/base.py`, `db/models.py`): tenants, users, orders, order_items, shipments, shipment_events, refunds. Includes a naming convention, timestamps that are always TIMESTAMPTZ, statuses stored as VARCHAR + CHECK, composite tenant-scoped foreign keys (plus currency for items and refunds), and a unique idempotency key on refunds. Tables are created by Alembic migrations (Step 1.6).
- **Structural schema tests** (`tests/unit/test_models.py`): tenant_id on every table, tenant_id in every reference between tenant tables, money as BIGINT with currency, timezone-aware timestamps, DDL compiles and names are ≤ 63 characters.
- **Migrations** (`db/migrations/`, `[tool.alembic]` in `pyproject.toml`): async `env.py` running as `app_owner` via `MigrationSettings`, `lock_timeout = 5s`, a pgvector render hook, and offline `--sql` mode. `0001_baseline_schema` (autogenerated, reviewed) creates all 15 tables. `0002_runtime_role_privileges` makes `approval_audit` and `audit_log` append-only for `app_user` and hides `alembic_version` from it.
- **Migration tests**: a single head and offline rendering (unit); a stairway with schema+privilege snapshots, models vs. migrations drift, and runtime-role privilege checks, both negative and positive (integration).
- **Seed** (`db/seed.py`, `uv run python -m db.seed`): 2 tenants × (4 users, 8 orders covering delivered, in transit, overdue, placed, cancelled, outside the refund window, lost, and an injection note). Deterministic, idempotent, runs as `app_user`, refuses `ENV=prod`.
- **Local infrastructure** (`docker-compose.yml`): Postgres 17.12 + pgvector 0.8.7 on `127.0.0.1:5433`, and Redis 7.4 on `127.0.0.1:6379` with persistence disabled on purpose (ADR-0002).
- **Database roles** (`infra/postgres/init/01-roles-and-databases.sh`): `app_owner` (owns the schema, used for migrations) and `app_user` (runtime; no DDL, no BYPASSRLS). Default privileges mean future tables are automatically granted SELECT/INSERT/UPDATE/DELETE to `app_user`. Databases: `orderops` and `orderops_test`.

## Decisions log

- **2026-11-21: uv replaces pip-tools for dependency management.** Direct dependencies live in `pyproject.toml` `[project.dependencies]`, and dev tools go in `[dependency-groups].dev`. `uv.lock` is the cross-platform pinned lock and gets committed. Python is pinned with `.python-version` (3.12), and `requires-python = ">=3.12"`. The old `requirements.txt` and `requirements-dev.in` are redundant now.

- **2026-11-22: Alembic is configured in `pyproject.toml` (`[tool.alembic]`), with no `alembic.ini`.** Revision ids are sequential and readable (`--rev-id 0001`). The owner credential is read by a separate `MigrationSettings`, so the runtime `Settings` cannot load it. Migrations connect with `lock_timeout = 5s` and `application_name = order-ops-migrations`. Generated migrations go through `ruff check --fix` and `ruff format` (post-write hooks); E501 is ignored for `db/migrations/versions/*` only.
- **2026-11-22: privileges are changed in migrations, not in the init script.** The init script grants `app_user` default DML on every new table. Migration 0002 narrows that: `approval_audit` and `audit_log` lose UPDATE/DELETE, and `alembic_version` loses everything.

- **2026-11-25: the seed is deterministic and idempotent.** Ids are `uuid5(SEED_NAMESPACE, name)`, and inserts use `ON CONFLICT (id) DO NOTHING`, so conflicts on any *other* unique column still fail loudly. It runs as `app_user`, one transaction per tenant with `app.tenant_id` set, so it already matches Phase 2's RLS. Demo passwords come from `SEED_USER_PASSWORD` (12+ characters) and are hashed with Argon2id (`argon2-cffi`, ADR-0004). The seed refuses to run with `ENV=prod`. Both tenants deliberately share emails and order numbers, and the data includes two prompt-injection fixtures (a buyer note and a carrier event) for Phases 7 and 8.

- **2026-11-25: one RLS policy, `tenant_isolation`, for all roles, on every table with `tenant_id`; `tenants` has none (OD-1).** `ENABLE` + `FORCE`, so the owner is filtered too. The table list is frozen inside migration 0003, not imported from the models. A test derives the expected list from the models, so a future tenant table fails until its migration adds RLS. Sessions come from `db/session.py` `tenant_session()` only: one transaction, `set_config(..., true)`, commit on success, rollback on error, with `expire_on_commit=False`.

- **2026-11-25: access tokens (ADR-0004, refined).** PyJWT, HS256 only, with the algorithm pinned by the server. Claims: `iss`, `aud`, `sub`, `tenant_id`, `role`, `scopes`, `iat`, `exp`, `jti`; all required. `iss` and `aud` were added to the ADR's list so a token minted for another service with the same key is refused. `JWT_SECRET` must be 32+ characters; `ACCESS_TOKEN_TTL_SECONDS` defaults to 900, bounded to 60–3600. Scopes are an explicit allow-list per role (`ROLE_SCOPES`), and verification rejects a token whose scopes exceed what its role allows today. Argon2 hashing and verification run in a worker thread; an unknown user is verified against a dummy hash so timing does not reveal which emails exist; a corrupt stored hash fails closed.

- **2026-11-25: login (OD-1).** `authenticate()` reads `tenants` in a session with no tenant set (that table has no RLS; every other table shows zero rows there), then the user inside `tenant_session`. Every failure path (unknown tenant, unknown email, wrong password, inactive account) runs exactly one Argon2 verification and returns the same 401. The database transaction ends before Argon2 runs, so a slow hash never holds a pooled connection. An outdated hash is replaced on login with a compare-and-swap `UPDATE … WHERE password_hash = <the hash just verified>`, so a password changed meanwhile is never overwritten. Logs name the tenant slug or user id, never the email, password or token. `AppError` subclasses can carry response headers (`AuthenticationError` sends `WWW-Authenticate: Bearer`).

- **2026-11-26: ownership lives in services, as a query filter.** `services/orders.visible_orders(auth)` is the single starting point for every order query: the tenant filter (repeating RLS, so either layer alone isolates tenants) plus, for every role except support, `buyer_id = caller`. Fail-closed for roles added later. The check is part of the query, not a check after fetching, so "not yours" and "does not exist" take the same path and return the same 404. Services return `None` for "not visible"; the API turns it into `NotFoundError` (services know nothing about HTTP). Routes open `tenant_session(sessions, auth.tenant_id)` explicitly rather than through a yield dependency, so the commit visibly happens before the response is built.
- **2026-11-28: response tests pin the exact set of fields.** Pydantic silently drops keyword arguments a model does not declare, so a missing field in a response model is invisible unless a test asserts the key set. The same assertion catches a column exposed by accident (for example `buyer_note`). Every new response model gets one exact-keys assertion.
- **2026-11-28: the security suite is a pytest marker, not a separate folder.** `@pytest.mark.security` (or a module `pytestmark`) tags every test whose failure means a leak or a bypass, wherever it lives; `uv run pytest -m security` runs exactly those, and Phase 8's CI gate can require 100% of them. New in 2.5: `tests/unit/test_route_protection.py` calls every route without a token and expects 401, except an explicit `PUBLIC` list that must name only real routes; it walks routes with `fastapi.routing.iter_route_contexts` because FastAPI 0.165 keeps included routers as wrappers in `app.routes` (a positive control fails loudly if that walk changes). `test_the_runtime_role_cannot_bypass_rls` checks that the app's role, directly or through membership, is not a superuser, has no BYPASSRLS and owns no table, with `app_owner` as the control.
- **2026-11-28: lists use keyset pagination with an opaque cursor (Step 3.1).** `GET /orders` sorts by `(placed_at DESC, id DESC)` and continues after the last row's `(placed_at, id)` with a row comparison, fetching `limit + 1` rows to know whether another page exists. Unlike OFFSET, a page costs the same at any depth and does not skip or repeat rows when new orders arrive. `id` breaks ties, so the sort is total. The cursor is base64url JSON, opaque to clients but neither secret nor signed: it is only a position, and the ownership filter applies to every page, so an edited or borrowed cursor reaches nothing new (tested). A malformed cursor is a 422 `VALIDATION_ERROR` (`InvalidRequestError`), decided before the database is touched.
- **2026-11-28: `/orders/{id}/shipment` became `/orders/{id}/shipments` (Step 3.1).** The schema allows several shipments per order (split deliveries), so the response is `{order_id, shipments: [...]}`, each with its events newest first. A visible order with no shipment is `200` with an empty list; an order the caller may not see is the usual `404`. Carrier-written event text is returned as data; delimiting it for the model is Phase 7's job.
- **2026-11-28: refund eligibility is a pure function over loaded rows (Step 3.2).** `services/refunds.assess_eligibility(order, shipments, refunds, now=...)` decides; `get_refund_eligibility` only loads (through `visible_orders`) and calls it. Every rule is unit-tested without a database, `now` is passed in (no clock inside the rules), and Step 3.3 re-runs the same function inside its locked transaction. The order's state is judged first and the remainder second, so a cancelled order says `CANCELLED`, not `FULLY_REFUNDED`. One `reason` (not a list): the rules never produce two. An order status without a rule hits `assert_never` and fails closed (500). The agreed values (30 days, 3 days) are pinned by their own test, because the boundary tests are written in terms of the constants.
- **2026-11-30: how a refund is executed (Step 3.3).** `execute_refund(session, tenant_id, run_id, call_id, request, now=...)` runs inside the caller's transaction, so the worker (Phase 4) commits the refund and the step result together (ADR-0008). It raises `RefundRefused(Refusal, detail)` and writes nothing when the call may not be carried out; turning that into the tool's `{ok: false, error}` is the tool layer's job (3.9). Order of work: lock the approval (`FOR UPDATE`) → recompute the hash from the arguments being executed → if this call's refund already exists, return it (`replayed=True`), even if the approval has since expired → approval must be `approved` and `now < expires_at` → requester **and** approver must still be active → lock the order through the requester's own `visible_orders` view → `check_request` against eligibility recomputed now → insert the refund as `processing`, mark the approval `consumed`, append an `approval_audit` row (actor NULL: the system). Locks are always taken approval first, order second, so two executions cannot deadlock each other.
- **2026-11-30: lock-then-look-up instead of `ON CONFLICT DO NOTHING` (Step 3.3).** Under the approval lock, a second execution of the same call waits, then finds the committed refund by its idempotency key and returns it. The plan's `ON CONFLICT` read-back would be unreachable code behind that lock. `UNIQUE(tenant_id, idempotency_key)` stays as the backstop: with the approval lock removed (mutation 1), the second execution fails with an IntegrityError and still no duplicate exists.
- **2026-11-30: `‖` in ADR-0007/0008 means "one canonical JSON array" (Step 3.3).** `args_hash = sha256(canonical_json([tool_name, args, str(run_id), call_id]))`, `idempotency_key = sha256(canonical_json([str(run_id), call_id]))`, with `canonical_json` = sorted keys, no whitespace, UTF-8. Gluing strings would let `("ab", "c")` and `("a", "bc")` hash the same. A unit test pins both formulas to literal strings, because stored approvals and refunds hold these values. The hash is taken over `RefundRequest.model_dump(mode="json")`, the validated arguments, so `"amount_minor": 500` and a reordered dict hash the same, and `amount_minor` is strict (no float, string or bool). `RefundRequest` forbids extra fields, so `tenant_id` or `requested_by` in a call's arguments is a validation error (ADR-0005).
- **2026-11-30: a new refund starts as `processing` (Step 3.3).** The money is promised but not paid out: it counts against the remainder at once. Nothing moves it to `succeeded` yet (see Pending tasks).
- **2026-11-30: who may receive email (Step 3.4).** Only active users of the sender's tenant: a buyer only themselves, support staff any active user of the tenant (`services/email.allowed_recipients`, fail-closed for roles added later like `visible_orders`). `email_outbox.recipient_id` has a composite FK to `users(tenant_id, id)`, so the database itself refuses a recipient from another tenant. This is stricter than architecture.md's "support can email allow-listed domains": no outside address can receive email at all, which closes the "email the order details to attacker@…" injection. A per-tenant domain list can be added if a real need appears.
- **2026-11-30: queueing an email is idempotent per call, guarded by `ON CONFLICT` (Step 3.4).** `enqueue_email` runs in the caller's transaction: look the key up → check the recipient → `INSERT … ON CONFLICT (tenant_id, idempotency_key) DO NOTHING` → read the row back. Unlike refunds there is no row to lock first, so the unique index is the guard: a concurrent call with the same key waits on it, inserts nothing, then reads the committed row (`replayed=True`). A replay is answered before the recipient check (like a refund replay before the expiry check). The same key with a different address, template or payload raises `KEY_REUSED`: a key names one email, so a mismatch is a bug, not a retry.
- **2026-11-30: delivery (Step 3.4).** `deliver_next` delivers one email per transaction: the oldest due pending email of the tenant, locked `FOR UPDATE SKIP LOCKED`, so parallel dispatchers each take a different email instead of waiting. A failure records our error code (never the provider's text), and the email is retried after 30 s, then 1, 2, 4… minutes (capped at 1 h); after 5 attempts it becomes `failed`. Delivery to the provider is at-least-once (a crash after sending and before the commit sends again), and the provider deduplicates on the same idempotency key (ADR-0008), so the recipient receives one email. The row stays locked while the provider is called; acceptable with short mailer timeouts, revisit with a lease column if that changes (Phase 9). The values 5 / 30 s / 1 h are proposals, pinned by a test.
- **2026-11-30: the runtime role cannot DELETE outbox rows (Step 3.4, migration 0004).** Whether an email went out is a database fact (ADR-0008), so it is kept like audit history; status changes are UPDATEs. Retention, if needed, runs as the owner.
- **2026-12-01: the carrier client (Step 3.5).** `services/carrier.CarrierClient.track(number)` sends only GETs, so every retry is safe. It allows 3 attempts in all, waiting with full jitter (a random 0–0.25 s, then 0–0.5 s, …, never above 2 s). It honours `Retry-After` in seconds, capped at the same 2 s, and ignores the HTTP-date form. Timeouts: 1 s to connect, 2 s to read. It retries timeouts, connection errors and 429/500/502/503/504. Any other refusal is `REJECTED` straight away, and 404 means "unknown number" (`None`). The answer is validated whole with Pydantic: aware datetimes, known status codes, bounded text, at most 200 events, and the same tracking number that was asked for. Anything malformed is `BAD_RESPONSE`, and the carrier's content is never echoed. A tracking number must match `[A-Z0-9]{6,32}` before it goes into the URL. The retry values are proposals, pinned by a test.
- **2026-12-01: refreshing shipments (Step 3.5).** `refresh_shipments(sessions, auth, order_id, carrier)` makes three moves: read (visibility first, so the carrier never hears about an order the caller may not see) → call the carrier **with no transaction open** → write under `SELECT … FOR UPDATE` on the order, the same lock a refund takes. Under that lock, the events already stored are re-read and only new `(occurred_at, code)` pairs are inserted, so concurrent refreshes never store an event twice. No unique constraint or migration was needed. The carrier's status, mapped (`EXCEPTION` is a delay, still in transit), and its ETA replace ours. `last_event_at` is the latest of stored and new events. Carrier text is stored verbatim as data.
- **2026-12-01: when an order becomes delivered (Step 3.5).** Only a `shipped` order, and only once **every** shipment is delivered **and** has a DELIVERED scan. `delivered_at` is the latest of those scans (`delivery_time`, a pure function). A delivered status without a scan leaves the order shipped: no date, no return window (fail closed, as in 3.2). An order that is already delivered keeps its `delivered_at`, so a late carrier re-scan cannot stretch the return window. This is what lets refund eligibility follow real deliveries.
- **2026-12-01: `httpx` became a runtime dependency (Step 3.5).** Moved from the dev group by editing `pyproject.toml` and running `uv lock`, which keeps the locked version (0.28.1). `uv add` re-resolves, and in scratch it silently upgraded httpx to 0.29.0. Moving a dependency between groups must not change its version.
- **2026-12-01: the LLM gateway starts with embeddings (Step 3.6).** `agent/llm_gateway.py` is the only module that imports `openai` (a test scans the source tree for it) and the only place the API key is unwrapped. `OpenAIEmbedder.embed(texts)` sends batches of 64 with the configured model (`OPENAI_EMBEDDING_MODEL`, default `text-embedding-3-small`) at `dimensions=1536` (OD-9). The answer is re-sorted by `index`, because the API need not keep input order, and checked: one vector per input, each of 1536 dimensions. Failures become `LLMError` codes (`RATE_LIMITED`, `UNAVAILABLE`, `REJECTED`, `BAD_RESPONSE`), raised `from None` so no provider text (which can echo a key) travels on. Retries are the SDK's own (2 retries with backoff, 20 s timeout), safe because an embedding call changes nothing. The app creates one `AsyncOpenAI` client in the lifespan and closes it on shutdown. Routes receive an `Embedder` through `EmbedderDep`, and tests replace it with `FakeEmbedder` (hashed word vectors: deterministic, offline, similar texts give similar vectors).
- **2026-12-01: `openai` 3.61 brings `httpx2`, which settles the old httpx2 question (Step 3.6).** The official SDK (github.com/openai/openai-python) depends on `httpx2`. httpx2's metadata names github.com/pydantic/httpx2 and Tom Christie (httpx's author), and the lockfile shows the source is pypi.org. Self-reported metadata alone could be faked, but a squatter cannot make the official SDK depend on it. With httpx2 installed, Starlette's TestClient uses it and the deprecation warning is gone. The carrier client (3.5) stays on `httpx` 0.28.1 for now. The dependency was added by editing `pyproject.toml` and running `uv lock`, and the lockfile diff contains only additions.
- **2026-12-01: policy documents are versioned and append-only (Step 3.6, migration 0005).** `policy_documents` (slug, title, version, effective_from, content_sha256) and `policy_chunks` (ordinal, content, `vector(1536)` embedding, and a `tsvector` **generated by Postgres** from the content, so keyword search can never disagree with the text). Indexes: HNSW (cosine) on embeddings, GIN on the tsvector. RLS on both tables, and `app_user` has no UPDATE or DELETE on either: a published version is never edited or removed, so what the assistant quoted can always be found again. A change is uploaded as the next version. Choosing the current version at query time is Step 3.7.
- **2026-12-01: ingestion (Step 3.6).** `ingest_policy(sessions, tenant_id, document, embedder)`: if the latest version already has the same text (sha256), title and effective date, nothing happens, **not even an embedding call**. Otherwise chunk → embed with no transaction open (the 3.5 rule) → write under a **transaction-scoped advisory lock** on `policy:{tenant}:{slug}`. The next version has no row yet to `FOR UPDATE`, so the lock is taken on its name. Under the lock the latest version is read again, so two concurrent uploads produce one version, not an IntegrityError. Chunks are at most 1,200 characters, never mix two sections, and each starts with "Title — Section" so a chunk found alone still says where it is from. `POST /admin/policies` (scope `policies:manage`, support only) answers 201 for a new version, 200 for an unchanged one, and 503 `UPSTREAM_UNAVAILABLE` (a new `AppError`) when embeddings fail, having written nothing.
- **2026-12-01: the corpus (Step 3.6, OD-7).** Ten Markdown files in `db/policies/` with `slug / title / effective_from` front matter. `returns-and-refunds` comes in two versions (2025: 15 days, full refunds only; 2026: 30 days, partial refunds). `seller-faq-legacy` is informal and deliberately contradicts the official policy, saying so itself. The current texts state the rules the code enforces (30 days, three days past the ETA, maker-checker, email only to the marketplace's own users), and a test checks those sentences. `load_corpus` returns files oldest first, so versions are numbered in publishing order.
- **2026-11-26: correction on `expire_on_commit=False`.** Without it, reading an attribute after the session block has closed raises `DetachedInstanceError` (seen in Step 2.4's mutation run), and reading one after a commit while the session is still open raises `MissingGreenlet` (an implicit async reload). Both are prevented by the setting.

## Database changes

- 2026-11-22: Cluster initialised by the init script. Created roles `app_owner` and `app_user` (both NOSUPERUSER, NOBYPASSRLS), databases `orderops` and `orderops_test` (owned by `app_owner`, CONNECT revoked from PUBLIC), extension `vector` in both, and default privileges for `app_user`. No application tables yet.
- 2026-11-22: `alembic upgrade head` on the dev database `orderops`: 0001 (15 tables, HNSW index on `memories.embedding`) and 0002 (privileges). As `app_user`: `approval_audit`/`audit_log` SELECT and INSERT only; `alembic_version` no access; `refunds` full DML.
- 2026-11-25: dev database `orderops` seeded (`python -m db.seed`): 2 tenants, 8 users, 16 orders, 18 items, 12 shipments, 20 events. A second run inserted 0 rows.

## Tests and results

| Date | Step | Command | Result |
|---|---|---|---|
| 2026-11-22 | 1.1 | `pytest` | 5 passed (test_config.py) |
| 2026-11-22 | 1.1 | `ruff check .` / `ruff format --check .` | Clean |
| 2026-11-22 | 1.1 | Load real `.env` through `get_settings()` (values not printed) | Loads OK |
| 2026-11-22 | 1.2 | `docker compose up -d` → `ps` | postgres and redis both `healthy` |
| 2026-11-22 | 1.2 | Role flags | `app_owner` and `app_user`: rolsuper, rolbypassrls, rolcreatedb and rolcreaterole all false |
| 2026-11-22 | 1.2 | Database ACLs | Only `app_owner` and `app_user` may CONNECT; PUBLIC may not |
| 2026-11-22 | 1.2 | NEGATIVE: `app_user` CREATE TABLE | `permission denied for schema public` ✅ |
| 2026-11-22 | 1.2 | Default privileges probe (`orderops_test`, rolled back) | `app_user` INSERT and SELECT ok; TRUNCATE denied; DROP denied (`must be owner`) ✅ |
| 2026-11-22 | 1.2 | Host connection via `get_settings().database_url` | user=app_user, db=orderops, server 17.12, vector 0.8.7 (the container, not the local Postgres on 5432) ✅ |
| 2026-11-22 | 1.2 | Redis via `REDIS_URL` | PING ok; save disabled; appendonly no ✅ |
| 2026-11-22 | 1.4 | `uv run pytest` (Docker up) / `-m "not integration"` | 22 passed / 20 passed, 2 deselected |
| 2026-11-22 | 1.4 review | `db_connect_timeout_seconds=0` against real Postgres | Settings accepted it; connection FAILED with `TimeoutError` (bug confirmed) |
| 2026-11-22 | 1.4 fix | Steps 1.1–1.4 suite (Docker up) | 25 passed; `db_connect_timeout_seconds=0` now rejected at startup |
| 2026-11-22 | 1.5a (scratch) | Unit suite including structural model tests | 59 passed |
| 2026-11-22 | 1.5a (scratch) | `create_all` on orderops_test as app_owner, 11 bad inserts, then rollback | All 11 rejected by the named constraint (cross-tenant FK ×2, currency mismatch, amount 0, key format, duplicate idempotency key, enum, uppercase email, lowercase currency, quantity 0, tenant delete). 0 tables remain afterwards |
| 2026-11-26 | 2.4 (scratch) | `uv run pytest` / `-m "not integration"` · ruff | 225 passed / 181 passed, 44 deselected · clean |
| 2026-12-01 | 3.4 rest (in the repo) | `services/email.py` typed by the user; the test helpers and the 3 email test files copied unchanged from the verified scratch · `uv run pytest` / `-m security` · ruff | First run: 369 passed, 4 failed, all from 3 misspelled names in `email.py` (`KEY_REFUSED`, `recepient_id`, `allowed_recepients`), fixed at the user's request; the logic was identical to the scratch version · 373 passed / 111 security · clean |
| 2026-12-01 | 3.4 review (table and migration, `57f8382`) | Typed files vs. scratch · ruff · suites · 4 migration mutations on a copy of the typed tree (test DB reset after each) | Logic identical; left out: the `EmailStatus.FAILED` and `EmailTemplate.MESSAGE` comments, the `outbox` section rule and the `EmailOutbox` docstring, and the comment above `SAME_TENANT` in 0004 · clean · 249 passed, 88 deselected / 104 security / 337 passed · 4/4 caught ✅ · dev DB at 0004 |
| 2026-12-01 | 3.6 review (typed app code; tests and corpus written in by request) | Typed files vs. scratch · ruff · full suite | **Four defects:** `policies:manage` granted to buyers instead of support (security) · `policies_api.router` not registered in `app/main.py` (the endpoint is a 404) · `pieces()` broken: the loop yields every paragraph unsplit and unstripped, then the word-splitting code runs once after the loop on the last paragraph, **duplicating its text** · `embed()` annotated `-> list[list[tuple]]`. Also: 3 import-order errors (I001) and 3 files needing `ruff format`; the migration lacks the "copied from 0003" comment; several docstrings and comments left out · 9 failed, 472 passed (the suite caught every defect except the annotation) · lockfile identical to scratch, venv in sync |
| 2026-12-03 | 3.6 re-review (after the user's fixes) | Typed files vs. scratch · ruff · `pytest` / `-m "not integration"` / `-m security` · the 26 scratch mutations on a copy of the typed tree with its own venv (test DB reset after each migration mutant) | Three of four fixed: the scope is on support only, the router is registered, `pieces()` matches scratch. **Still open:** `OpenAIEmbedder.embed` is annotated `-> list[list[tuple]]` (no runtime effect; the Protocol now carries the docstring instead of `...`, which is fine) · clean · 482 passed / 350 passed, 132 deselected / 120 passed, no warnings · 25/25 caught ✅ plus the same 1 equivalent · test DB at 0005, the repo's head; the working tree was not touched |
| 2026-12-01 | 3.6 (scratch, own venv with openai 3.61.0) | `pytest` / `-m "not integration"` / `-m security` · ruff · the ingestion concurrency test 3× | 482 passed / 350 passed, 132 deselected / 120 passed · clean · 3/3. No warnings: the httpx deprecation warning is gone with httpx2 installed |
| 2026-12-01 | 3.6 (scratch) | Mutations, ingestion: unchanged upload embedded anyway · no advisory lock · no re-check under the lock · title ignored · effective date ignored · version always 1 · no heading in the chunk prefix · last chunk of a section dropped · long paragraphs not split · corpus not in date order · extra upload fields allowed. Gateway: vectors not re-sorted · dimensions unchecked · count unchecked · 429 reported as unavailable · provider error chained · one request for everything · dimensions not requested. API and scopes: buyers may upload · repeat answered 201 · outage is a 500 · buyers granted `policies:manage`. Migration (test DB reset after each): RLS on one table only · UPDATE still allowed · DELETE still allowed | 25/25 caught ✅ plus 1 equivalent by design. "Corpus not in date order" survived until a test with oppositely named files was added: `returns-and-refunds-v1.md` happens to sort before `returns-and-refunds.md`. Equivalent: unknown front-matter keys allowed (`extra="forbid"` refuses them anyway). After the runs the test database was downgraded back to 0004, the repo's head |
| 2026-12-01 | 3.5 (repo) | Scratch files copied into the repo (the user asked for it this once) after a diff showed only the 3.5 files differ; `uv sync --dry-run` · ruff · 3.5 tests / unit / security / full · the refresh concurrency test 3× more | no changes (httpx 0.28.1) · clean · 50 / 307 passed, 116 deselected / 113 / 423 passed · 3/3 |
| 2026-12-01 | 3.5 (scratch, on `6c57aea`) | `uv run pytest` / `-m "not integration"` / `-m security` · ruff · the refresh concurrency test 5× | 423 passed / 307 passed, 116 deselected / 113 passed · clean · 5/5 |
| 2026-12-01 | 3.5 (scratch) | Mutations, client: POST instead of GET · one attempt more · no backoff growth · no jitter · Retry-After uncapped · Retry-After ignored · refusals retried · 404 retried · timeout reported as unavailable · tracking number unchecked · another parcel's answer accepted · naive times accepted · description unbounded · events unbounded. Refresh: events not deduplicated · no order lock · carrier asked before the visibility check · status not updated · ETA not updated · `last_event_at` only from the new events · delivered without a scan · one delivered shipment enough · no-shipment order delivered · `delivered_at` = first delivery · order not updated · any order (not only shipped) can be delivered · EXCEPTION means lost | 27/27 caught ✅. Three survived until a test was added: `last_event_at` from new events only (a carrier sending only its status would erase it), "one delivered shipment is enough" (the split case needed a returned parcel *with* a time) and "any order can be delivered" (a re-scan would move `delivered_at`). One mutant was mis-written at first (an unimported name) and redone |
| 2026-12-01 | 3.4 review (queueing and delivery, `6c57aea`) | Typed files vs. scratch · ruff · suites · the 16 service mutations on a copy of the typed tree | Logic identical; the four test and helper files are identical; `services/email.py` lacks its module docstring, the `EmailRequest` docstring, the `replayed` comment and the comment on why a concurrent call waits at the INSERT · clean · 266 passed, 107 deselected / 111 security / 373 passed · 16/16 caught ✅ |
| 2026-12-01 | 3.4 rest (scratch, on `57f8382`) | `uv run pytest` / `-m "not integration"` / `-m security` · ruff | 373 passed / 266 passed, 107 deselected / 111 passed · clean |
| 2026-11-30 | 3.4 (scratch) | `uv run pytest` / `-m "not integration"` / `-m security` · ruff, with 3.4a–c together | 373 passed / 266 passed, 107 deselected / 111 passed · clean |
| 2026-11-30 | 3.4a (scratch, alone on `995874e`) | The same, with only 3.4a | 337 passed / 249 passed, 88 deselected / 104 passed · clean |
| 2026-11-30 | 3.4 (scratch) | Mutations, service: no first lookup · plain INSERT · key reuse unchecked · buyers may email anyone · inactive users allowed · address not normalised · no SKIP LOCKED · due only after `next_attempt_at` · attempts not counted · gives up one attempt late · retried immediately · backoff off by one · no cap · `last_error` kept · `MAX_ATTEMPTS` 6 · extra arguments allowed. Migration (test DB reset after each): no RLS · RLS not forced · DELETE not revoked · index not partial | 20/20 caught ✅. "Index not partial" survived until `test_the_dispatch_index_holds_only_pending_emails` was added: Alembic's drift check does not compare index predicates. Equivalent: no `ORDER BY` (the partial index already returns rows oldest first, but SQL promises no order without it, so it stays) · `to_address` from the request (it equals `recipient.email` by construction) · the application tenant filter dropped from the recipient query or the dispatcher (RLS still filters, as in 2.4) |
| 2026-11-30 | 3.3b (repo) | Scratch files copied into the repo (the user asked for it this once) after a diff showed only the three 3.3b files differ; ruff · execution / eligibility / unit / security / full · the two concurrency tests 5× more | clean · 18 / 12 / 242 passed, 86 deselected / 103 / 328 passed · 10/10 stable |
| 2026-11-30 | 3.3b (scratch, on `16ae500`) | `uv run pytest` / `-m "not integration"` / `-m security` · ruff · the 17 execution mutations from the full run plus one new one: the shared `assess_order` loader reads every order's refunds | 328 passed / 242 passed, 86 deselected / 103 passed · clean · 18/18 caught ✅ |
| 2026-11-30 | 3.3a review | Typed files vs. scratch · ruff · suites · 10 mutations on a copy of the typed tree | Logic identical; the test file is identical; `services/keys.py` lacks its module and `canonical_json` docstrings, `RefundRequest` its docstring, and `CREATE_REFUND`/`amount_minor` their comments · clean · 23 / 242 passed, 68 deselected / 90 security / 310 passed · 10/10 caught ✅ (the nine from the scratch run plus `amount_minor` allowed to be 0) |
| 2026-11-30 | 3.3 (scratch) | `uv run pytest` / `-m "not integration"` / `-m security` · ruff, with 3.3a and 3.3b together | 328 passed / 242 passed, 86 deselected / 103 passed · clean |
| 2026-11-30 | 3.3a (scratch, alone) | The same, with only 3.3a on top of `6980412` | 310 passed / 242 passed, 68 deselected / 90 passed · clean |
| 2026-11-30 | 3.3 (scratch) | Mutations: approval not locked · order not locked · hash not checked · replay looked up before the hash · status not checked · expiry `>` · expiry not checked · no replay lookup · requester activity ignored · approver activity ignored · order read without ownership · no re-check at execution · approval not consumed · no audit row · audit records the wrong action · created as `succeeded` · key ignores the call id · hash of glued strings · keys not sorted · amount not strict · extra fields allowed · remainder check `>=` · currency not checked · reason not checked · eligibility ignored · hash without the tool name | 26/26 caught ✅. Without the approval lock, the same call run twice at once hits the unique key (IntegrityError): no duplicate, but no clean replay either. Without the order lock, two refunds of 2,000.00 on a 2,450.00 order both succeed |
| 2026-11-30 | 3.2 (repo) | Scratch files copied into the repo (the user asked for it this once); `uv run pytest` / `-m "not integration"` / `-m security` · ruff | 287 passed / 219 passed, 68 deselected / 90 passed · clean. Before copying, a diff showed the repo differed from scratch only by the 3.2 changes |
| 2026-11-28 | 3.2 (scratch) | `uv run pytest` / `-m "not integration"` / `-m security` · ruff | 287 passed / 219 passed, 68 deselected / 90 passed · clean |
| 2026-11-28 | 3.2 (scratch) | Mutations: window excludes its last moment · overdue only after 3 days · window 31 days · failed refunds counted · processing not counted · remainder may go negative · remainder judged before state · all shipments must be late · a delivered parcel can be overdue · missing delivery date allowed · refunds of every order · shipments of every order · loader skips ownership · `eligible` always true · route requires `refunds:approve` · lost not special | 16/16 caught ✅. The "window 31 days" mutant survived until the policy-values test was added |
| 2026-11-28 | 3.2 (scratch) | Dev DB `orderops` (seeded 2026-11-25, so dates are three days older), all 8 Alpha orders as meera | 1001, 1003, 1007, 1008 eligible; 1002 `IN_TRANSIT` (ETA passed 1 day ago, under the 3-day grace); 1004 `NOT_SHIPPED`; 1005 `CANCELLED`; 1006 `OUTSIDE_RETURN_WINDOW`; remainders equal totals · ravi → ORD-1001 404 ✅ |
| 2026-11-28 | 3.1 review | User's committed tree (`17f77a7`) vs. scratch · ruff · suites · 12 mutations re-run | Logic identical; comments and docstrings left out, and `OrderPosition`/`OrderPage` sit above `visible_orders` (no effect) · clean · 196 passed, 56 deselected / 86 security / 252 passed · 12/12 caught ✅ |
| 2026-11-28 | 3.1 (scratch) | `uv run pytest` / `-m "not integration"` / `-m security` · ruff | 252 passed / 196 passed, 56 deselected / 86 passed · clean. The 2.5 route-protection test picked up both new routes by itself (+2) |
| 2026-11-28 | 3.1 (scratch) | Mutations: no id tiebreaker · cursor compares `placed_at` only · `<=` instead of `<` · no look-ahead row · cursor taken from the look-ahead row · list without the ownership filter · shipments skip the visibility check · invisible order → empty list · events oldest first · naive cursor accepted · page size uncapped · `buyer_note` in the summary | 12/12 caught ✅ |
| 2026-11-28 | 3.1 (scratch) | Dev DB `orderops`, in-process app (password read from `.env`, never printed) | asha lists ORD-1002, 1001, 1008, 1003 · meera pages 5 + 3, then no cursor · ravi's ORD-1007 shipment `lost` with events EXCEPTION, PICKED_UP · asha → ORD-1007 shipments 404 ✅ |
| 2026-11-28 | 2.5 (applied) | Verified files copied into the repo; the user's partial typing had `from pydantic import json` (an IDE auto-import) where `import json` was meant · ruff · suites | Tagged files gained only the 23 `@pytest.mark.security` lines · clean · 184 passed, 46 deselected / 74 security / 230 passed ✅ |
| 2026-11-28 | 2.5 (scratch) | `uv run pytest` / `-m "not integration"` / `-m security` · ruff | 230 passed / 184 passed, 46 deselected / 74 passed, 156 deselected · clean |
| 2026-11-28 | 2.5 (scratch) | Mutations: `/auth/me` without a token · a new route without a token · a hidden (`include_in_schema=False`) route without a token · a stale `PUBLIC` entry · walking `app.routes` directly · signature not verified | 6/6 caught ✅. With the signature unchecked, the edited token read asha's order (200), so the end-to-end test guards a real attack |
| 2026-11-28 | 2.5 (scratch) | `BYPASS_POWERS` query as three roles (read-only) | app_user (False, 0) · app_owner (False, 16) · superuser (True, 16): the query tells them apart ✅ |
| 2026-11-28 | 2.4 (review) | Typed code vs. scratch · ruff · full suite · mutations · dev DB | `OrderResponse` was missing `delivered_at`, and all 225 tests still passed: Pydantic ignores the unknown keyword in `from_details`. Fix: `test_a_buyer_reads_their_own_order` now pins the exact response key set, `status` and a non-null `delivered_at` (fails on the gap, passes on the fix, also fails if `buyer_note` leaks). 11 mutations: 10 caught, 1 equivalent by design. Dev DB: asha 200 (9 fields), ravi 404, Alpha's meera 200, Beta's meera 404; no tokens or passwords in the logs |
| 2026-11-26 | 2.4 (scratch) | Mutations: no buyer filter · role condition inverted · no application tenant filter · items not filtered by order · scope check removed · default `expire_on_commit` · a 404 message naming the id · 403 instead of 404 · the route requires the wrong scope · items query without its tenant filter | 9/10 caught ✅. The last is equivalent by design: the order is already tenant-checked, and that filter exists for the `(tenant_id, order_id)` index. Also not observable yet: dropping `require_scope` from the route, since both roles hold `orders:read` |
| 2026-11-26 | 2.3 review | User's files vs. the verified code | Logic identical. Comments and docstrings left out (as agreed, only the essential ones are now shown). `verify_password(..., password=password)` is called by keyword, and the test's counting wrapper was renamed to match: consistent |
| 2026-11-26 | 2.3 review | User's tree: ruff · `pytest -m "not integration"` · `pytest` · 14 mutations re-run | clean · 178 passed, 35 deselected · 213 passed · 14/14 caught ✅ |
| 2026-11-26 | 2.3 review | Dev DB `orderops`, in-process app, password read from `.env` (never printed) | alpha asha → 200, buyer, 6 scopes · beta meera → 200, support, 7 scopes · wrong password → 401 UNAUTHORIZED ✅ |
| 2026-11-25 | 2.3 (scratch) | `uv run pytest` / `-m "not integration"` · ruff | 213 passed / 178 passed, 35 deselected · clean (one S105 false positive on `token_type` suppressed inline) |
| 2026-11-25 | 2.3 (scratch) | Mutations: inactive accounts allowed · unknown tenant skips Argon2 · unknown email skips Argon2 · extra body fields allowed · no lower-casing · no rehash · rehash without the compare-and-swap · no `Cache-Control` · email logged on failure · a distinct message for an unknown tenant · token error reason sent to the client · token logged · `WWW-Authenticate` dropped · no password length cap | 14/14 caught ✅ |
| 2026-11-25 | 2.2 review | User's files vs. scratch | Code identical. `app/auth.py`, `app/config.py` and `.env.example` were typed without most of their comments and docstrings; `test_config.py` has the new tests in a different position (no effect) |
| 2026-11-25 | 2.2 review | User's tree: ruff · `pytest -m "not integration"` · `pytest` · 14 mutations re-run · `.env` checked by key and length only | clean · 168 passed, 24 deselected · 192 passed · 14/14 caught ✅ · `JWT_SECRET` present once, 64 characters |
| 2026-11-25 | 2.2 (scratch) | `uv run pytest` / `-m "not integration"` · ruff | 192 passed / 168 passed, 24 deselected · clean |
| 2026-11-25 | 2.2 (scratch) | Mutations: also accept HS512 · audience not verified · `exp` not required · signature not verified · no scope-vs-role check · unknown user returns early · verify on the event loop · hash on the event loop · `return True` for an unknown user · only `VerificationError` caught · buyers may approve · constant `jti` · `JWT_SECRET` without a minimum length · an extra `email` claim | 14/14 caught ✅ |
| 2026-11-25 | 2.1 review | User's files vs. scratch | Migration, support, seed and RLS tests identical. Nits: the migration file is named `003_` (not `0003_`), `db/session.py` has no comments or docstrings, and the snapshot comment in `test_migrations.py` still mentions only GRANTs |
| 2026-11-25 | 2.1 review | User's tree: ruff · `pytest -m "not integration"` · `pytest` · 8 mutations re-run | clean · 138 passed, 24 deselected · 162 passed · 8/8 caught ✅ |
| 2026-11-25 | 2.1 review | Dev DB `orderops` as app_user after `alembic upgrade head` | Without a tenant: orders 0, users 0, tenants 2 (directory, no RLS). With each tenant: 8 orders, one distinct tenant_id ✅ |
| 2026-11-25 | 2.1 (scratch) | Migration 0003 alone, before fixing the tests | 2 seed tests failed (unscoped queries see 0 rows), and `test_passwords_are_stored_as_argon2id_hashes` passed **vacuously** over 0 rows. Fixed with tenant-scoped queries plus a row-count assertion |
| 2026-11-25 | 2.1 (scratch) | `uv run pytest` / `-m "not integration"` · ruff | 162 passed / 138 passed, 24 deselected · clean |
| 2026-11-25 | 2.1 (scratch) | Mutations: no NULLIF · no FORCE · WITH CHECK (true) · a table left out · session-level `set_config(..., false)` · no transaction in `tenant_session` · downgrade forgets NO FORCE · downgrade forgets DROP POLICY | 8/8 caught ✅ |
| 2026-11-25 | 1.7 review | User's files vs. scratch | `db/seed.py` and both test files identical; `.env.example` lacks the two comment lines above `SEED_USER_PASSWORD` |
| 2026-11-25 | 1.7 review | `uv run pytest` / `-m "not integration"` · ruff | 153 passed / 138 passed, 15 deselected · clean |
| 2026-11-25 | 1.7 review | The 8 seed mutations on a copy of the user's tree | 8/8 caught; restored tree 12 passed ✅ |
| 2026-11-25 | 1.7 review | Dev database as `app_user` | Counts 2/8/16/18/12/20; 8 distinct argon2id hashes; asha@example.com in 2 tenants; ORD-1003 overdue; every order total = sum of its items ✅ |
| 2026-11-25 | 1.7 (scratch) | `uv run pytest` / `-m "not integration"` · ruff | 153 passed / 138 passed, 15 deselected · clean |
| 2026-11-25 | 1.7 (scratch) | Mutations: bare ON CONFLICT DO NOTHING · one hash for all users · prod guard removed · random ids · an order owned by support · delivered without delivered_at · last_event_at from the first event · per-tenant email domains | 8/8 caught ✅ |
| 2026-11-25 | 1.7 (scratch) | `main()` against orderops_test; `ENV=prod python -m db.seed`; missing or short `SEED_USER_PASSWORD` | Re-run inserts 0 rows · exits 1 with `Refusing to seed: ENV=prod` before connecting · ValidationError without echoing the value |
| 2026-11-22 | 1.6 review | User's files vs. scratch | env.py, tests, support and 0001 (apart from date and banner) identical. Nits: MigrationSettings docstring removed, validator renamed `_required_asyncpg_driver`, 0002 Create Date holds placeholder text, no newline at the end of script.py.mako |
| 2026-11-22 | 1.6 review | `uv run pytest` / `-m "not integration"` · ruff | 141 passed / 131 passed, 10 deselected · clean |
| 2026-11-22 | 1.6 review | The 8 mutations on a copy of the user's tree | 8/8 caught; restored tree 8 passed ✅ |
| 2026-11-22 | 1.6 review | Dev database as `app_user` | `alembic current` = 0002 (head); 16 tables (15 + alembic_version); audit tables S/I only; alembic_version none ✅ |
| 2026-11-22 | 1.6 (scratch) | `uv run pytest` / `-m "not integration"` · ruff | 141 passed / 131 passed, 10 deselected · clean |
| 2026-11-22 | 1.6 (scratch) | Migrated schema vs. 1.5b `create_all` | Constraint and index names identical (only `alembic_version_pkc` added) |
| 2026-11-22 | 1.6 (scratch) | Mutations: column added to a model only · embedding dimension changed in the model · server default changed in the model · `drop_table` missing from a downgrade · audit REVOKE removed · REVOKE ALL instead of UPDATE, DELETE · audit GRANT missing from a downgrade · alembic_version GRANT missing from a downgrade | 8/8 caught. The last two were missed at first: the stairway test now compares schema+privilege snapshots and starts from a fresh version table ✅ |
| 2026-11-22 | 1.6 (scratch) | Migration connection | current_user=app_owner, lock_timeout=5s, application_name=order-ops-migrations |
| 2026-11-22 | 1.5b review | Typed models: `create_all` on orderops_test | **Failed** before the fix: `fk_messages_tenant_id_run_id_agent_runs cannot be implemented` (`messages.run_id` typed TEXT, NOT NULL; `content` missing). All 112 unit tests still passed |
| 2026-11-22 | 1.5b review | New test `test_foreign_key_column_types_match` | Fails on the buggy models (`messages.run_id is TEXT, references UUID`), passes 15/15 on the correct ones ✅ |
| 2026-11-22 | 1.5b review (after fix) | `uv run pytest` · ruff · real Postgres | 129 passed · clean · `create_all` OK, happy path OK, 18/18 rejected, 0 tables remain |
| 2026-11-22 | 1.5b (scratch) | Unit suite | 112 passed, 2 deselected; ruff clean (one S105 false positive suppressed inline) |
| 2026-11-22 | 1.5b (scratch) | Real Postgres (orderops_test as app_owner, rolled back) | 15 tables plus an HNSW index. Happy path conversation → run → steps → approval (approved → consumed) → refund → completed succeeds. output_items JSONB round-trips identically. clock_timestamp gives distinct times within one transaction. Cosine search returns the nearest memory. 18/18 violations rejected (no approval, double refund, duplicate approval, self-approval, decision fields, consumed_at, expiry, cross-tenant run, missing or extra stop_reason, partial lease, cross-tenant principal, step shape ×2, duplicate call_id, duplicate seq, memory length, vector dimension). 0 tables remain |
| 2026-11-22 | 1.5a review | Unit / full suite (user's files) | 57 passed, 2 deselected / 59 passed; ruff clean |
| 2026-11-22 | 1.5a review | 11 constraint checks on the user's models (orderops_test, rolled back) | 11/11 rejected by the named constraint; enum stored as its value (`'delivered'`); 0 tables remain |
| 2026-11-22 | 1.5a review | Mutation: single-column `shipments.order_id` FK | Caught: `fk_shipments_order_id_orders on shipments omits tenant_id` ✅ |
| 2026-11-22 | 1.3 | `uv run pytest` | 16 passed (11 new in test_app.py), 1 warning (`httpx2` deprecation) |
| 2026-11-22 | 1.3 review | Mutation check: remove `add_logger_name` | The new `logger` assertion fails with `KeyError: 'logger'`, so the test now guards against that regression ✅ |
| 2026-11-22 | 1.1 (after fixes) | `uv run pytest` · `ruff check` · `ruff format --check` | 5 passed · clean (line length 100, rules E/F/I/B/UP/S/ASYNC) · clean |

## Known bugs / issues

None open. Step 1.5b review findings fixed on 2026-11-22 (by request, "fix it for this time"): `Message.content` restored, `Message.run_id` is `UUID | None` (it was TEXT and NOT NULL, so the FK could not be created), `Converstaion` renamed to `Conversation`, the S105 `noqa` restored, and the stale Refund docstring updated. The FK type-match test closes the gap that let this pass 112 unit tests. Step 1.4 review findings fixed on 2026-11-22: `db_connect_timeout_seconds` is `gt=0` again, with the regression test `test_zero_timeouts_are_rejected` (mutation-checked), and the event name is now `shutdown_completed`.

**Environment notes:**
- A separate local Postgres is listening on `127.0.0.1:5432` and `[::1]:5432`. The project's Postgres is therefore exposed on **5433**, and every URL uses `127.0.0.1` rather than `localhost`.

**Lesson recorded:** when a config file is partly replaced, other sections can vanish without warning. ruff with no config still reported "All checks passed" while checking almost nothing. Run `uv run pytest && uv run ruff check . && uv run ruff format --check .` and `git show --stat HEAD` around every commit.

## Pending tasks

- [x] Docker Desktop 4.99 running (engine 29.9.3, Compose v5.7.0, arm64). Rosetta 2 installed for amd64 images. CLI is in `~/.docker/bin`, which is on PATH via `~/.zprofile` (2026-11-22).
- [x] Commit `docs/` (commit 8359c22).

- [x] The test-client dependency: settled in Step 3.6. `openai` 3.61 depends on `httpx2` (vetted, see the decision log), so TestClient uses it and the warning is gone. Optional later: move the carrier client from `httpx` to `httpx2` so that only one HTTP library is in use.

- [ ] Optional (from the 1.6 review, still open): restore the `MigrationSettings` docstring, rename `_required_asyncpg_driver` to `_require_asyncpg_driver`, replace the 0002 `Create Date` placeholder with `2026-11-22`, and restore the two `.env.example` comments for `SEED_USER_PASSWORD`.
- [ ] Optional: use `SHA256_HEX` in the Refund idempotency CHECK (the regex is currently duplicated), and restore the 1.5b "why" comments, especially the `clock_timestamp()` one on `Message.created_at`.
- [ ] Optional (from the 3.1 review): the comments in `services/orders.py` (the `id` tiebreaker and the look-ahead row) and `services/shipments.py` (one events query; events newest first), and the docstrings on `InvalidRequestError` and `Money`.
- [ ] Optional (from the 2.4 review): the comments in `services/orders.py` (above all the fail-closed role rule and the index-only items tenant filter), the docstrings and comments in `app/orders_api.py`, and the `require_scope` docstring.
- [ ] Optional (from the 2.1 review, committed without them): restore the module docstring, the `set_config` comment, the `expire_on_commit` comment and the `tenant_session` docstring in `db/session.py`; update the `SNAPSHOT_QUERIES` comment in `tests/integration/test_migrations.py` to mention row-level security.
- [ ] `is_active` is checked only at login; a deactivated user's token works until it expires (≤ 15 min, ADR-0004). Step 3.3 re-checks requester and approver when a refund is executed. Still to do: the refund request (the `create_refund` gate, 3.9) and the approval decision (Phase 4/7).
- [ ] Nothing moves a refund from `processing` to `succeeded` or `failed`: there is no payment provider. Decide whether a mock provider (like the 3.5 carrier) is worth adding, and in which phase.
- [ ] Expired approvals are refused at execution but stay `approved` in the table: the expiry sweeper (OD-2, Phase 4) marks them `expired` and writes the audit row.
- [x] `Money` moved to `app/schemas.py` in Step 3.1 (the order list became its second user).
- [ ] Optional: `tests/integration/test_rls.py` and `test_auth_api.py` could use `seed_test_database()` instead of their own seeding fixtures.
- [ ] `/docs`, `/redoc` and `/openapi.json` are public in every environment (listed in `PUBLIC` on purpose). Decide whether to switch them off outside dev (production hardening, Phase 9).
- [ ] Dropping only a route's scope (keeping the token check) is not observable yet: every role holds `orders:read`. The first endpoint some role may not call (refund approval, Phase 3 or 7) makes it testable.
- [ ] A `returned` shipment has no eligibility rule of its own: it counts as not delivered only once overdue, otherwise `IN_TRANSIT`. Since 3.5 the carrier's `RETURNED` maps to it, and a returned parcel keeps an order from becoming delivered. Decide the refund rule (likely: refundable as not delivered).
- [ ] Nothing calls `refresh_shipments` yet: the `get_shipments` tool (3.9) or the worker decides when to refresh. A `CARRIER_BASE_URL` setting and an `httpx.AsyncClient` created and closed in the app's lifespan come with that wiring.
- [ ] Loading the corpus into the dev database needs real embeddings (the user's API key, a fraction of a cent). A small command, or `POST /admin/policies` per file, comes with Step 3.7, when retrieval can use it. The user runs it, never the assistant.
- [ ] The gateway records no token usage or cost yet: that arrives with the Responses API calls (Phase 4).
- [ ] A runnable mock carrier for the demo (`uvicorn` on its own port) needs records whose times match the seeded events, or a refresh would store the seed's history a second time with new times. Decide with the demo (Phase 4/5).
- [ ] Optional: a CHECK `(status = 'delivered') = (delivered_at IS NOT NULL)` on `orders` would make `DELIVERY_DATE_UNKNOWN` impossible instead of merely handled.
- [ ] Login has no rate limit yet: Argon2's cost is the only brake on password guessing. Add per-account and per-IP limits with the shared Redis token buckets (worker phase).
- [ ] Optional (from the 2.2 review): the security comments in `app/auth.py` (pinned algorithm, dummy hash, worker thread, scope cap, fail-closed `except`), the `jwt_secret` comment in `app/config.py`, and the `openssl rand -hex 32` hint above `JWT_SECRET` in `.env.example`.
- [ ] Optional (from the 3.3a review): the `services/keys.py` module docstring (why the keys must never drift) and the `canonical_json` docstring; the `RefundRequest` docstring; the comments on `CREATE_REFUND` and on `amount_minor` (why strict).
- [ ] The dispatcher only runs per tenant: the cross-tenant claim (which tenants have due email) waits for OD-2's `SECURITY DEFINER` function, and the loop that calls `deliver_next` belongs to the worker (Phase 4). A real (or logging) `Mailer` for dev is part of that.
- [ ] Backoff has no jitter yet: many emails failing together retry together. Add jitter with the worker hardening (Phase 9).
- [ ] Optional (from the 3.4 table review): the `EmailOutbox` docstring and the `outbox` section rule in `db/models.py`, the comments on `EmailStatus.FAILED` and `EmailTemplate.MESSAGE`, and the "copied from 0003, not imported" comment above `SAME_TENANT` in migration 0004.
- [ ] Optional (from the 3.4 queueing review): in `services/email.py`, the module docstring (at-least-once plus provider dedupe), the `EmailRequest` docstring, the `replayed` comment, and above all the comment above the INSERT explaining why a concurrent call waits there and then reads the first call's row.
- [ ] Optional: restore the four "why" comments in errors.py and middleware.py (validation input omission, no Exception handler, untrusted request id, not BaseHTTPMiddleware). Recommended in the review but not restored.

## Next implementation step

Step 3.6: re-reviewed and green. The user fixes the one remaining line (`OpenAIEmbedder.embed` → `-> list[list[float]]`) and commits. Then Step 3.7 (hybrid retrieval).
