"""Case recommendations cache, dialogue type on follow-ups, people on events, two alert types.

Revision ID: 0076
Revises: 0075
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0076"
down_revision = "0075"
branch_labels = None
depends_on = None

TIPOS_DIALOGO = ("contacto", "reunion", "mesa_instalada", "cuarto_intermedio", "mesa_rota")


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE tipoalerta ADD VALUE IF NOT EXISTS 'reporte_urgente'")
        op.execute("ALTER TYPE tipoalerta ADD VALUE IF NOT EXISTS 'decision_autoridad'")
    op.create_table(
        "recomendacion_caso",
        sa.Column(
            "caso_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("caso.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("huella", sa.String(64), nullable=False),
        sa.Column("version_prompt", sa.String(20)),
        sa.Column("contenido", postgresql.JSONB),
        sa.Column("valoraciones", postgresql.JSONB, nullable=False, server_default="[]"),
        sa.Column("decision_confirmada_at", sa.DateTime(timezone=True)),
        sa.Column(
            "decision_confirmada_por",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("usuario.id", ondelete="SET NULL"),
        ),
        sa.Column(
            "actualizado_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    tipo = postgresql.ENUM(*TIPOS_DIALOGO, name="tipodialogo")
    tipo.create(op.get_bind())
    op.add_column(
        "seguimiento",
        sa.Column("tipo_dialogo", postgresql.ENUM(*TIPOS_DIALOGO, name="tipodialogo", create_type=False)),
    )
    op.add_column("evento", sa.Column("personas_estimadas", sa.Integer))


def downgrade() -> None:
    # tipoalerta values stay (Postgres cannot drop enum values).
    op.drop_column("evento", "personas_estimadas")
    op.drop_column("seguimiento", "tipo_dialogo")
    op.execute("DROP TYPE tipodialogo")
    op.drop_table("recomendacion_caso")
