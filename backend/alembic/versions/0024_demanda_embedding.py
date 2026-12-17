"""Demanda.embedding vector(1024), for matching demands with investment projects.

Revision ID: 0024
Revises: 0023
"""

import sqlalchemy as sa
from pgvector.sqlalchemy import Vector

from alembic import op

revision = "0024"
down_revision = "0023"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("demanda", sa.Column("embedding", Vector(1024), nullable=True))


def downgrade() -> None:
    op.drop_column("demanda", "embedding")
