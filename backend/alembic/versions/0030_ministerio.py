"""Closed catalog of other ministries and levels of the State (D.S. 5675).

Revision ID: 0030
Revises: 0029
"""

import sqlalchemy as sa
from alembic import op

revision = "0030"
down_revision = "0029"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "ministerio",
        sa.Column("codigo", sa.String(50), primary_key=True),
        sa.Column("nombre", sa.Text(), nullable=False),
        sa.Column("orden", sa.SmallInteger()),
    )


def downgrade() -> None:
    op.drop_table("ministerio")
