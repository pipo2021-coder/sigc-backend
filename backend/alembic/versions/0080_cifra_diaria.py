"""Daily photo of the dashboard figures (report page 1: change since yesterday, growth).

Revision ID: 0080
Revises: 0079
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0080"
down_revision = "0079"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "cifra_diaria",
        sa.Column("fecha", sa.Date(), primary_key=True),
        sa.Column(
            "institucion_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("entidad.id"),
            primary_key=True,
        ),
        sa.Column("cifras", postgresql.JSONB(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    )


def downgrade() -> None:
    op.drop_table("cifra_diaria")
