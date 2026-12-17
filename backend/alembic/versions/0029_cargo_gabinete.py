"""Jefatura de Gabinete as the top of the escalation ladder (the ministro is never notified).

Revision ID: 0029
Revises: 0028
"""

from alembic import op

revision = "0029"
down_revision = "0028"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TYPE nivelcargo ADD VALUE IF NOT EXISTS 'gabinete' BEFORE 'ministro'")


def downgrade() -> None:
    # Postgres cannot drop an enum value; rows using it move back to viceministerio.
    op.execute("UPDATE cargo SET nivel = 'viceministerio' WHERE nivel = 'gabinete'")
