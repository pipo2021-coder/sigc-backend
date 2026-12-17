"""CÓDICE seguimientos: the acting unit, the evaluation of their document (annotated when the
analyst approves it) and one evaluation proposal per seguimiento.

Revision ID: 0051
Revises: 0050
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "0051"
down_revision = "0050"
branch_labels = None
depends_on = None


UQ = "uq_propuesta_evaluacion_seguimiento"


def upgrade() -> None:
    op.add_column("seguimiento", sa.Column("evaluacion", JSONB()))
    op.add_column("seguimiento", sa.Column("entidad_id", UUID(as_uuid=True)))
    op.create_foreign_key(
        "fk_seguimiento_entidad_id_entidad", "seguimiento", "entidad", ["entidad_id"], ["id"]
    )
    op.create_index(
        UQ, "propuesta", ["objeto_tipo", "objeto_id"], unique=True,
        postgresql_where=sa.text("objeto_tipo = 'evaluacion_seguimiento'"),
    )  # fmt: skip


def downgrade() -> None:
    op.drop_index(UQ, "propuesta")
    op.drop_constraint("fk_seguimiento_entidad_id_entidad", "seguimiento")
    op.drop_column("seguimiento", "entidad_id")
    op.drop_column("seguimiento", "evaluacion")
