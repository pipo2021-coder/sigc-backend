"""WhatsApp groups per entity (admin, authorities, viceministerios, desconcentradas).

Revision ID: 0086
Revises: 0085
"""

import csv
import uuid
from pathlib import Path

import sqlalchemy as sa

from alembic import op
from app.core.config import settings

revision = "0086"
down_revision = "0085"
branch_labels = None
depends_on = None


def upgrade() -> None:
    tabla = op.create_table(
        "grupo_whatsapp",
        sa.Column("id", sa.UUID, primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("clave", sa.Text, nullable=False, unique=True),
        sa.Column("tipo", sa.Text, nullable=False),
        sa.Column("nombre", sa.Text, nullable=False),
        sa.Column("jid", sa.Text),
        sa.Column("activo", sa.Boolean, nullable=False, server_default="true"),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    with (Path(settings.catalogs_dir) / "grupos_whatsapp.csv").open(encoding="utf-8") as f:
        filas = list(csv.DictReader(f))
    # the old single group becomes "autoridades" so the daily report keeps arriving
    viejo = settings.whatsapp_grupo_reportes or None
    op.bulk_insert(
        tabla,
        [
            {
                "id": uuid.uuid4(),
                "clave": r["clave"],
                "tipo": r["tipo"],
                "nombre": r["nombre"],
                "jid": viejo if r["clave"] == "autoridades" else None,
                "activo": True,
            }
            for r in filas
        ],
    )
    # WhatsApp avisos used to address a personal number; they can no longer be delivered
    op.execute(
        "UPDATE aviso SET estado = 'error', error = 'destino de WhatsApp obsoleto' "
        "WHERE canal = 'whatsapp' AND estado = 'pendiente'"
    )


def downgrade() -> None:
    op.drop_table("grupo_whatsapp")
