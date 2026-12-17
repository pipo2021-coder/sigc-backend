"""Blockade alert types: announced, daily, lifted.

Revision ID: 0059
Revises: 0058
"""

from alembic import op

revision = "0059"
down_revision = "0058"
branch_labels = None
depends_on = None

_TIPOS = ("bloqueo_anunciado", "bloqueo_diario", "bloqueo_levantado")


def upgrade() -> None:
    with op.get_context().autocommit_block():
        for t in _TIPOS:
            op.execute(f"ALTER TYPE tipoalerta ADD VALUE IF NOT EXISTS '{t}'")


def downgrade() -> None:
    # Postgres cannot drop enum values: they stay in tipoalerta (harmless).
    pass
