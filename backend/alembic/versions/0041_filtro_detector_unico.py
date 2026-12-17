"""At most one pending filtro_detector proposal.

Revision ID: 0041
Revises: 0040
"""

from alembic import op

revision = "0041"
down_revision = "0040"
branch_labels = None
depends_on = None

NOMBRE = "uq_propuesta_filtro_detector_pendiente"


def upgrade() -> None:
    op.execute(
        f"CREATE UNIQUE INDEX {NOMBRE} ON propuesta (objeto_tipo) "
        "WHERE objeto_tipo = 'filtro_detector' AND estado IN ('pendiente', 'requiere_revision')"
    )


def downgrade() -> None:
    op.execute(f"DROP INDEX {NOMBRE}")
