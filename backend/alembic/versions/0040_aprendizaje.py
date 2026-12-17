"""Labels, auto-approval, review sample, config; flags on propuesta; cargo CÓDICE office.

Revision ID: 0040
Revises: 0039
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0040"
down_revision = "0039"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE tipoalerta ADD VALUE IF NOT EXISTS 'aprobacion_apagada'")
    op.add_column(
        "propuesta",
        sa.Column("aprobada_por_sistema", sa.Boolean(), nullable=False, server_default="false"),
    )
    op.add_column(
        "propuesta", sa.Column("historica", sa.Boolean(), nullable=False, server_default="false")
    )
    op.create_index("ix_propuesta_historica", "propuesta", ["historica"])
    op.add_column("cargo", sa.Column("codice_oficina_id", sa.Integer()))
    op.create_table(
        "etiqueta",
        sa.Column("id", sa.UUID(), server_default=sa.func.gen_random_uuid(), primary_key=True),
        sa.Column(
            "propuesta_id",
            sa.UUID(),
            sa.ForeignKey("propuesta.id", ondelete="CASCADE"),
            nullable=False,
            unique=True,
        ),
        sa.Column(
            "fuente",
            sa.Enum("codice", "desenlace", "analista", "carga", name="fuenteetiqueta"),
            nullable=False,
        ),
        sa.Column("correcta", sa.Boolean(), nullable=False),
        sa.Column("detalle", postgresql.JSONB(), nullable=False, server_default="{}"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )
    op.create_table(
        "aprobacion_automatica",
        sa.Column("agente", sa.String(50), primary_key=True),
        sa.Column("objeto_tipo", sa.String(50), primary_key=True),
        sa.Column("activa", sa.Boolean(), nullable=False, server_default="false"),
        sa.Column("encendida_por", sa.UUID(), sa.ForeignKey("usuario.id")),
        sa.Column("encendida_at", sa.DateTime(timezone=True)),
        sa.Column("apagada_motivo", sa.Text()),
    )
    op.create_table(
        "muestra_revision",
        sa.Column(
            "propuesta_id",
            sa.UUID(),
            sa.ForeignKey("propuesta.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("revisada", sa.Boolean(), nullable=False, server_default="false"),
        sa.Column("acierto", sa.Boolean()),
        sa.Column("revisor_id", sa.UUID(), sa.ForeignKey("usuario.id")),
        sa.Column("revisada_at", sa.DateTime(timezone=True)),
    )
    op.create_table(
        "configuracion",
        sa.Column("clave", sa.String(100), primary_key=True),
        sa.Column("valor", sa.Text(), nullable=False),
        sa.Column("actualizado_por", sa.UUID(), sa.ForeignKey("usuario.id")),
        sa.Column(
            "actualizado_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    )


def downgrade() -> None:
    # Enum value 'aprobacion_apagada' stays (Postgres cannot drop it, as in 0039).
    for t in ("configuracion", "muestra_revision", "aprobacion_automatica", "etiqueta"):
        op.drop_table(t)
    op.execute("DROP TYPE fuenteetiqueta")
    op.drop_column("cargo", "codice_oficina_id")
    op.drop_index("ix_propuesta_historica", "propuesta")
    op.drop_column("propuesta", "historica")
    op.drop_column("propuesta", "aprobada_por_sistema")
