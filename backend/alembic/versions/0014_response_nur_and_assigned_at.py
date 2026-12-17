"""Response NUR and asignado_at backfill for items assigned before 0013

Revision ID: 0014
Revises: 0013
"""

import sqlalchemy as sa
from alembic import op

# Self-contained on purpose: migrations must not import app code.
# R8: the latest audited change of the responsible unit to the current one (what `asignar`
# writes through the ORM hook), else now(): conservative, only later documents count.
BACKFILL = """
UPDATE {tabla} t
SET asignado_at = COALESCE(
    (SELECT max(a.fecha) FROM auditoria a
     WHERE a.objeto_tipo = '{tabla}' AND a.objeto_id = t.id::text AND a.accion = 'actualizar'
       AND a.despues->>'entidad_responsable_id' = t.entidad_responsable_id::text
       AND a.antes->>'entidad_responsable_id'
           IS DISTINCT FROM a.despues->>'entidad_responsable_id'),
    now())
WHERE t.entidad_responsable_id IS NOT NULL AND t.asignado_at IS NULL
"""

revision = "0014"
down_revision = "0013"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("respuesta", sa.Column("codice_nur", sa.Text(), nullable=True))
    for tabla in ("demanda", "compromiso"):
        op.execute(BACKFILL.format(tabla=tabla))


def downgrade() -> None:
    # The asignado_at backfill is not undone: 0013's downgrade drops the column.
    op.drop_column("respuesta", "codice_nur")
