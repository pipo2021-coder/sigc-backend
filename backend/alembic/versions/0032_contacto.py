"""Contacts of a case: who heads or signs for its organization (analysts only, rule 3).

Revision ID: 0032
Revises: 0031
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0032"
down_revision = "0031"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "contacto",
        sa.Column(
            "id", postgresql.UUID(as_uuid=True), primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column(
            "caso_id", postgresql.UUID(as_uuid=True),
            sa.ForeignKey("caso.id", ondelete="CASCADE"), nullable=False,
        ),
        sa.Column("organizacion_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("organizacion.id")),
        sa.Column("documento_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("documento.id")),
        sa.Column("nombre", sa.Text(), nullable=False),
        sa.Column("cargo", sa.Text()),
        sa.Column("telefonos", postgresql.ARRAY(sa.Text()), nullable=False, server_default="{}"),
        sa.Column("origen", postgresql.ENUM(name="origen", create_type=False), nullable=False),
        sa.Column("calidad", postgresql.ENUM(name="calidad", create_type=False), nullable=False),
    )
    op.create_index("ix_contacto_caso_id", "contacto", ["caso_id"])


def downgrade() -> None:
    op.drop_table("contacto")
