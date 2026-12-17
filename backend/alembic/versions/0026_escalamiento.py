"""Cargos, escalamiento and avisos, plus the columns that feed them.

Revision ID: 0026
Revises: 0025
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql as pg

from alembic import op

revision = "0026"
down_revision = "0025"
branch_labels = None
depends_on = None

UUID = pg.UUID(as_uuid=True)


def _id_cols():
    return [
        sa.Column("id", UUID, primary_key=True, server_default=sa.func.gen_random_uuid()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    ]


def _enum(name, *values):
    return pg.ENUM(*values, name=name, create_type=False)


def upgrade() -> None:
    with op.get_context().autocommit_block():
        for v in ("alerta_conflicto", "escalamiento", "sin_whatsapp"):
            op.execute(f"ALTER TYPE tipoalerta ADD VALUE IF NOT EXISTS '{v}'")

    nivel = _enum("nivelcargo", "direccion", "viceministerio", "ministro")
    motivo = _enum(
        "motivoescalamiento",
        "plazo_vencido",
        "respuesta_incompleta",
        "compromiso_sin_confirmar",
        "evento_medios",
    )
    estado = _enum("estadoaviso", "pendiente", "enviado", "error")
    for e in (nivel, motivo, estado):
        e.create(op.get_bind(), checkfirst=True)

    op.create_table(
        "cargo",
        *_id_cols(),
        sa.Column("nombre", sa.Text, nullable=False),
        sa.Column("unidad", sa.Text),
        sa.Column("nivel", nivel, nullable=False),
        sa.Column("superior_id", UUID, sa.ForeignKey("cargo.id", name="fk_cargo_superior_id_cargo")),
        sa.Column(
            "institucion_id",
            UUID,
            sa.ForeignKey("entidad.id", name="fk_cargo_institucion_id_entidad"),
            nullable=False,
        ),
        sa.Column("whatsapp", sa.Text),
        sa.Column("email", sa.Text),
        sa.Column("por_defecto", sa.Boolean, nullable=False, server_default="false"),
        sa.Column("activo", sa.Boolean, nullable=False, server_default="false"),
    )
    op.create_index("ix_cargo_superior_id", "cargo", ["superior_id"])
    op.create_index("ix_cargo_institucion_id", "cargo", ["institucion_id"])
    op.create_index(
        "uq_cargo_por_defecto",
        "cargo",
        ["institucion_id"],
        unique=True,
        postgresql_where=sa.text("por_defecto"),
    )

    op.create_table(
        "escalamiento",
        *_id_cols(),
        sa.Column(
            "caso_id",
            UUID,
            sa.ForeignKey("caso.id", ondelete="CASCADE", name="fk_escalamiento_caso_id_caso"),
            nullable=False,
        ),
        sa.Column("objeto_tipo", sa.String(50), nullable=False),
        sa.Column("objeto_id", UUID, nullable=False),
        sa.Column("motivo", motivo, nullable=False),
        sa.Column("escalon", sa.Integer, nullable=False, server_default="0"),
        sa.Column("cargo_id", UUID, sa.ForeignKey("cargo.id", name="fk_escalamiento_cargo_id_cargo")),
        sa.Column("iniciado_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ultimo_aviso_at", sa.DateTime(timezone=True)),
        sa.Column("atendido_at", sa.DateTime(timezone=True)),
        sa.Column(
            "atendido_por",
            UUID,
            sa.ForeignKey("usuario.id", name="fk_escalamiento_atendido_por_usuario"),
        ),
        sa.Column("resuelto_at", sa.DateTime(timezone=True)),
        sa.Column("avisados", pg.JSONB, nullable=False, server_default="[]"),
    )
    op.create_index("ix_escalamiento_caso_id", "escalamiento", ["caso_id"])
    op.create_index(
        "uq_escalamiento_abierto",
        "escalamiento",
        ["objeto_id", "motivo"],
        unique=True,
        postgresql_where=sa.text("resuelto_at IS NULL"),
    )

    op.create_table(
        "aviso",
        *_id_cols(),
        sa.Column(
            "escalamiento_id",
            UUID,
            sa.ForeignKey(
                "escalamiento.id", ondelete="SET NULL", name="fk_aviso_escalamiento_id_escalamiento"
            ),
        ),
        sa.Column(
            "caso_id",
            UUID,
            sa.ForeignKey("caso.id", ondelete="CASCADE", name="fk_aviso_caso_id_caso"),
            nullable=False,
        ),
        sa.Column("cargo_id", UUID, sa.ForeignKey("cargo.id", name="fk_aviso_cargo_id_cargo")),
        sa.Column("usuario_id", UUID, sa.ForeignKey("usuario.id", name="fk_aviso_usuario_id_usuario")),
        sa.Column("canal", sa.String(20), nullable=False),
        sa.Column("destino", sa.Text, nullable=False),
        sa.Column("asunto", sa.Text),
        sa.Column("texto", sa.Text, nullable=False),
        sa.Column("estado", estado, nullable=False),
        sa.Column("intentos", sa.Integer, nullable=False, server_default="0"),
        sa.Column("error", sa.Text),
        sa.Column("enviado_at", sa.DateTime(timezone=True)),
    )
    op.create_index("ix_aviso_escalamiento_id", "aviso", ["escalamiento_id"])
    op.create_index("ix_aviso_caso_id", "aviso", ["caso_id"])

    op.add_column("entidad", sa.Column("bajo_tuicion", sa.Boolean, nullable=False, server_default="false"))
    op.add_column(
        "entidad",
        sa.Column(
            "cargo_tutor_id", UUID, sa.ForeignKey("cargo.id", name="fk_entidad_cargo_tutor_id_cargo")
        ),
    )
    op.add_column("usuario", sa.Column("whatsapp", sa.Text))
    op.add_column(
        "demanda",
        sa.Column(
            "cargo_competente_id",
            UUID,
            sa.ForeignKey("cargo.id", name="fk_demanda_cargo_competente_id_cargo"),
        ),
    )
    op.add_column(
        "demanda",
        sa.Column("fuera_de_competencia", sa.Boolean, nullable=False, server_default="false"),
    )
    op.add_column("tipo_evento", sa.Column("escala", sa.Boolean, nullable=False, server_default="false"))
    op.execute("UPDATE tipo_evento SET escala = true WHERE codigo <> 'otro'")


def downgrade() -> None:
    op.drop_column("tipo_evento", "escala")
    op.drop_column("demanda", "fuera_de_competencia")
    op.drop_column("demanda", "cargo_competente_id")
    op.drop_column("usuario", "whatsapp")
    op.drop_column("entidad", "cargo_tutor_id")
    op.drop_column("entidad", "bajo_tuicion")
    op.drop_table("aviso")
    op.drop_table("escalamiento")
    op.drop_table("cargo")
    for name in ("estadoaviso", "motivoescalamiento", "nivelcargo"):
        op.execute(f"DROP TYPE {name}")
    # Postgres cannot drop enum values: the new tipoalerta values stay (harmless).
