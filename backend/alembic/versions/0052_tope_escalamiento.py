"""Top-of-ladder escalation: an escalation that reaches Jefatura de Gabinete stays with that
cargo and gets daily reminders (tope_desde, ultimo_recordatorio_at), sent to the cargo's
liaison (enlace_*) when it has one.

Revision ID: 0052
Revises: 0051
"""

import sqlalchemy as sa
from alembic import op

revision = "0052"
down_revision = "0051"
branch_labels = None
depends_on = None


ESCALAMIENTO = ("tope_desde", "ultimo_recordatorio_at")
CARGO = ("enlace_nombre", "enlace_whatsapp", "enlace_email")


def upgrade() -> None:
    for col in ESCALAMIENTO:
        op.add_column("escalamiento", sa.Column(col, sa.DateTime(timezone=True)))
    for col in CARGO:
        op.add_column("cargo", sa.Column(col, sa.Text()))


def downgrade() -> None:
    for col in CARGO:
        op.drop_column("cargo", col)
    for col in ESCALAMIENTO:
        op.drop_column("escalamiento", col)
