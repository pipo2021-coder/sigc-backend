"""entidad/cargo.codice_v2_oficina_id: second CÓDICE office id per unit, for v2.

Revision ID: 0072
Revises: 0071
"""

import sqlalchemy as sa

from alembic import op

revision = "0072"
down_revision = "0071"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("entidad", sa.Column("codice_v2_oficina_id", sa.Integer()))
    op.create_index(
        "uq_entidad_codice_v2_oficina",
        "entidad",
        ["codice_v2_oficina_id"],
        unique=True,
        postgresql_where=sa.text("codice_v2_oficina_id IS NOT NULL"),
    )
    op.add_column("cargo", sa.Column("codice_v2_oficina_id", sa.Integer()))


def downgrade() -> None:
    op.drop_column("cargo", "codice_v2_oficina_id")
    op.drop_index("uq_entidad_codice_v2_oficina", table_name="entidad")
    op.drop_column("entidad", "codice_v2_oficina_id")
