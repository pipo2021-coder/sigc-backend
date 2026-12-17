"""WhatsApp group for analysts (they receive every notice).

Revision ID: 0087
Revises: 0086
"""

from alembic import op

revision = "0087"
down_revision = "0086"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "INSERT INTO grupo_whatsapp (clave, tipo, nombre, activo) "
        "VALUES ('analistas', 'analistas', 'SIGC · Analistas', true) ON CONFLICT (clave) DO NOTHING"
    )


def downgrade() -> None:
    op.execute("DELETE FROM grupo_whatsapp WHERE clave = 'analistas'")
