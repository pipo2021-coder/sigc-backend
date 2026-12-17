"""Schools and health centres (public layers) for the blockade impact.

Revision ID: 0075
Revises: 0074
"""

import geoalchemy2
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0075"
down_revision = "0074"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "servicio",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("tipo", sa.Text, nullable=False),
        sa.Column("nombre", sa.Text),
        sa.Column("municipio", sa.Text),
        sa.Column("ambito", sa.Text),
        sa.Column("detalle", postgresql.JSONB, nullable=False, server_default="{}"),
        sa.Column(
            "geom", geoalchemy2.Geometry("POINT", srid=4326, spatial_index=False), nullable=False
        ),
    )
    op.create_index("ix_servicio_tipo", "servicio", ["tipo"])
    op.create_index("ix_servicio_geom", "servicio", ["geom"], postgresql_using="gist")
    # The impact queries filter on the geography cast: index that exact expression.
    op.execute("CREATE INDEX ix_servicio_geog ON servicio USING gist ((geom::geography))")


def downgrade() -> None:
    op.drop_table("servicio")
