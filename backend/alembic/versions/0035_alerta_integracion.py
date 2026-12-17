"""The 'integracion_caida' alert type.

Revision ID: 0035
Revises: 0034
"""

from alembic import op

revision = "0035"
down_revision = "0034"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE tipoalerta ADD VALUE IF NOT EXISTS 'integracion_caida'")


def downgrade() -> None:
    # Postgres cannot drop enum values: 'integracion_caida' stays in tipoalerta (harmless).
    pass
