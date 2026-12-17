"""Media monitor: sources, news, 'paro_movilizado' event type, 'evento_medios' alert.

Revision ID: 0064
Revises: 0063
"""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ENUM, UUID

from alembic import op

revision = "0064"
down_revision = "0063"
branch_labels = None
depends_on = None

ESTADOS = (
    "nueva",
    "descartada_filtro",
    "detectada",
    "sin_conflicto",
    "error_extraccion",
    "error_ia",
)


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE tipoalerta ADD VALUE IF NOT EXISTS 'evento_medios'")
    op.execute(
        "INSERT INTO tipo_evento (codigo, nombre, orden, escala) "
        "VALUES ('paro_movilizado', 'Paro movilizado', 9, true) ON CONFLICT (codigo) DO NOTHING"
    )
    op.create_table(
        "fuente_medio",
        sa.Column(
            "id", UUID(as_uuid=True), server_default=sa.func.gen_random_uuid(), nullable=False
        ),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("nombre", sa.String(100), nullable=False),
        sa.Column("url_base", sa.Text(), nullable=False),
        sa.Column("estrategia", sa.String(20), nullable=False),
        sa.Column("url_listado", sa.Text(), nullable=False),
        sa.Column("patron_enlace", sa.Text()),
        sa.Column("departamento", sa.String(50)),
        sa.Column("activa", sa.Boolean(), server_default="true", nullable=False),
        sa.Column("ultimo_error", sa.Text()),
        sa.PrimaryKeyConstraint("id", name="pk_fuente_medio"),
        sa.UniqueConstraint("nombre", name="uq_fuente_medio_nombre"),
    )
    op.create_table(
        "noticia",
        sa.Column(
            "id", UUID(as_uuid=True), server_default=sa.func.gen_random_uuid(), nullable=False
        ),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("fuente_id", UUID(as_uuid=True), nullable=False),
        sa.Column("url", sa.Text(), nullable=False),
        sa.Column("titulo", sa.Text()),
        sa.Column("cuerpo", sa.Text()),
        sa.Column("publicada_at", sa.DateTime(timezone=True)),
        sa.Column("estado", ENUM(*ESTADOS, name="estadonoticia"), nullable=False),
        sa.Column("evento_propuesta_id", UUID(as_uuid=True)),
        sa.PrimaryKeyConstraint("id", name="pk_noticia"),
        sa.ForeignKeyConstraint(
            ["fuente_id"], ["fuente_medio.id"], name="fk_noticia_fuente_id_fuente_medio"
        ),
        sa.UniqueConstraint("url", name="uq_noticia_url"),
    )
    op.create_index("ix_noticia_fuente_id", "noticia", ["fuente_id"])
    op.create_index("ix_noticia_estado", "noticia", ["estado"])


def downgrade() -> None:
    if op.get_bind().scalar(
        sa.text("SELECT EXISTS (SELECT 1 FROM evento WHERE tipo_evento_id = 'paro_movilizado')")
    ):
        raise RuntimeError(
            "No se puede revertir 0064: hay eventos con tipo 'paro_movilizado'. "
            "Reasígnelos o elimínelos antes."
        )
    op.drop_table("noticia")
    op.drop_table("fuente_medio")
    op.execute("DROP TYPE estadonoticia")
    op.execute("DELETE FROM tipo_evento WHERE codigo = 'paro_movilizado'")
    # tipoalerta keeps 'evento_medios' (Postgres cannot drop enum values).
