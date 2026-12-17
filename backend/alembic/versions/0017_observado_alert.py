"""'observado' alert type: a unit's response was evaluated parcial / no_satisface.

Revision ID: 0017
Revises: 0016
"""

from alembic import op

revision = "0017"
down_revision = "0016"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE tipoalerta ADD VALUE IF NOT EXISTS 'observado'")


def downgrade() -> None:
    # Postgres cannot drop enum values: 'observado' stays in tipoalerta (harmless).
    pass
