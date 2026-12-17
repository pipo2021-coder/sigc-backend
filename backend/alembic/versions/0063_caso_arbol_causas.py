"""Approved cause tree of a case.

Revision ID: 0063
Revises: 0062
"""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "0063"
down_revision = "0062"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("caso", sa.Column("arbol_causas", JSONB(), nullable=True))


def downgrade() -> None:
    op.drop_column("caso", "arbol_causas")
