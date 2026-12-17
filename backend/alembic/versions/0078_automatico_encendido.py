"""Auto-apply switches start on; the sample window restarts now. Case creation still waiting
gets the `anterior` mark so it stays for a person (spec decision 6).
Revision ID: 0078
Revises: 0077
"""
from alembic import op

ANTERIORES = (
    "objeto_tipo IN ('caso_codice', 'clasificacion_caso')"
    " AND estado IN ('pendiente', 'requiere_revision') AND historica = false"
)

revision = "0078"
down_revision = "0077"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "UPDATE aprobacion_automatica SET activa = true, apagada_motivo = NULL, encendida_at = now()"
    )
    op.alter_column("aprobacion_automatica", "activa", server_default="true")
    op.execute(
        "UPDATE propuesta SET contenido = contenido || '{\"anterior\": true}'::jsonb"
        f" WHERE {ANTERIORES}"
    )


def downgrade() -> None:
    op.execute(f"UPDATE propuesta SET contenido = contenido - 'anterior' WHERE {ANTERIORES}")
    op.alter_column("aprobacion_automatica", "activa", server_default="false")
