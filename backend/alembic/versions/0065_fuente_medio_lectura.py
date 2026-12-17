"""Last successful read of each news source and how many notes it gave.

Revision ID: 0065
Revises: 0064
"""

import sqlalchemy as sa

from alembic import op

revision = "0065"
down_revision = "0064"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("fuente_medio", sa.Column("ultima_lectura", sa.DateTime(timezone=True)))
    op.add_column("fuente_medio", sa.Column("notas_ultima_lectura", sa.Integer()))


def downgrade() -> None:
    op.drop_column("fuente_medio", "notas_ultima_lectura")
    op.drop_column("fuente_medio", "ultima_lectura")
