"""Index simat_vinculo.identificador (looked up on every new principal).

Revision ID: 0043
Revises: 0042
"""

from alembic import op

revision = "0043"
down_revision = "0042"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index("ix_simat_vinculo_identificador", "simat_vinculo", ["identificador"])


def downgrade() -> None:
    op.drop_index("ix_simat_vinculo_identificador", table_name="simat_vinculo")
