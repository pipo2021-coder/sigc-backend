"""cargo.celular / cargo.interno: how to reach the titular, shown on the ficha (not for avisos).

Revision ID: 0071
Revises: 0070
"""

import sqlalchemy as sa

from alembic import op

revision = "0071"
down_revision = "0070"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("cargo", sa.Column("celular", sa.Text()))
    op.add_column("cargo", sa.Column("interno", sa.Text()))


def downgrade() -> None:
    op.drop_column("cargo", "interno")
    op.drop_column("cargo", "celular")
