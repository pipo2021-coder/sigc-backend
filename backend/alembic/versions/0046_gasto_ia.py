"""AI spend per call and the 'presupuesto_ia' alert type.

Revision ID: 0046
Revises: 0045
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "0046"
down_revision = "0045"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE tipoalerta ADD VALUE IF NOT EXISTS 'presupuesto_ia'")
    op.create_table(
        "gasto_ia",
        sa.Column("id", UUID(as_uuid=True), server_default=sa.func.gen_random_uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("agente", sa.String(50), nullable=False),
        sa.Column("modelo", sa.String(100), nullable=False),
        sa.Column("entrada", sa.Integer(), nullable=False),
        sa.Column("salida", sa.Integer(), nullable=False),
        sa.Column("busquedas", sa.Integer(), nullable=False),
        sa.Column("costo_usd", sa.Float(), nullable=False),
        sa.Column("fecha", sa.Date(), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_gasto_ia"),
    )
    op.create_index("ix_gasto_ia_fecha", "gasto_ia", ["fecha"])


def downgrade() -> None:
    op.drop_table("gasto_ia")
