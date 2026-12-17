"""compromiso.cargo_competente_id: the unit an acta names for each commitment.

Revision ID: 0068
Revises: 0067
"""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID

from alembic import op

revision = "0068"
down_revision = "0067"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "compromiso",
        sa.Column(
            "cargo_competente_id",
            UUID(as_uuid=True),
            sa.ForeignKey("cargo.id", name="fk_compromiso_cargo_competente_id_cargo"),
        ),
    )


def downgrade() -> None:
    op.drop_column("compromiso", "cargo_competente_id")
