"""Name of who holds each cargo today (from mdpyep-core, reviewed by a human).

Revision ID: 0033
Revises: 0032
"""

import sqlalchemy as sa
from alembic import op

revision = "0033"
down_revision = "0032"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("cargo", sa.Column("titular_nombre", sa.Text()))


def downgrade() -> None:
    op.drop_column("cargo", "titular_nombre")
