"""Preventive alert type: delayed project in a risk zone, with no case.

Revision ID: 0062
Revises: 0061
"""

from alembic import op

revision = "0062"
down_revision = "0061"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE tipoalerta ADD VALUE IF NOT EXISTS 'proyecto_en_riesgo'")


def downgrade() -> None:
    # Postgres cannot drop enum values: it stays in tipoalerta (harmless).
    pass
