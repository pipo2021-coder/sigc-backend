"""Indexes for the dashboard's weekly risk range and the map's lever lookup.

Revision ID: 0038
Revises: 0037
"""

from alembic import op

revision = "0038"
down_revision = "0037"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index("ix_riesgo_historial_fecha", "riesgo_historial", ["fecha"])
    op.create_index("ix_palanca_proyecto_id", "palanca", ["proyecto_id"])


def downgrade() -> None:
    op.drop_index("ix_palanca_proyecto_id", table_name="palanca")
    op.drop_index("ix_riesgo_historial_fecha", table_name="riesgo_historial")
