"""Draft replies reviewed by the AI and the 'borrador_revisado' alert type.

Revision ID: 0055
Revises: 0054
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "0055"
down_revision = "0054"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE tipoalerta ADD VALUE IF NOT EXISTS 'borrador_revisado'")
    op.create_table(
        "borrador_respuesta",
        sa.Column("id", UUID(as_uuid=True), server_default=sa.func.gen_random_uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("demanda_id", UUID(as_uuid=True), nullable=False),
        sa.Column("entidad_id", UUID(as_uuid=True), nullable=False),
        sa.Column("autor_id", UUID(as_uuid=True), nullable=False),
        sa.Column("documento_id", UUID(as_uuid=True), nullable=False),
        sa.Column("comentario", sa.Text()),
        sa.Column(
            "estado",
            sa.Enum("revisando", "listo", "error", name="estadoborrador"),
            nullable=False,
        ),
        sa.Column("revision", JSONB()),
        sa.Column("version_prompt", sa.String(20)),
        sa.Column("revisado_at", sa.DateTime(timezone=True)),
        sa.ForeignKeyConstraint(
            ["demanda_id"], ["demanda.id"], name="fk_borrador_respuesta_demanda_id_demanda", ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["entidad_id"], ["entidad.id"], name="fk_borrador_respuesta_entidad_id_entidad"
        ),
        sa.ForeignKeyConstraint(
            ["autor_id"], ["usuario.id"], name="fk_borrador_respuesta_autor_id_usuario"
        ),
        sa.ForeignKeyConstraint(
            ["documento_id"], ["documento.id"], name="fk_borrador_respuesta_documento_id_documento"
        ),
        sa.PrimaryKeyConstraint("id", name="pk_borrador_respuesta"),
    )
    op.create_index("ix_borrador_respuesta_demanda_id", "borrador_respuesta", ["demanda_id"])


def downgrade() -> None:
    op.drop_table("borrador_respuesta")
    op.execute("DROP TYPE estadoborrador")
