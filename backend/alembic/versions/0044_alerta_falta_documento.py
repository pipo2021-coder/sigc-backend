"""The 'falta_documento' and 'resumen_diario' alert types.

Revision ID: 0044
Revises: 0043
"""

from alembic import op

revision = "0044"
down_revision = "0043"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.get_context().autocommit_block():
        for v in ("falta_documento", "resumen_diario"):
            op.execute(f"ALTER TYPE tipoalerta ADD VALUE IF NOT EXISTS '{v}'")


def downgrade() -> None:
    # Postgres cannot drop enum values: both stay in tipoalerta (harmless).
    pass
