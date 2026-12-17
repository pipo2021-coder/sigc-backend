"""When the entity was asked to confirm a commitment on its deadline day.

Revision ID: 0028
Revises: 0027
"""

import sqlalchemy as sa

from alembic import op

revision = "0028"
down_revision = "0027"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "compromiso", sa.Column("confirmacion_pedida_at", sa.DateTime(timezone=True), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("compromiso", "confirmacion_pedida_at")
