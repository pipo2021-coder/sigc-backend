"""The 'pantalla' role (crisis-room TV login).

Revision ID: 0069
Revises: 0068
"""

from alembic import op

revision = "0069"
down_revision = "0068"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE rol ADD VALUE IF NOT EXISTS 'pantalla'")


def downgrade() -> None:
    # Postgres cannot drop enum values: 'pantalla' stays in rol (harmless).
    pass
