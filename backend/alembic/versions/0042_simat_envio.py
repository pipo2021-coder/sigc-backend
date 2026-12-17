"""SIGC-SIMAT id correspondence, send log, and seed from migrated data.

Revision ID: 0042
Revises: 0041
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0042"
down_revision = "0041"
branch_labels = None
depends_on = None

# Copy of app.services.simat_envio._SEMBRAR (migrations must not import services).
SEMBRAR = (
    """
    INSERT INTO simat_vinculo (caso_id, objeto_tipo, objeto_id, tabla, simat_tipo, simat_id, origen)
    SELECT c.id, 'caso', c.id, 'principal',
           (SELECT NULLIF(upper(s.payload->>'tipo'), '') FROM staging_simat_caso s
             WHERE s.payload->>'id' = c.simat_id::text ORDER BY s.created_at LIMIT 1),
           c.simat_id, 'simat'
      FROM caso c WHERE c.simat_id IS NOT NULL
    ON CONFLICT DO NOTHING
    """,
    """
    INSERT INTO simat_vinculo (caso_id, objeto_tipo, objeto_id, tabla, simat_tipo, simat_id, origen)
    SELECT d.caso_id, 'demanda', d.id, 'demandapunto', NULL, d.simat_punto_id, 'simat'
      FROM demanda d WHERE d.simat_punto_id IS NOT NULL
    ON CONFLICT DO NOTHING
    """,
)


def _id_cols():
    return [
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    ]


def upgrade() -> None:
    op.create_table(
        "simat_vinculo",
        *_id_cols(),
        sa.Column("caso_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("objeto_tipo", sa.String(20), nullable=False),
        sa.Column("objeto_id", postgresql.UUID(as_uuid=True)),
        sa.Column("tabla", sa.String(30), nullable=False),
        sa.Column("simat_tipo", sa.String(20)),
        sa.Column("simat_id", sa.Integer()),
        sa.Column("identificador", sa.String(50)),
        sa.Column("origen", sa.String(10), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_simat_vinculo"),
        sa.ForeignKeyConstraint(
            ["caso_id"], ["caso.id"], name="fk_simat_vinculo_caso_id_caso", ondelete="CASCADE"
        ),
        sa.CheckConstraint("origen IN ('simat', 'sigc')", name="origen"),
    )
    op.create_index("ix_simat_vinculo_caso_id", "simat_vinculo", ["caso_id"])
    op.create_index(
        "uq_simat_vinculo_tabla",
        "simat_vinculo",
        ["tabla", "objeto_tipo", "objeto_id", "simat_tipo"],
        unique=True,
        postgresql_nulls_not_distinct=True,
    )
    op.create_index(
        "uq_simat_vinculo_tabla_simat_id",
        "simat_vinculo",
        ["tabla", "simat_id"],
        unique=True,
        postgresql_where=sa.text("simat_id IS NOT NULL"),
    )
    op.create_table(
        "sync_simat_envio",
        *_id_cols(),
        sa.Column("sync_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "fecha", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("operacion", sa.String(20), nullable=False),
        sa.Column("resultado", sa.String(10), nullable=False),
        sa.Column("detalle", postgresql.JSONB()),
        sa.PrimaryKeyConstraint("id", name="pk_sync_simat_envio"),
        sa.ForeignKeyConstraint(
            ["sync_id"],
            ["sync_simat.id"],
            name="fk_sync_simat_envio_sync_id_sync_simat",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint("resultado IN ('ok', 'reintento', 'error')", name="resultado"),
    )
    op.create_index("ix_sync_simat_envio_sync_id", "sync_simat_envio", ["sync_id"])
    for sql in SEMBRAR:
        op.execute(sql)


def downgrade() -> None:
    op.drop_table("sync_simat_envio")
    op.drop_table("simat_vinculo")
