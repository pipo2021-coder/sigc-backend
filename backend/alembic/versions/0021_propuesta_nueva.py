"""The 'propuesta_nueva' alert type.

Revision ID: 0021
Revises: 0020
"""

from alembic import op

revision = "0021"
down_revision = "0020"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE tipoalerta ADD VALUE IF NOT EXISTS 'propuesta_nueva'")


def downgrade() -> None:
    # Postgres cannot drop enum values: 'propuesta_nueva' stays in tipoalerta (harmless).
    pass
