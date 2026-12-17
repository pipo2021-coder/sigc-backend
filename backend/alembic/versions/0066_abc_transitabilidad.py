"""ABC transitabilidad: origen 'abc', alert 'bloqueo_abc', reporte_abc, evento.confirmado_abc_at.

Revision ID: 0066
Revises: 0065
"""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID

from alembic import op

revision = "0066"
down_revision = "0065"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE origen ADD VALUE IF NOT EXISTS 'abc'")
        op.execute("ALTER TYPE tipoalerta ADD VALUE IF NOT EXISTS 'bloqueo_abc'")
    op.add_column("evento", sa.Column("confirmado_abc_at", sa.DateTime(timezone=True)))
    op.create_table(
        "reporte_abc",
        sa.Column(
            "id", UUID(as_uuid=True), server_default=sa.func.gen_random_uuid(), nullable=False
        ),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("id_registro", sa.BigInteger(), nullable=False),
        sa.Column("ruta", sa.Text()),
        sa.Column("seccion", sa.Text()),
        sa.Column("inicio_seccion", sa.Text()),
        sa.Column("fin_seccion", sa.Text()),
        sa.Column("descripcion", sa.Text()),
        sa.Column("lat", sa.Float(), nullable=False),
        sa.Column("lon", sa.Float(), nullable=False),
        sa.Column("fecha_registro", sa.DateTime(timezone=True), nullable=False),
        sa.Column("visto_primero", sa.DateTime(timezone=True), nullable=False),
        sa.Column("visto_ultimo", sa.DateTime(timezone=True), nullable=False),
        sa.Column("liberado_at", sa.DateTime(timezone=True)),
        sa.Column("ausente_desde", sa.DateTime(timezone=True)),
        sa.Column("evento_ids", JSONB(), server_default="[]", nullable=False),
        sa.Column("propuesta_id", UUID(as_uuid=True)),
        sa.PrimaryKeyConstraint("id", name="pk_reporte_abc"),
        sa.UniqueConstraint("id_registro", name="uq_reporte_abc_id_registro"),
    )


def downgrade() -> None:
    op.drop_table("reporte_abc")
    op.drop_column("evento", "confirmado_abc_at")
    # origen and tipoalerta keep their new values (Postgres cannot drop enum values).
