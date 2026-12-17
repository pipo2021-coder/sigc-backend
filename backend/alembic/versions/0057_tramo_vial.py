"""Road network sections (data is loaded by `make capas`).

Revision ID: 0057
Revises: 0056
"""

import geoalchemy2
import sqlalchemy as sa

from alembic import op

revision = "0057"
down_revision = "0056"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "tramo_vial",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=False),
        sa.Column("ruta", sa.Integer, nullable=False),
        sa.Column("codigo", sa.Text),
        sa.Column("de", sa.Text),
        sa.Column("a", sa.Text),
        sa.Column("departamento", sa.Text),
        sa.Column("longitud_km", sa.Numeric(10, 3)),
        sa.Column("sentido_confirmado", sa.Boolean, nullable=False, server_default="false"),
        sa.Column(
            "geom",
            geoalchemy2.Geometry("MULTILINESTRING", srid=4326, spatial_index=False),
        ),
    )
    op.create_index("ix_tramo_vial_ruta", "tramo_vial", ["ruta"])
    op.create_index("ix_tramo_vial_geom", "tramo_vial", ["geom"], postgresql_using="gist")


def downgrade() -> None:
    op.drop_table("tramo_vial")
