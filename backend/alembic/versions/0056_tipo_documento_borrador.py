"""Document type 'borrador' for a unit's draft replies.

Revision ID: 0056
Revises: 0055
"""

from alembic import op

revision = "0056"
down_revision = "0055"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "INSERT INTO tipo_documento (codigo, nombre, orden) "
        "VALUES ('borrador', 'Borrador de respuesta', 5) ON CONFLICT (codigo) DO NOTHING"
    )


def downgrade() -> None:
    op.execute(
        "DELETE FROM tipo_documento WHERE codigo = 'borrador' "
        "AND NOT EXISTS (SELECT 1 FROM documento WHERE tipo = 'borrador')"
    )
