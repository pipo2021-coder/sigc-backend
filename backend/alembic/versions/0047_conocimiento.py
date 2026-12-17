"""Shared research memory ('conocimiento').

Revision ID: 0047
Revises: 0046
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY, ENUM, JSONB, UUID

revision = "0047"
down_revision = "0046"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "conocimiento",
        sa.Column(
            "id", UUID(as_uuid=True), server_default=sa.func.gen_random_uuid(), nullable=False
        ),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("origen", ENUM(name="origen", create_type=False), nullable=False),
        sa.Column("calidad", ENUM(name="calidad", create_type=False), nullable=False),
        sa.Column("tipo", sa.Text(), nullable=False),
        sa.Column("nombre", sa.Text(), nullable=False),
        sa.Column("clave", sa.Text(), nullable=False),
        sa.Column("alias", ARRAY(sa.Text()), nullable=False),
        sa.Column("resumen", sa.Text()),
        sa.Column("datos", JSONB(), nullable=False),
        sa.Column("fuentes", JSONB(), nullable=False),
        sa.Column("confianza", sa.Float()),
        sa.Column("pais", sa.Text()),
        sa.Column("departamento", sa.Text()),
        sa.Column("estado", sa.Text(), nullable=False),
        sa.Column("intentos", sa.Integer(), nullable=False),
        sa.Column("investigado_at", sa.DateTime(timezone=True)),
        sa.Column("vence_at", sa.DateTime(timezone=True)),
        sa.Column("campos_corregidos", ARRAY(sa.Text()), nullable=False),
        sa.Column("organizacion_id", UUID(as_uuid=True)),
        sa.Column("persona_id", UUID(as_uuid=True)),
        sa.ForeignKeyConstraint(
            ["organizacion_id"],
            ["organizacion.id"],
            name="fk_conocimiento_organizacion_id_organizacion",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_conocimiento"),
        sa.UniqueConstraint("tipo", "clave", name="uq_conocimiento_tipo"),
    )
    op.create_index("ix_conocimiento_clave", "conocimiento", ["clave"])


def downgrade() -> None:
    op.drop_table("conocimiento")
