"""Persistent mark of a liaison's return on demands and commitments.

Revision ID: 0034
Revises: 0033
"""

import sqlalchemy as sa
from alembic import op

revision = "0034"
down_revision = "0033"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for t in ("demanda", "compromiso"):
        op.add_column(t, sa.Column("devuelto_at", sa.DateTime(timezone=True)))
        op.add_column(t, sa.Column("devuelto_motivo", sa.Text()))


def downgrade() -> None:
    for t in ("demanda", "compromiso"):
        op.drop_column(t, "devuelto_motivo")
        op.drop_column(t, "devuelto_at")
