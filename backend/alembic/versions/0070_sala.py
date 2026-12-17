"""Crisis-room shared state, one row per institution.

Revision ID: 0070
Revises: 0069
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0070"
down_revision = "0069"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "sala",
        sa.Column("institucion_id", sa.Uuid(), sa.ForeignKey("entidad.id"), primary_key=True),
        sa.Column("estado", postgresql.JSONB(), nullable=False),
        sa.Column(
            "actualizado_at", sa.DateTime(timezone=True), server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("actualizado_por", sa.Uuid(), sa.ForeignKey("usuario.id")),
    )  # fmt: skip


def downgrade() -> None:
    op.drop_table("sala")
