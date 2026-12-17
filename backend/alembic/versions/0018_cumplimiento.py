"""Fulfilment states: demanda cumplida / incumplida, acuerdo.es_cumplimiento.

Every demanda that was 'atendida' (closed under the old meaning) becomes 'cumplida'.

Revision ID: 0018
Revises: 0017
"""

import sqlalchemy as sa

from alembic import op

revision = "0018"
down_revision = "0017"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE estadodemanda ADD VALUE IF NOT EXISTS 'cumplida'")
        op.execute("ALTER TYPE estadodemanda ADD VALUE IF NOT EXISTS 'incumplida'")
    op.add_column(
        "acuerdo",
        sa.Column("es_cumplimiento", sa.Boolean(), server_default=sa.text("false"), nullable=False),
    )
    # Bulk SQL skips the ORM audit hook: leave one summary row (same shape as audit_bulk).
    n = op.get_bind().execute(
        sa.text("UPDATE demanda SET estado = 'cumplida' WHERE estado = 'atendida'")
    ).rowcount
    if n:
        op.get_bind().execute(
            sa.text(
                "INSERT INTO auditoria (usuario_id, accion, objeto_tipo, despues) "
                "VALUES (NULL, 'actualizar', 'demanda', CAST(:d AS jsonb))"
            ),
            {"d": f'{{"estado": "cumplida", "desde": "atendida", "cantidad": {n}}}'},
        )


def downgrade() -> None:
    # Postgres cannot drop enum values: 'cumplida'/'incumplida' stay in estadodemanda (harmless).
    op.drop_column("acuerdo", "es_cumplimiento")
