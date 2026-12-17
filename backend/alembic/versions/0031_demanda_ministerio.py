"""The other ministry an out-of-scope demand belongs to.

Revision ID: 0031
Revises: 0030
"""

import sqlalchemy as sa
from alembic import op

revision = "0031"
down_revision = "0030"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "demanda",
        sa.Column("ministerio_competente", sa.String(50), sa.ForeignKey("ministerio.codigo")),
    )


def downgrade() -> None:
    op.drop_column("demanda", "ministerio_competente")
