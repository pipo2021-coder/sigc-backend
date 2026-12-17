"""'cerrar_codice' alert type: a case entered vigilancia, close its HDRs in CÓDICE.

Revision ID: 0019
Revises: 0018
"""

from alembic import op

revision = "0019"
down_revision = "0018"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE tipoalerta ADD VALUE IF NOT EXISTS 'cerrar_codice'")


def downgrade() -> None:
    # Postgres cannot drop enum values: 'cerrar_codice' stays in tipoalerta (harmless).
    pass
