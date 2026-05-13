"""
Migration 019 — compound indexes for performance.

Common query patterns that benefit from compound indexes:
  - Dashboard "bookings this month" → bookings(tenant_id, created_at DESC)
  - Scheduler conflict lookup       → bookings(tenant_id, start_iso_utc)
  - Reservation expiry sweeper      → reservations(tenant_id, start_iso_utc)
  - Reservation expiry by status    → reservations(status, expires_at)

All created with IF NOT EXISTS to be idempotent; the worker uses CONCURRENTLY
where possible to avoid blocking writes on production. Downgrade drops them.

References:
- https://www.postgresql.org/docs/16/indexes-multicolumn.html
- https://www.postgresql.org/docs/16/sql-createindex.html
"""

from alembic import op

revision = "019_compound_indexes"
down_revision = "018_admin_tasks"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # NOTE: CONCURRENTLY cannot run inside a transaction. Alembic wraps each
    # migration in a transaction by default — we close it explicitly before
    # creating indexes concurrently, and reopen on the way out.
    op.execute("COMMIT")

    op.execute(
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS "
        "ix_bookings_tenant_created_at "
        "ON bookings (tenant_id, created_at DESC)"
    )
    op.execute(
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS "
        "ix_bookings_tenant_start "
        "ON bookings (tenant_id, start_iso_utc)"
    )
    op.execute(
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS "
        "ix_reservations_tenant_start "
        "ON reservations (tenant_id, start_iso_utc)"
    )
    op.execute(
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS "
        "ix_reservations_status_expires "
        "ON reservations (status, expires_at)"
    )

    op.execute("BEGIN")


def downgrade() -> None:
    op.execute("COMMIT")
    op.execute("DROP INDEX CONCURRENTLY IF EXISTS ix_reservations_status_expires")
    op.execute("DROP INDEX CONCURRENTLY IF EXISTS ix_reservations_tenant_start")
    op.execute("DROP INDEX CONCURRENTLY IF EXISTS ix_bookings_tenant_start")
    op.execute("DROP INDEX CONCURRENTLY IF EXISTS ix_bookings_tenant_created_at")
    op.execute("BEGIN")
