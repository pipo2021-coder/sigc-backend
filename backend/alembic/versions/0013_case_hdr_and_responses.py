"""Case HDR links, assignment timestamp, CÓDICE response fields and evaluation catalog

Revision ID: 0013
Revises: 0012
"""

import sqlalchemy as sa
from alembic import op

# Self-contained on purpose: migrations must not import app code.
BACKFILL = """
INSERT INTO caso_hdr (caso_id, fuente, nur, origen)
SELECT id, split_part(codice_expediente, ':', 1),
       substr(codice_expediente, position(':' in codice_expediente) + 1), 'codice'
FROM caso
WHERE codice_expediente ~ '^[^:]+:.+$'
ORDER BY created_at, id
ON CONFLICT (fuente, nur) DO NOTHING
"""

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "caso_hdr",
        sa.Column("id", sa.UUID(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("caso_id", sa.UUID(), nullable=False),
        sa.Column("fuente", sa.String(length=20), nullable=False),
        sa.Column("nur", sa.Text(), nullable=False),
        sa.Column("origen", sa.String(length=20), nullable=False),
        sa.ForeignKeyConstraint(
            ["caso_id"], ["caso.id"], name=op.f("fk_caso_hdr_caso_id_caso"), ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_caso_hdr")),
        sa.UniqueConstraint("fuente", "nur", name="uq_caso_hdr_fuente_nur"),
        sa.CheckConstraint("origen IN ('codice','manual','propuesta')", name=op.f("ck_caso_hdr_origen")),
    )
    op.create_index(op.f("ix_caso_hdr_caso_id"), "caso_hdr", ["caso_id"])
    op.execute(BACKFILL)
    for tabla in ("demanda", "compromiso"):
        op.add_column(tabla, sa.Column("asignado_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("respuesta", sa.Column("codice_fuente", sa.Text(), nullable=True))
    op.add_column("respuesta", sa.Column("codice_documento_id", sa.BigInteger(), nullable=True))
    op.create_index(
        "uq_respuesta_codice_demanda",
        "respuesta",
        ["codice_fuente", "codice_documento_id", "demanda_id"],
        unique=True,
        postgresql_where=sa.text("demanda_id IS NOT NULL"),
    )
    op.create_index(
        "uq_respuesta_codice_compromiso",
        "respuesta",
        ["codice_fuente", "codice_documento_id", "compromiso_id"],
        unique=True,
        postgresql_where=sa.text("compromiso_id IS NOT NULL"),
    )
    op.create_table(
        "evaluacion_respuesta",
        sa.Column("codigo", sa.String(length=50), nullable=False),
        sa.Column("nombre", sa.Text(), nullable=False),
        sa.Column("orden", sa.SmallInteger(), nullable=True),
        sa.PrimaryKeyConstraint("codigo", name=op.f("pk_evaluacion_respuesta")),
    )
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE tipoalerta ADD VALUE IF NOT EXISTS 'respondido'")


def downgrade() -> None:
    # Postgres cannot drop enum values: 'respondido' stays in tipoalerta (harmless).
    op.drop_table("evaluacion_respuesta")
    op.drop_index("uq_respuesta_codice_compromiso", table_name="respuesta")
    op.drop_index("uq_respuesta_codice_demanda", table_name="respuesta")
    op.drop_column("respuesta", "codice_documento_id")
    op.drop_column("respuesta", "codice_fuente")
    op.drop_column("compromiso", "asignado_at")
    op.drop_column("demanda", "asignado_at")
    op.drop_table("caso_hdr")
