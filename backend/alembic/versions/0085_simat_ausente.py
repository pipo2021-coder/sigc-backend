"""Histórico SIMAT, review block 5: a staging row the SIMAT no longer has stays, dated (B5-17).

Revision ID: 0085
Revises: 0084
"""

import sqlalchemy as sa
from alembic import op

revision = "0085"
down_revision = "0084"
branch_labels = None
depends_on = None

TABLAS = (
    "staging_simat_caso",
    "staging_simat_punto",
    "staging_simat_seguimiento",
    "staging_simat_punto_seguimiento",
)


def upgrade() -> None:
    for tabla in TABLAS:
        op.add_column(tabla, sa.Column("ausente_desde", sa.DateTime(timezone=True)))


def downgrade() -> None:
    for tabla in TABLAS:
        op.drop_column(tabla, "ausente_desde")
