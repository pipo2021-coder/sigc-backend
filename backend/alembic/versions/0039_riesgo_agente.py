"""Agent risk on caso, similar-case analysis and municipal traffic light.

Revision ID: 0039
Revises: 0038
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0039"
down_revision = "0038"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE estadopropuesta ADD VALUE IF NOT EXISTS 'reemplazada'")
        op.execute("ALTER TYPE tipoalerta ADD VALUE IF NOT EXISTS 'riesgo_alto'")
    op.add_column("caso", sa.Column("riesgo_nivel", sa.String(20)))
    op.add_column(
        "caso",
        sa.Column("riesgo_estado", sa.String(20), nullable=False, server_default="formula"),
    )
    op.add_column(
        "caso",
        sa.Column(
            "riesgo_propuesta_id",
            sa.UUID(),
            sa.ForeignKey("propuesta.id", ondelete="SET NULL"),
        ),
    )
    op.add_column("caso", sa.Column("riesgo_validado", sa.Float()))
    op.add_column("caso", sa.Column("riesgo_nivel_validado", sa.String(20)))
    op.create_check_constraint(
        op.f("ck_caso_riesgo_estado"), "caso", "riesgo_estado IN ('formula','propuesto','validado')"
    )
    op.create_table(
        "analisis_parecidos",
        sa.Column("caso_id", sa.UUID(), sa.ForeignKey("caso.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("huella", sa.String(64), nullable=False),
        sa.Column("casos", postgresql.JSONB(), nullable=False),
        sa.Column("lecciones", postgresql.JSONB()),
        sa.Column("version_prompt", sa.String(20)),
        sa.Column(
            "actualizado_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    )
    op.create_table(
        "semaforo_municipio",
        sa.Column("fecha", sa.Date(), primary_key=True),
        sa.Column("institucion_id", sa.UUID(), sa.ForeignKey("entidad.id"), primary_key=True),
        sa.Column(
            "codigo_ine", sa.String(6), sa.ForeignKey("municipio.codigo_ine"), primary_key=True
        ),
        sa.Column("nivel", sa.String(20), nullable=False),
        sa.Column("casos", sa.Integer(), nullable=False),
    )
    op.create_index("ix_semaforo_municipio_fecha", "semaforo_municipio", ["fecha"])


def downgrade() -> None:
    # Enum values 'reemplazada' and 'riesgo_alto' stay (Postgres cannot drop them, as in 0035).
    op.drop_table("semaforo_municipio")
    op.drop_table("analisis_parecidos")
    op.drop_constraint(op.f("ck_caso_riesgo_estado"), "caso")
    for col in ("riesgo_nivel_validado", "riesgo_validado", "riesgo_propuesta_id", "riesgo_estado", "riesgo_nivel"):
        op.drop_column("caso", col)
