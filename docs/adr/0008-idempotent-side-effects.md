# ADR-0008: Idempotent side effects through unique keys and an outbox

- **Status:** Accepted, 2026-11-21

## Context
Retries, at-least-once job delivery, worker crashes and resumes all re-execute code. The target is zero duplicate side effects.

## Decision
- Every side-effecting tool derives `idempotency_key = sha256(run_id ‖ call_id)` and writes under a `UNIQUE(tenant_id, idempotency_key)` constraint.
  - *Implemented (2026-11-30, `services/keys.py`):* `sha256(canonical_json([str(run_id), call_id]))`. Refund execution looks the key up under the approval lock and returns the existing refund; the constraint is the backstop.
- On conflict, it returns the existing result.
- The side-effect row and the step result commit in one transaction.
  - *Implemented differently (2026-12-04, Step 4.3):* the tools commit their own transactions and the ledger stores the `tool_call` step just after. A crash between the two runs the call again on resume, and the key above returns the existing row (tested with `send_email`). Phase 7's approved refund may still join the two.
- Email goes through a transactional outbox (`email_outbox`). A dispatcher delivers with retries, and dedupe uses the same key.
- Before executing a write, the executor checks the step ledger.
- Writes are never retried blindly. Only reads and model calls are retried automatically.

## Consequences
- Exactly-once *effects* on top of at-least-once *delivery*.
- Mock external services must also honour idempotency keys, like real payment providers do.
