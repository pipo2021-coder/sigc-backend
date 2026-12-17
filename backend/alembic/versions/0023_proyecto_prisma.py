"""PRISMA import: proyecto.departamento, entidad_financiadora, fecha_actualizacion_prisma.

Revision ID: 0023
Revises: 0022
"""

import sqlalchemy as sa

from alembic import op

revision = "0023"
down_revision = "0022"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("proyecto", sa.Column("departamento", sa.Text(), nullable=True))
    op.add_column("proyecto", sa.Column("entidad_financiadora", sa.Text(), nullable=True))
    op.add_column(
        "proyecto",
        sa.Column("fecha_actualizacion_prisma", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("proyecto", "fecha_actualizacion_prisma")
    op.drop_column("proyecto", "entidad_financiadora")
    op.drop_column("proyecto", "departamento")
