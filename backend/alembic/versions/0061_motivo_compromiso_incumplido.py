"""The 'compromiso_incumplido' escalation motive.

Revision ID: 0061
Revises: 0060
"""

from alembic import op

revision = "0061"
down_revision = "0060"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE motivoescalamiento ADD VALUE IF NOT EXISTS 'compromiso_incumplido'")


def downgrade() -> None:
    # Postgres cannot drop enum values: it stays in motivoescalamiento (harmless).
    pass
