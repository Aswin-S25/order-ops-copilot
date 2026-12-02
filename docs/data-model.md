# Data Model

**Status:** Phase 0 draft. The tables are built in Phase 1, RLS policies are added in Phase 2, and tables are refined in later phases as noted.
**Conventions:** UUID primary keys, `timestamptz` everywhere, money as `amount_minor BIGINT` + `currency CHAR(3)`. Every tenant-owned table has `tenant_id UUID NOT NULL REFERENCES tenants(id)` and the RLS policy described in [architecture.md §8](architecture.md#8-tenant-isolation-application-filtering-plus-rls).

## ER overview

```
tenants 1──* users (role: buyer|support)
tenants 1──* orders *──1 users (buyer)
               orders 1──* order_items
               orders 1──* shipments 1──* shipment_events
               orders 1──* refunds ──1 approvals            (refunds.approval_id UNIQUE)
                                   └──► agent_runs           (created_by_run_id)

users 1──* conversations 1──* messages
           conversations 1──* agent_runs 1──* agent_steps
                              agent_runs 1──* approvals ──1 agent_steps (the paused call)
                                              approvals 1──* approval_audit
users 1──* memories                    (embedding, source_run_id → agent_runs)
tenants 1──* policy_documents 1──* policy_chunks (embedding + tsvector)
tenants 1──* email_outbox              (idempotency_key, run_id → agent_runs)
tenants 1──* audit_log                 (append-only, general)
```

`tenants` is the only table **without** RLS. It's a directory used to resolve a tenant slug to an id at login (OD-1).

## Tables

### Identity and tenancy (Phase 1)

| Table | Columns | Constraints and indexes |
|---|---|---|
| `tenants` | id, slug, name, created_at | `UNIQUE(slug)` |
| `users` | id, tenant_id, email, password_hash, role, display_name, is_active, created_at | `UNIQUE(tenant_id, lower(email))`; `CHECK(role IN ('buyer','support'))` |

### Commerce (Phase 1)

| Table | Columns | Constraints and indexes |
|---|---|---|
| `orders` | id, tenant_id, order_number, buyer_id, seller_name, status, currency, total_minor, buyer_note *(untrusted)*, placed_at, delivered_at | `UNIQUE(tenant_id, order_number)`; `UNIQUE(id, currency)` (target of the composite FK); `INDEX(tenant_id, buyer_id, placed_at DESC)`; `CHECK(total_minor >= 0)` |
| `order_items` | id, tenant_id, order_id, sku, name, qty, unit_price_minor, currency | `CHECK(qty > 0)`, `CHECK(unit_price_minor >= 0)` |
| `shipments` | id, tenant_id, order_id, carrier, tracking_number, status, eta, last_event_at | `INDEX(order_id)` |
| `shipment_events` | id, tenant_id, shipment_id, occurred_at, status, location, description *(untrusted, carrier-supplied)* | `INDEX(shipment_id, occurred_at DESC)` |
| `refunds` | id, tenant_id, order_id, amount_minor, currency, reason, status, idempotency_key, requested_by, **approval_id (NOT NULL)**, **created_by_run_id (NOT NULL)**, provider_ref, created_at, updated_at | `CHECK(amount_minor > 0)`; `UNIQUE(tenant_id, idempotency_key)`; `UNIQUE(tenant_id, approval_id)`; `FK(tenant_id, order_id, currency) → orders(tenant_id, id, currency)`; idempotency key must be sha256 hex. The database refuses any refund without an approval. |

### Conversations and agent runs (Phase 1, Step 1.5b)

| Table | Columns | Constraints and indexes |
|---|---|---|
| `conversations` | id, tenant_id, user_id, title, created_at, updated_at (summary columns are deferred to Phase 6) | `INDEX(tenant_id, user_id, updated_at)` |
| `messages` | id, tenant_id, conversation_id, role, content, run_id, created_at (**`clock_timestamp()`**, so messages written in one transaction still order correctly) | `INDEX(tenant_id, conversation_id, created_at)`; role CHECK |
| `agent_runs` | id, tenant_id, conversation_id, principal_user_id, route, status, stop_reason, error_code, config_version, model, client_request_key, iteration, tokens_in, tokens_out, **cost_usd_micros**, deadline_at, lease_owner, lease_expires_at, checkpoint (JSONB), checkpoint_seq, started_at, finished_at, created_at, updated_at | status CHECK; `UNIQUE(tenant_id, principal_user_id, client_request_key)`; `INDEX(status, lease_expires_at)`; **`CHECK((status is terminal) = (stop_reason IS NOT NULL))`**; lease_owner and lease_expires_at must be set together; counters ≥ 0 |
| `agent_steps` | id, tenant_id, run_id, seq, kind, status, call_id, tool_name, args (JSONB), args_hash, result (JSONB), idempotency_key, output_items (JSONB, llm_call only, verbatim), usage (JSONB), error_code, latency_ms, started_at, finished_at, created_at | `UNIQUE(run_id, seq)`; `UNIQUE(run_id, call_id)` (NULLs are distinct); `UNIQUE(tenant_id, idempotency_key)`; **`CHECK` that the fields match the kind** (tool steps have call_id, tool_name and args; LLM steps have none of them); seq ≥ 1; hash formats |

**Stop reasons:** `final_answer`, `max_iterations`, `token_budget`, `cost_budget`, `deadline`, `duplicate_calls`, `cancelled`, `error`.

### Approvals and audit (schema in Phase 1, Step 1.5b; behaviour in Phase 7)

| Table | Columns | Constraints and indexes |
|---|---|---|
| `approvals` | id, tenant_id, run_id, step_id, call_id, tool_name, args (JSONB), args_hash, status, requested_by, decided_by, decided_at, decision_reason, expires_at, consumed_at, created_at | `UNIQUE(run_id, call_id)`; **maker-checker CHECK**; decided_by and decided_at are set exactly when status ∈ {approved, rejected, consumed}; consumed_at is set exactly when status = consumed; `expires_at > created_at`; `INDEX(tenant_id, status, created_at)`. OD-5's partial unique index (one pending refund approval per order) is deferred to Phase 7. |
| `approval_audit` | id, tenant_id, approval_id, actor_id (NULL means the system), action, details (JSONB), created_at | Append-only. Step 1.6 revokes `UPDATE` and `DELETE` from the runtime role. |
| `audit_log` | id, tenant_id, actor_id, action, target_type, target_id, details (JSONB), created_at | Append-only |

### Memory (Phase 1, Step 1.5b), RAG and outbox (Phase 3)

| Table | Columns | Constraints and indexes |
|---|---|---|
| `memories` | id, tenant_id, user_id, kind, content, embedding vector(1536), source_run_id, superseded_by, created_at | HNSW (`vector_cosine_ops`) on `embedding`; `INDEX(tenant_id, user_id)`; `CHECK(char_length(content) BETWEEN 1 AND 1000)` (limits how much a poisoned memory can carry) |
| `policy_documents` | id, tenant_id, slug, title, version, effective_from, content_sha256, created_at | Migration 0005 (Step 3.6). `UNIQUE(tenant_id, slug, version)`; `UNIQUE(tenant_id, id)` (FK target); slug format; `version >= 1`; sha256 format; RLS; **no UPDATE or DELETE for `app_user`** (a change is a new version) |
| `policy_chunks` | id, tenant_id, document_id, ordinal, content, embedding vector(1536), tsv (`GENERATED ALWAYS AS (to_tsvector('english', content)) STORED`) | Migration 0005. HNSW (`vector_cosine_ops`) on `embedding`; GIN on `tsv`; `UNIQUE(document_id, ordinal)`; `FK(tenant_id, document_id) → policy_documents ON DELETE CASCADE`; `char_length(content) BETWEEN 1 AND 2000`; RLS; no UPDATE or DELETE for `app_user` |
| `email_outbox` | id, tenant_id, idempotency_key, run_id, **recipient_id**, to_address, template, payload (JSONB), status (pending, sent, failed), attempts, next_attempt_at, last_error, sent_at, created_at | Migration 0004 (Step 3.4). `UNIQUE(tenant_id, idempotency_key)`; `FK(tenant_id, recipient_id) → users` (only users of the same tenant can receive email); `FK(tenant_id, run_id) → agent_runs`; partial `INDEX(tenant_id, next_attempt_at) WHERE status = 'pending'`; `CHECK(attempts >= 0)`; `sent_at` set exactly when sent; RLS; no DELETE for `app_user`. The cross-tenant `(status, next_attempt_at)` index arrives with OD-2's dispatcher claim (Phase 4). |

## Checkpoint vs. messages vs. steps

| | `messages` | `agent_steps` | `agent_runs.checkpoint` |
|---|---|---|---|
| What | The transcript a human reads | An append-only ledger of every model call and tool call | A snapshot of the loop's machine state |
| Used for | UI, history, summarisation | Audit, evals, idempotency ("did this call already run?") | Resuming a run exactly where it stopped |
| Content | Plain text | Verbatim output items, args, results, usage | The input item list, iteration, budget spent, pending call ids |
