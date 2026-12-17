"""Who set the manual priority of a case and when.

Revision ID: 0036
Revises: 0035
"""

import sqlalchemy as sa
from alembic import op

revision = "0036"
down_revision = "0035"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("caso", sa.Column("riesgo_manual_por", sa.UUID(), sa.ForeignKey("usuario.id")))
    op.add_column("caso", sa.Column("riesgo_manual_at", sa.DateTime(timezone=True)))


def downgrade() -> None:
    op.drop_column("caso", "riesgo_manual_at")
    op.drop_column("caso", "riesgo_manual_por")
