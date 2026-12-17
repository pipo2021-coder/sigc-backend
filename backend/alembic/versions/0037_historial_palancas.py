"""Daily risk snapshot per case and stalled-project levers per case.

Revision ID: 0037
Revises: 0036
"""

import sqlalchemy as sa
from alembic import op

revision = "0037"
down_revision = "0036"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "riesgo_historial",
        sa.Column(
            "caso_id", sa.UUID(), sa.ForeignKey("caso.id", ondelete="CASCADE"), primary_key=True
        ),
        sa.Column("fecha", sa.Date(), primary_key=True),
        sa.Column("riesgo", sa.Float(), nullable=False),
    )
    op.create_table(
        "palanca",
        sa.Column(
            "caso_id", sa.UUID(), sa.ForeignKey("caso.id", ondelete="CASCADE"), primary_key=True
        ),
        sa.Column(
            "proyecto_id",
            sa.UUID(),
            sa.ForeignKey("proyecto.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("distancia_km", sa.Float(), nullable=False),
        sa.Column("trabas", sa.ARRAY(sa.Text()), nullable=False),
        sa.Column("demanda_numero", sa.Integer()),
        sa.Column("similitud", sa.Float()),
        sa.Column(
            "actualizado_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
    )


def downgrade() -> None:
    op.drop_table("palanca")
    op.drop_table("riesgo_historial")
