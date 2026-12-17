"""Press image of a news note.

Revision ID: 0074
Revises: 0073
"""

import sqlalchemy as sa
from alembic import op

revision = "0074"
down_revision = "0073"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("noticia", sa.Column("imagen_url", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("noticia", "imagen_url")
