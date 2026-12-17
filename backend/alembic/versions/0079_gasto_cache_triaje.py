"""Cache token counts on gasto_ia and the press triage verdict on noticia.
Revision ID: 0079
Revises: 0078
"""
import sqlalchemy as sa
from alembic import op

revision = "0079"
down_revision = "0078"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for col in ("cache_escritura", "cache_lectura"):
        op.add_column(
            "gasto_ia",
            sa.Column(col, sa.Integer(), nullable=False, server_default="0"),
        )
    op.add_column("noticia", sa.Column("triaje_conflicto", sa.Boolean(), nullable=True))


def downgrade() -> None:
    op.drop_column("noticia", "triaje_conflicto")
    op.drop_column("gasto_ia", "cache_lectura")
    op.drop_column("gasto_ia", "cache_escritura")
