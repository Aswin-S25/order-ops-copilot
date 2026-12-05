# API Specification (draft)

**Status:** Phase 0 draft. The exact request and response models are defined with Pydantic in the phase that implements each endpoint, and FastAPI's OpenAPI output at `/docs` becomes the source of truth.

## Conventions

- **Auth:** `Authorization: Bearer <JWT>` on every endpoint except `/auth/login`, `/health/*` and the static page.
- **Errors:** every error uses one envelope: `{"error": {"code": "NOT_FOUND", "message": "...", "request_id": "..."}}`.
- **Not found vs. forbidden:** a resource the caller may not see returns `404`, never `403`. `403` is reserved for "you may see it but not do this", for example a buyer calling an approve endpoint.
- **Idempotency:** `POST /conversations/{id}/messages` accepts an `Idempotency-Key` header (1–128 visible ASCII characters, no spaces). Keys belong to the user who sends them. A repeated key with the same message in the same conversation returns the original run with `Idempotent-Replayed: true` and queues nothing; the same key with a different message or conversation is `409 IDEMPOTENCY_KEY_REUSED`.
- **Money:** `{"amount_minor": 499900, "currency": "INR"}`. Amounts are never floats.

## Endpoints

| Method | Path | Who | Phase | Notes |
|---|---|---|---|---|
| GET | `/health/live` | public | 1 | The process is up |
| GET | `/health/ready` | public | 1 | Postgres and Redis are reachable |
| POST | `/auth/login` | public | 2 | `{tenant_slug, email, password}` → `{access_token, token_type: "bearer", expires_in}` (OD-1). Slug and email are trimmed and lower-cased; unknown fields are rejected (422). Every failure is the same `401 UNAUTHORIZED` "Invalid credentials." Response carries `Cache-Control: no-store` |
| GET | `/auth/me` | any | 2 | The current `AuthContext`: `{user_id, tenant_id, role, scopes}`, read from the token only. A missing, malformed, expired or foreign token is `401 UNAUTHORIZED` "Not authenticated." with `WWW-Authenticate: Bearer` |
| GET | `/orders` | buyer (own), support (tenant) | 3 | Scope `orders:read`. `?limit=1..50` (default 20) `&cursor=…` → `{orders: [{id, order_number, buyer_id, seller_name, status, total: Money, placed_at, delivered_at}], next_cursor}`, newest first. `next_cursor` is opaque and `null` on the last page; a malformed cursor is `422 VALIDATION_ERROR` "Invalid cursor." |
| GET | `/orders/{id}` | same | 2 | Scope `orders:read`. `{id, order_number, buyer_id, seller_name, status, total: Money, placed_at, delivered_at, items: [{sku, name, quantity, unit_price: Money}]}`. Another buyer's order, another tenant's order and an unknown id all return the same `404 NOT_FOUND` "Order not found." |
| GET | `/orders/{id}/shipments` | same | 3 | Scope `shipments:read`. `{order_id, shipments: [{carrier, tracking_number, status, eta, last_event_at, events: [{occurred_at, status, location, description}]}]}`, shipments and events newest first. An order with no shipment yet returns an empty list; an order the caller may not see is `404 NOT_FOUND` "Order not found." Event `description` is carrier-written, untrusted text |
| GET | `/orders/{id}/refund-eligibility` | same | 3 | Scope `refunds:eligibility`. `{order_id, eligible, reason, refund_reasons[], refundable_remainder: Money}`. `reason` is `null` when eligible, otherwise one of `CANCELLED`, `NOT_SHIPPED`, `IN_TRANSIT`, `OUTSIDE_RETURN_WINDOW`, `DELIVERY_DATE_UNKNOWN`, `FULLY_REFUNDED`. `refund_reasons` lists what a refund may cite (`not_delivered`, or `damaged`/`wrong_item`/`other` after delivery) and is empty when not eligible. The remainder is the total minus processing and succeeded refunds, never negative. Same `404` rule as the other order endpoints |
| POST | `/conversations` | any (`conversations:use`) | 4 | No body. `201 {id, created_at}` |
| GET | `/conversations/{id}/messages` | owner | 4 | `{conversation_id, messages: [{id, role, content, run_id, created_at}]}`, oldest first; `role` is `user`, `assistant` or `notice`. Support staff are not owners: someone else's conversation, another tenant's and an unknown id are all `404 NOT_FOUND` "Conversation not found." |
| POST | `/conversations/{id}/messages` | owner | 4 | Body `{content}` (trimmed, 1–4,000 characters; unknown fields are 422). Stores the message and a `queued` run (route `agent` until Phase 5; model, config version and a 2-minute deadline pinned), then queues the job → `202 {run_id}` (OD-3). Optional `Idempotency-Key` (see Conventions). If the queue is down the run is still stored and accepted; the reconciler queues it later (Step 4.6). Same `404` rule as reading the messages |
| GET | `/runs/{id}` | owner, support | 4 | `{id, conversation_id, status, route, stop_reason, error_code, model, usage: {iterations, tokens_in, tokens_out, cost_usd_micros}, created_at, started_at, finished_at, deadline_at}`. `cost_usd_micros` is `null` once a model with no known price answered. Support sees every run in their tenant; anyone else's or an unknown id is `404 NOT_FOUND` "Run not found." |
| GET | `/runs/{id}/events` | owner, support | 4 | **SSE**, supports `Last-Event-ID` replay |
| POST | `/runs/{id}/cancel` | owner, support | 9 | Cooperative cancellation |
| GET | `/approvals?status=pending` | support | 7 | The inbox |
| GET | `/approvals/{id}` | support, requester | 7 | Includes the args and hash |
| POST | `/approvals/{id}/approve` | support (≠ requester) | 7 | `{reason?}` |
| POST | `/approvals/{id}/reject` | support (≠ requester) | 7 | `{reason}` |
| GET | `/memories` | owner | 6 | Users can see what the agent remembers |
| DELETE | `/memories/{id}` | owner | 6 | |
| POST | `/admin/policies` | support (`policies:manage`) | 3 | Body `{slug, title, effective_from, content}` (slug `^[a-z0-9][a-z0-9-]{2,62}$`, an aware datetime, content up to 50,000 characters; unknown fields are 422). `201 {document_id, slug, version, chunks, created: true}` for a new version; `200` with `created: false, chunks: 0` when a stored version of any age already has the same content, title and effective date (no embedding call; since Step 3.7). `503 UPSTREAM_UNAVAILABLE` when embeddings fail; nothing is written. Versions are never edited: a change is the next version |
| GET | `/` | public | 4+ | The static demo page (no build step) |

## SSE events

The stream is `GET /runs/{id}/events`. Each event's `id` is its Redis Stream entry id, which is what makes `Last-Event-ID` resumption work.

```
id: 1732190000000-0
event: tool.completed
data: {"run_id":"...","seq":4,"tool":"get_shipment","ok":true,"latency_ms":212}
```

| Event | When |
|---|---|
| `run.started` | The worker claimed the run. This is what time to first event measures. |
| `route.selected` | `fast` or `agent` |
| `llm.started` / `llm.completed` | Around each model call (with usage) |
| `tool.started` / `tool.completed` | Around each tool call (args are redacted where sensitive) |
| `approval.required` | The run is paused (includes `approval_id`) |
| `approval.resolved` | Approved, rejected or expired |
| `message.delta` | Streamed final-answer text |
| `run.completed` | Includes `stop_reason` and usage |
| `run.failed` | Includes an error code |
