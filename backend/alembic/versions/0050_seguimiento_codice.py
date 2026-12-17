"""CÓDICE route advances as seguimientos: source columns, uploaded document, dedupe indexes.

Revision ID: 0050
Revises: 0049
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "0050"
down_revision = "0049"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("seguimiento", sa.Column("codice_fuente", sa.Text()))
    op.add_column("seguimiento", sa.Column("codice_nur", sa.Text()))
    op.add_column("seguimiento", sa.Column("codice_documento_id", sa.BigInteger()))
    op.add_column("seguimiento", sa.Column("codice_paso_id", sa.BigInteger()))
    op.add_column("seguimiento", sa.Column("codice_cite", sa.Text()))
    op.add_column("seguimiento", sa.Column("documento_id", UUID(as_uuid=True)))
    op.create_foreign_key(
        "fk_seguimiento_documento_id_documento", "seguimiento", "documento",
        ["documento_id"], ["id"], ondelete="SET NULL",
    )  # fmt: skip
    for nombre, col in (("documento", "codice_documento_id"), ("paso", "codice_paso_id")):
        op.create_index(
            f"uq_seguimiento_codice_{nombre}", "seguimiento",
            ["caso_id", "codice_fuente", col], unique=True,
            postgresql_where=sa.text(f"{col} IS NOT NULL"),
        )  # fmt: skip


def downgrade() -> None:
    op.drop_index("uq_seguimiento_codice_paso", "seguimiento")
    op.drop_index("uq_seguimiento_codice_documento", "seguimiento")
    op.drop_constraint("fk_seguimiento_documento_id_documento", "seguimiento")
    for col in (
        "documento_id", "codice_cite", "codice_paso_id", "codice_documento_id", "codice_nur",
        "codice_fuente",
    ):  # fmt: skip
        op.drop_column("seguimiento", col)
