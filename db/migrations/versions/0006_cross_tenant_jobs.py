"""cross-tenant jobs

The reconciler and the email dispatcher must find work in every tenant, but the runtime
role sees one tenant at a time (0003). OD-2: two SECURITY DEFINER functions, owned by
app_owner, return only (id, tenant_id) for each work item; the work itself then runs in an
ordinary tenant-scoped transaction. No role gets BYPASSRLS.

FORCE ROW LEVEL SECURITY applies to the owner too, so the functions would see no rows. Each
of the two tables gets a SELECT-only policy for app_owner: the role that owns the functions
(and already owns the tables, so it could switch RLS off anyway). app_user is unaffected.

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-05
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# search_path = '': every name inside is schema-qualified, so a caller cannot slip in an
# object of the same name (pg_catalog, where now() lives, is always searched first).
RUNS_TO_REQUEUE = """
CREATE FUNCTION public.runs_to_requeue(stale_after interval, max_rows integer)
RETURNS TABLE (id uuid, tenant_id uuid)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ''
AS $$
    SELECT r.id, r.tenant_id
    FROM public.agent_runs AS r
    WHERE r.updated_at < now() - stale_after
      AND (
        r.status = 'queued'
        OR (r.status = 'running' AND r.lease_expires_at < now() - stale_after)
      )
    ORDER BY r.updated_at
    LIMIT least(max_rows, 1000)
$$
"""

EMAILS_DUE = """
CREATE FUNCTION public.emails_due(max_rows integer)
RETURNS TABLE (id uuid, tenant_id uuid)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ''
AS $$
    SELECT e.id, e.tenant_id
    FROM public.email_outbox AS e
    WHERE e.status = 'pending' AND e.next_attempt_at <= now()
    ORDER BY e.next_attempt_at
    LIMIT least(max_rows, 1000)
$$
"""

FUNCTIONS = ("runs_to_requeue(interval, integer)", "emails_due(integer)")
TABLES = ("agent_runs", "email_outbox")


def upgrade() -> None:
    for table in TABLES:
        op.execute(
            f"CREATE POLICY cross_tenant_jobs ON {table} FOR SELECT TO app_owner USING (true)"
        )
    op.execute(RUNS_TO_REQUEUE)
    op.execute(EMAILS_DUE)
    for function in FUNCTIONS:
        # Functions are executable by PUBLIC by default: only the runtime role may call these.
        op.execute(f"REVOKE ALL ON FUNCTION public.{function} FROM PUBLIC")
        op.execute(f"GRANT EXECUTE ON FUNCTION public.{function} TO app_user")


def downgrade() -> None:
    for function in reversed(FUNCTIONS):
        op.execute(f"DROP FUNCTION public.{function}")
    for table in reversed(TABLES):
        op.execute(f"DROP POLICY cross_tenant_jobs ON {table}")
