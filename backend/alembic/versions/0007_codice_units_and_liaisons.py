"""CÓDICE keys on entidad and required unit for liaisons

Revision ID: 0007
Revises: 0006
"""

import sqlalchemy as sa
from alembic import op

revision = '0007'
down_revision = '0006'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('entidad', sa.Column('codice_fuente', sa.Text(), nullable=True))
    op.add_column('entidad', sa.Column('codice_entidad_id', sa.Integer(), nullable=True))
    op.add_column('entidad', sa.Column('codice_oficina_id', sa.Integer(), nullable=True))
    op.create_index(
        'uq_entidad_codice_oficina', 'entidad', ['codice_fuente', 'codice_oficina_id'], unique=True
    )
    op.create_index(
        'uq_entidad_codice_raiz',
        'entidad',
        ['codice_fuente', 'codice_entidad_id'],
        unique=True,
        postgresql_where=sa.text('codice_oficina_id IS NULL'),
    )
    # Liaisons with neither unit nor institution cannot be repaired automatically: stop loudly.
    op.execute(
        """
        DO $$
        DECLARE ids text;
        BEGIN
            SELECT string_agg(id::text, ', ') INTO ids FROM usuario
            WHERE rol = 'entidad' AND entidad_id IS NULL AND institucion_id IS NULL;
            IF ids IS NOT NULL THEN
                RAISE EXCEPTION 'Hay enlaces sin unidad ni institución: %. Asígneles una institución antes de migrar.', ids;
            END IF;
        END $$
        """
    )
    # Liaisons without a unit: deactivate and park them on their institution (provisional unit),
    # which satisfies the CHECK; an inactive user sees nothing. Audited per row.
    op.execute(
        """
        WITH fixed AS (
            UPDATE usuario SET activo = false, entidad_id = institucion_id
            WHERE rol = 'entidad' AND entidad_id IS NULL
            RETURNING id, institucion_id
        )
        INSERT INTO auditoria (id, usuario_id, accion, objeto_tipo, objeto_id, antes, despues)
        SELECT gen_random_uuid(), NULL, 'desactivar', 'usuario', id::text,
               jsonb_build_object('activo', true, 'entidad_id', NULL::text),
               jsonb_build_object('activo', false, 'entidad_id', institucion_id::text,
                                  'motivo', 'enlace_sin_unidad')
        FROM fixed
        """
    )
    op.create_check_constraint(
        'ck_usuario_entidad_con_unidad', 'usuario', "rol <> 'entidad' OR entidad_id IS NOT NULL"
    )


def downgrade() -> None:
    op.drop_constraint('ck_usuario_entidad_con_unidad', 'usuario', type_='check')
    op.drop_index('uq_entidad_codice_raiz', table_name='entidad')
    op.drop_index('uq_entidad_codice_oficina', table_name='entidad')
    op.drop_column('entidad', 'codice_oficina_id')
    op.drop_column('entidad', 'codice_entidad_id')
    op.drop_column('entidad', 'codice_fuente')
