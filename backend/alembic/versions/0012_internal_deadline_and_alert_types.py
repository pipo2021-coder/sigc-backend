"""Internal deadline, assignment alert types and return-reason catalog

Revision ID: 0012
Revises: 0011
"""

import sqlalchemy as sa
from alembic import op

revision = '0012'
down_revision = '0011'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('demanda', sa.Column('plazo_interno', sa.Date(), nullable=True))
    op.add_column('compromiso', sa.Column('plazo_interno', sa.Date(), nullable=True))
    op.create_table(
        'motivo_devolucion',
        sa.Column('codigo', sa.String(length=50), nullable=False),
        sa.Column('nombre', sa.Text(), nullable=False),
        sa.Column('orden', sa.SmallInteger(), nullable=True),
        sa.PrimaryKeyConstraint('codigo', name=op.f('pk_motivo_devolucion')),
    )
    # Autocommit block: the new values cannot be used in this same transaction anyway.
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE tipoalerta ADD VALUE IF NOT EXISTS 'asignado'")
        op.execute("ALTER TYPE tipoalerta ADD VALUE IF NOT EXISTS 'devuelto'")


def downgrade() -> None:
    # Postgres cannot drop enum values: 'asignado' and 'devuelto' stay in tipoalerta (harmless).
    op.drop_table('motivo_devolucion')
    op.drop_column('compromiso', 'plazo_interno')
    op.drop_column('demanda', 'plazo_interno')
