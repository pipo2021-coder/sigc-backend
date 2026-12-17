"""Press fixes of review block 3: a failing source keeps its streak and its next retry, and a
note knows since when it waits for the detector (B3-47, B3-48, B3-54).

Revision ID: 0084
Revises: 0083
"""

import sqlalchemy as sa
from alembic import op

revision = "0084"
down_revision = "0083"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE estadonoticia ADD VALUE IF NOT EXISTS 'vencida'")
    op.add_column(
        "fuente_medio",
        sa.Column("fallos_seguidos", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column("fuente_medio", sa.Column("error_desde", sa.DateTime(timezone=True)))
    op.add_column("fuente_medio", sa.Column("reintentar_at", sa.DateTime(timezone=True)))
    op.add_column("noticia", sa.Column("en_cola_desde", sa.DateTime(timezone=True)))


def downgrade() -> None:
    # Postgres cannot drop enum values: 'vencida' stays in estadonoticia; its rows go back to
    # the state they had before this revision.
    op.execute("UPDATE noticia SET estado = 'error_ia' WHERE estado = 'vencida'")
    op.drop_column("noticia", "en_cola_desde")
    op.drop_column("fuente_medio", "reintentar_at")
    op.drop_column("fuente_medio", "error_desde")
    op.drop_column("fuente_medio", "fallos_seguidos")
