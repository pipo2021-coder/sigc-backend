"""Blockades without a case: institution and road location snapshot on the event.

Revision ID: 0058
Revises: 0057
"""

import sqlalchemy as sa

from alembic import op

revision = "0058"
down_revision = "0057"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("evento", sa.Column("institucion_id", sa.Uuid, sa.ForeignKey("entidad.id")))
    op.execute(
        "UPDATE evento SET institucion_id = caso.institucion_propietaria_id "
        "FROM caso WHERE caso.id = evento.caso_id"
    )
    op.alter_column("evento", "institucion_id", nullable=False)
    op.create_index("ix_evento_institucion_id", "evento", ["institucion_id"])
    # Snapshot of the road section (no FK: `make capas` deletes and reloads all sections).
    op.add_column("evento", sa.Column("tramo_id", sa.Integer))
    op.add_column("evento", sa.Column("tramo_texto", sa.Text))
    op.add_column("evento", sa.Column("km_tramo", sa.Numeric(8, 3)))
    op.add_column("evento", sa.Column("sentido_confirmado", sa.Boolean))
    op.add_column(
        "evento", sa.Column("fuera_de_red", sa.Boolean, nullable=False, server_default="false")
    )
    op.add_column("evento", sa.Column("fusionado_en_id", sa.Uuid, sa.ForeignKey("evento.id")))
    op.add_column("evento", sa.Column("ultimo_aviso_diario", sa.Date))


def downgrade() -> None:
    # Re-upgrading cannot backfill institucion_id for case-less events, so they go.
    op.execute("UPDATE evento SET fusionado_en_id = NULL")
    op.execute(
        "UPDATE seguimiento SET evento_id = NULL "
        "WHERE evento_id IN (SELECT id FROM evento WHERE caso_id IS NULL)"
    )
    op.execute("DELETE FROM evento WHERE caso_id IS NULL")
    for c in (
        "ultimo_aviso_diario", "fusionado_en_id", "fuera_de_red", "sentido_confirmado",
        "km_tramo", "tramo_texto", "tramo_id",
    ):  # fmt: skip
        op.drop_column("evento", c)
    op.drop_index("ix_evento_institucion_id", "evento")
    op.drop_column("evento", "institucion_id")
