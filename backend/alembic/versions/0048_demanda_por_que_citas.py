"""Demand reason and researched citations ('por_que', 'citas').

Revision ID: 0048
Revises: 0047
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0048"
down_revision = "0047"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("demanda", sa.Column("por_que", sa.Text()))
    op.add_column("demanda", sa.Column("citas", JSONB()))


def downgrade() -> None:
    op.drop_column("demanda", "citas")
    op.drop_column("demanda", "por_que")
