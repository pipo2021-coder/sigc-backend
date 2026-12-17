"""SIGC <-> SIMAT reconciliation differences.

Revision ID: 0060
Revises: 0059
"""

import sqlalchemy as sa

from alembic import op

revision = "0060"
down_revision = "0059"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "simat_diferencia",
        sa.Column("id", sa.Uuid, primary_key=True, server_default=sa.func.gen_random_uuid()),
        sa.Column("caso_id", sa.Uuid, sa.ForeignKey("caso.id", ondelete="CASCADE"), nullable=False),
        sa.Column("tabla", sa.String(30), nullable=False),
        sa.Column("simat_id", sa.Integer),
        sa.Column("tipo", sa.String(20), nullable=False),
        sa.Column("columna", sa.String(50)),
        sa.Column("valor_sigc", sa.Text),
        sa.Column("valor_simat", sa.Text),
        sa.Column(
            "detectado_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.CheckConstraint(
            "tipo IN ('falta_en_simat', 'campo_distinto', 'pendiente_de_envio')",
            name="tipo",
        ),
    )
    op.create_index("ix_simat_diferencia_caso_id", "simat_diferencia", ["caso_id"])


def downgrade() -> None:
    op.drop_table("simat_diferencia")
