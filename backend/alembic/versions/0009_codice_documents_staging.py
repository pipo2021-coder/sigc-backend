"""CÓDICE document staging

Revision ID: 0009
Revises: 0008
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = '0009'
down_revision = '0008'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'staging_codice_documento',
        sa.Column('evaluacion', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column('archivo', sa.Text(), nullable=False),
        sa.Column('id_fuente', sa.Text(), nullable=True),
        sa.Column('payload', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column('hash_registro', sa.String(length=64), nullable=False),
        sa.Column('id', sa.UUID(), server_default=sa.text('gen_random_uuid()'), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_staging_codice_documento')),
        sa.UniqueConstraint('archivo', 'id_fuente', name=op.f('uq_staging_codice_documento_archivo')),
    )
    op.create_index(
        op.f('ix_staging_codice_documento_id_fuente'), 'staging_codice_documento', ['id_fuente']
    )


def downgrade() -> None:
    op.drop_table('staging_codice_documento')
