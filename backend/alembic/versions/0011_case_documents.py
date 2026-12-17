"""Documents linked to cases

Revision ID: 0011
Revises: 0010
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = '0011'
down_revision = '0010'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'caso_documento',
        sa.Column('caso_id', sa.UUID(), nullable=False),
        sa.Column('documento_id', sa.UUID(), nullable=False),
        sa.Column('origen', postgresql.ENUM('simat', 'prisma', 'codice', 'manual', 'ia', name='origen', create_type=False), nullable=False),
        sa.Column('id', sa.UUID(), server_default=sa.text('gen_random_uuid()'), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['caso_id'], ['caso.id'], name=op.f('fk_caso_documento_caso_id_caso'), ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['documento_id'], ['documento.id'], name=op.f('fk_caso_documento_documento_id_documento')),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_caso_documento')),
        sa.UniqueConstraint('caso_id', 'documento_id', name=op.f('uq_caso_documento_caso_id')),
    )
    op.create_index(op.f('ix_caso_documento_caso_id'), 'caso_documento', ['caso_id'])
    op.create_index(op.f('ix_caso_documento_documento_id'), 'caso_documento', ['documento_id'])


def downgrade() -> None:
    op.drop_table('caso_documento')
