"""The 'inversion_trabada' alert type.

Revision ID: 0025
Revises: 0024
"""

from alembic import op

revision = "0025"
down_revision = "0024"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE tipoalerta ADD VALUE IF NOT EXISTS 'inversion_trabada'")


def downgrade() -> None:
    # Postgres cannot drop enum values: 'inversion_trabada' stays in tipoalerta (harmless).
    pass
