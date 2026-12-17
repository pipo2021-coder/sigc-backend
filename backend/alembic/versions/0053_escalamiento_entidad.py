"""Entity rung: an overdue point of an entity under tuición first notifies that entity's
liaisons (escalamiento.entidad_id, cargo_id empty) and climbs to its tutor vice afterwards.

Revision ID: 0053
Revises: 0052
"""

import sqlalchemy as sa
from alembic import op

revision = "0053"
down_revision = "0052"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "escalamiento",
        sa.Column("entidad_id", sa.Uuid(), sa.ForeignKey("entidad.id"), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("escalamiento", "entidad_id")
