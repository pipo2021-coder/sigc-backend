"""Follow-up source/reactivation columns, new catalogs and the 'incumplido' alert type.

Revision ID: 0020
Revises: 0019
"""

import sqlalchemy as sa
from alembic import op

revision = "0020"
down_revision = "0019"
branch_labels = None
depends_on = None


def _catalogo(nombre: str) -> None:
    op.create_table(
        nombre,
        sa.Column("codigo", sa.String(length=50), nullable=False),
        sa.Column("nombre", sa.Text(), nullable=False),
        sa.Column("orden", sa.SmallInteger(), nullable=True),
        sa.PrimaryKeyConstraint("codigo", name=op.f(f"pk_{nombre}")),
    )


def upgrade() -> None:
    _catalogo("fuente_seguimiento")
    _catalogo("motivo_incumplimiento")
    op.add_column("seguimiento", sa.Column("fuente_tipo", sa.String(length=50), nullable=True))
    op.add_column(
        "seguimiento",
        sa.Column("reactiva", sa.Boolean(), server_default="false", nullable=False),
    )
    op.add_column("seguimiento", sa.Column("evento_id", sa.Uuid(), nullable=True))
    op.create_foreign_key(
        op.f("fk_seguimiento_fuente_tipo_fuente_seguimiento"),
        "seguimiento", "fuente_seguimiento", ["fuente_tipo"], ["codigo"],
    )  # fmt: skip
    op.create_foreign_key(
        op.f("fk_seguimiento_evento_id_evento"), "seguimiento", "evento", ["evento_id"], ["id"]
    )
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE tipoalerta ADD VALUE IF NOT EXISTS 'incumplido'")


def downgrade() -> None:
    # Postgres cannot drop enum values: 'incumplido' stays in tipoalerta (harmless).
    op.drop_constraint(op.f("fk_seguimiento_evento_id_evento"), "seguimiento")
    op.drop_constraint(op.f("fk_seguimiento_fuente_tipo_fuente_seguimiento"), "seguimiento")
    op.drop_column("seguimiento", "evento_id")
    op.drop_column("seguimiento", "reactiva")
    op.drop_column("seguimiento", "fuente_tipo")
    op.drop_table("motivo_incumplimiento")
    op.drop_table("fuente_seguimiento")
