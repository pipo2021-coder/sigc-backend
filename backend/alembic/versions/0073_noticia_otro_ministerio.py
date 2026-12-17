"""News notes that report a conflict of another ministry.

Revision ID: 0073
Revises: 0072
"""

import sqlalchemy as sa
from alembic import op

revision = "0073"
down_revision = "0072"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE estadonoticia ADD VALUE IF NOT EXISTS 'otro_ministerio'")
    op.add_column(
        "noticia",
        sa.Column("ministerio_competente", sa.String(50), sa.ForeignKey("ministerio.codigo")),
    )


def downgrade() -> None:
    # Postgres cannot drop enum values: 'otro_ministerio' stays in estadonoticia (harmless).
    op.drop_column("noticia", "ministerio_competente")
