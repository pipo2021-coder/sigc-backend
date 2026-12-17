"""Where a demand's assignment came from, and the agent's confidence.

Revision ID: 0045
Revises: 0044
"""

import sqlalchemy as sa
from alembic import op

revision = "0045"
down_revision = "0044"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("demanda", sa.Column("asignacion_origen", sa.Text(), nullable=True))
    op.add_column("demanda", sa.Column("asignacion_confianza", sa.Float(), nullable=True))


def downgrade() -> None:
    op.drop_column("demanda", "asignacion_confianza")
    op.drop_column("demanda", "asignacion_origen")
