"""The 'hr_mal_ruteada' alert type.

Revision ID: 0054
Revises: 0053
"""

from alembic import op

revision = "0054"
down_revision = "0053"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE tipoalerta ADD VALUE IF NOT EXISTS 'hr_mal_ruteada'")


def downgrade() -> None:
    # Postgres cannot drop enum values: it stays in tipoalerta (harmless).
    pass
