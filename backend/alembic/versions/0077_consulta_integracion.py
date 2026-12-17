"""Health of the external integrations: one row per call.

Revision ID: 0077
Revises: 0076
"""

import sqlalchemy as sa

from alembic import op

revision = "0077"
down_revision = "0076"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "consulta_integracion",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column("sistema", sa.Text, nullable=False),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ok", sa.Boolean, nullable=False),
        sa.Column("latencia_ms", sa.Integer, nullable=False),
        sa.Column("error", sa.Text),
    )
    op.create_index("ix_consulta_integracion_sistema_at", "consulta_integracion", ["sistema", "at"])


def downgrade() -> None:
    op.drop_table("consulta_integracion")
