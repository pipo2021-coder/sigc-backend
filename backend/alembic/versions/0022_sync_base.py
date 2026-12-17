"""The 'base' sync state: baseline snapshot of a migrated SIMAT case, never sent.

Revision ID: 0022
Revises: 0021
"""

from alembic import op

revision = "0022"
down_revision = "0021"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE estadosync ADD VALUE IF NOT EXISTS 'base'")


def downgrade() -> None:
    # Postgres cannot drop enum values: 'base' stays in estadosync (harmless).
    pass
