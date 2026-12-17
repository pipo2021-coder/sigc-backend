"""Document extraction metadata and unique sha256

Revision ID: 0010
Revises: 0009
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = '0010'
down_revision = '0009'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('documento', sa.Column('extraccion', postgresql.JSONB(astext_type=sa.Text()), nullable=True))
    op.drop_index(op.f('ix_documento_sha256'), table_name='documento')
    op.create_index(op.f('ix_documento_sha256'), 'documento', ['sha256'], unique=True)


def downgrade() -> None:
    op.drop_index(op.f('ix_documento_sha256'), table_name='documento')
    op.create_index(op.f('ix_documento_sha256'), 'documento', ['sha256'], unique=False)
    op.drop_column('documento', 'extraccion')
