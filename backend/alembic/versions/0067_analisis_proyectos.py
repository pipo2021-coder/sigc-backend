"""analisis_proyectos: cache of the political reading of PRISMA projects per case.

Revision ID: 0067
Revises: 0066
"""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "0067"
down_revision = "0066"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "analisis_proyectos",
        sa.Column("caso_id", sa.UUID(), sa.ForeignKey("caso.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("huella", sa.String(64), nullable=False),
        sa.Column("lectura", JSONB()),
        sa.Column("foto", JSONB(), server_default="{}", nullable=False),
        sa.Column("version_prompt", sa.String(20)),
        sa.Column(
            "actualizado_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    )


def downgrade() -> None:
    op.drop_table("analisis_proyectos")
