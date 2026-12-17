"""One actor per (case, organization, role).

Revision ID: 0016
Revises: 0015
"""

from alembic import op

revision = "0016"
down_revision = "0015"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_unique_constraint(
        "uq_caso_actor", "caso_actor", ["caso_id", "organizacion_id", "rol"]
    )


def downgrade() -> None:
    op.drop_constraint("uq_caso_actor", "caso_actor")
