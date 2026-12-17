"""Blockades (B3-28, B3-36): notices for a resumed blockade and for one without news, and the
two dates that drive the "is it still on?" question.

Revision ID: 0082
Revises: 0080
"""

import sqlalchemy as sa

from alembic import op

revision = "0082"
down_revision = "0080"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE tipoalerta ADD VALUE IF NOT EXISTS 'bloqueo_reanudado'")
        op.execute("ALTER TYPE tipoalerta ADD VALUE IF NOT EXISTS 'bloqueo_sin_novedad'")
    op.add_column("evento", sa.Column("novedad_at", sa.DateTime(timezone=True)))
    op.add_column("evento", sa.Column("sigue_preguntado", sa.Date()))


def downgrade() -> None:
    op.drop_column("evento", "sigue_preguntado")
    op.drop_column("evento", "novedad_at")
    # enum values stay: PostgreSQL cannot drop them
