"""initial

Revision ID: 0001
Revises: 
"""

import geoalchemy2
import pgvector.sqlalchemy
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql
revision = '0001'
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    for ext in ("postgis", "vector", "pg_trgm"):
        op.execute(f"CREATE EXTENSION IF NOT EXISTS {ext}")
    op.create_table('alerta',
    sa.Column('tipo', sa.Enum('por_vencer', 'vencido', name='tipoalerta'), nullable=False),
    sa.Column('nivel', sa.Enum('info', 'advertencia', 'critica', name='nivelalerta'), nullable=False),
    sa.Column('objeto_tipo', sa.String(length=50), nullable=False),
    sa.Column('objeto_id', sa.UUID(), nullable=False),
    sa.Column('destinatarios', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('enviada_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('leida_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('id', sa.UUID(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_alerta'))
    )
    op.create_index(op.f('ix_alerta_objeto_id'), 'alerta', ['objeto_id'], unique=False)
    op.create_table('entidad',
    sa.Column('nombre', sa.Text(), nullable=False),
    sa.Column('sigla', sa.Text(), nullable=True),
    sa.Column('nivel', sa.Enum('municipal', 'departamental', 'nacional', name='alcance'), nullable=False),
    sa.Column('padre_id', sa.UUID(), nullable=True),
    sa.Column('competencias', sa.Text(), nullable=True),
    sa.Column('vigente', sa.Boolean(), nullable=False),
    sa.Column('id', sa.UUID(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('origen', sa.Enum('simat', 'prisma', 'codice', 'manual', 'ia', name='origen'), nullable=False),
    sa.Column('calidad', sa.Enum('original', 'corregido_ia', 'validado', name='calidad'), nullable=False),
    sa.ForeignKeyConstraint(['padre_id'], ['entidad.id'], name=op.f('fk_entidad_padre_id_entidad')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_entidad'))
    )
    op.create_table('estado_caso',
    sa.Column('codigo', sa.String(length=50), nullable=False),
    sa.Column('nombre', sa.Text(), nullable=False),
    sa.Column('orden', sa.SmallInteger(), nullable=True),
    sa.PrimaryKeyConstraint('codigo', name=op.f('pk_estado_caso'))
    )
    op.create_table('fase',
    sa.Column('codigo', sa.String(length=50), nullable=False),
    sa.Column('nombre', sa.Text(), nullable=False),
    sa.Column('orden', sa.SmallInteger(), nullable=True),
    sa.PrimaryKeyConstraint('codigo', name=op.f('pk_fase'))
    )
    op.create_table('medida_presion',
    sa.Column('codigo', sa.String(length=50), nullable=False),
    sa.Column('nombre', sa.Text(), nullable=False),
    sa.Column('orden', sa.SmallInteger(), nullable=True),
    sa.PrimaryKeyConstraint('codigo', name=op.f('pk_medida_presion'))
    )
    op.create_table('municipio',
    sa.Column('codigo_ine', sa.String(length=6), nullable=False),
    sa.Column('nombre', sa.Text(), nullable=False),
    sa.Column('departamento', sa.Text(), nullable=False),
    sa.Column('geom', geoalchemy2.types.Geometry(geometry_type='MULTIPOLYGON', srid=4326, from_text='ST_GeomFromEWKT', name='geometry'), nullable=True),
    sa.PrimaryKeyConstraint('codigo_ine', name=op.f('pk_municipio'))
    )
    op.create_index(op.f('ix_municipio_departamento'), 'municipio', ['departamento'], unique=False)
    op.create_table('sector',
    sa.Column('codigo', sa.String(length=50), nullable=False),
    sa.Column('nombre', sa.Text(), nullable=False),
    sa.Column('orden', sa.SmallInteger(), nullable=True),
    sa.PrimaryKeyConstraint('codigo', name=op.f('pk_sector'))
    )
    op.create_table('staging_prisma_proyecto',
    sa.Column('archivo', sa.Text(), nullable=False),
    sa.Column('id_fuente', sa.Text(), nullable=True),
    sa.Column('payload', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('hash_registro', sa.String(length=64), nullable=False),
    sa.Column('id', sa.UUID(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_staging_prisma_proyecto')),
    sa.UniqueConstraint('hash_registro', name=op.f('uq_staging_prisma_proyecto_hash_registro'))
    )
    op.create_index(op.f('ix_staging_prisma_proyecto_id_fuente'), 'staging_prisma_proyecto', ['id_fuente'], unique=False)
    op.create_table('staging_simat_caso',
    sa.Column('archivo', sa.Text(), nullable=False),
    sa.Column('id_fuente', sa.Text(), nullable=True),
    sa.Column('payload', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('hash_registro', sa.String(length=64), nullable=False),
    sa.Column('id', sa.UUID(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_staging_simat_caso')),
    sa.UniqueConstraint('hash_registro', name=op.f('uq_staging_simat_caso_hash_registro'))
    )
    op.create_index(op.f('ix_staging_simat_caso_id_fuente'), 'staging_simat_caso', ['id_fuente'], unique=False)
    op.create_table('staging_simat_punto',
    sa.Column('archivo', sa.Text(), nullable=False),
    sa.Column('id_fuente', sa.Text(), nullable=True),
    sa.Column('payload', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('hash_registro', sa.String(length=64), nullable=False),
    sa.Column('id', sa.UUID(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_staging_simat_punto')),
    sa.UniqueConstraint('hash_registro', name=op.f('uq_staging_simat_punto_hash_registro'))
    )
    op.create_index(op.f('ix_staging_simat_punto_id_fuente'), 'staging_simat_punto', ['id_fuente'], unique=False)
    op.create_table('staging_simat_seguimiento',
    sa.Column('archivo', sa.Text(), nullable=False),
    sa.Column('id_fuente', sa.Text(), nullable=True),
    sa.Column('payload', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('hash_registro', sa.String(length=64), nullable=False),
    sa.Column('id', sa.UUID(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_staging_simat_seguimiento')),
    sa.UniqueConstraint('hash_registro', name=op.f('uq_staging_simat_seguimiento_hash_registro'))
    )
    op.create_index(op.f('ix_staging_simat_seguimiento_id_fuente'), 'staging_simat_seguimiento', ['id_fuente'], unique=False)
    op.create_table('sync_simat',
    sa.Column('objeto_tipo', sa.String(length=50), nullable=False),
    sa.Column('objeto_id', sa.UUID(), nullable=False),
    sa.Column('operacion', sa.String(length=20), nullable=False),
    sa.Column('payload', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('estado', sa.Enum('pendiente', 'enviado', 'error', name='estadosync'), nullable=False),
    sa.Column('intentos', sa.SmallInteger(), nullable=False),
    sa.Column('ultima_respuesta', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    sa.Column('simat_id', sa.Integer(), nullable=True),
    sa.Column('id', sa.UUID(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_sync_simat'))
    )
    op.create_index(op.f('ix_sync_simat_estado'), 'sync_simat', ['estado'], unique=False)
    op.create_index(op.f('ix_sync_simat_objeto_id'), 'sync_simat', ['objeto_id'], unique=False)
    op.create_table('tendencia',
    sa.Column('codigo', sa.String(length=50), nullable=False),
    sa.Column('nombre', sa.Text(), nullable=False),
    sa.Column('orden', sa.SmallInteger(), nullable=True),
    sa.PrimaryKeyConstraint('codigo', name=op.f('pk_tendencia'))
    )
    op.create_table('tipo_documento',
    sa.Column('codigo', sa.String(length=50), nullable=False),
    sa.Column('nombre', sa.Text(), nullable=False),
    sa.Column('orden', sa.SmallInteger(), nullable=True),
    sa.PrimaryKeyConstraint('codigo', name=op.f('pk_tipo_documento'))
    )
    op.create_table('tipo_evento',
    sa.Column('codigo', sa.String(length=50), nullable=False),
    sa.Column('nombre', sa.Text(), nullable=False),
    sa.Column('orden', sa.SmallInteger(), nullable=True),
    sa.PrimaryKeyConstraint('codigo', name=op.f('pk_tipo_evento'))
    )
    op.create_table('tipo_organizacion',
    sa.Column('codigo', sa.String(length=50), nullable=False),
    sa.Column('nombre', sa.Text(), nullable=False),
    sa.Column('orden', sa.SmallInteger(), nullable=True),
    sa.PrimaryKeyConstraint('codigo', name=op.f('pk_tipo_organizacion'))
    )
    op.create_table('caso',
    sa.Column('codigo', sa.String(length=16), nullable=False),
    sa.Column('tipo_origen', sa.Enum('pliego', 'acuerdo', 'conflicto', name='tipoorigen'), nullable=False),
    sa.Column('titulo', sa.Text(), nullable=False),
    sa.Column('descripcion', sa.Text(), nullable=True),
    sa.Column('detalle', sa.Text(), nullable=True),
    sa.Column('fase', sa.String(length=50), nullable=True),
    sa.Column('tendencia', sa.String(length=50), nullable=True),
    sa.Column('riesgo_calculado', sa.Float(), nullable=True),
    sa.Column('riesgo_manual', sa.Float(), nullable=True),
    sa.Column('motivo_riesgo_manual', sa.Text(), nullable=True),
    sa.Column('estado', sa.String(length=50), nullable=False),
    sa.Column('sector_id', sa.String(length=50), nullable=True),
    sa.Column('municipio_ine', sa.String(length=6), nullable=True),
    sa.Column('alcance', sa.Enum('municipal', 'departamental', 'nacional', name='alcance'), nullable=False),
    sa.Column('institucion_propietaria_id', sa.UUID(), nullable=False),
    sa.Column('fecha_inicio', sa.Date(), nullable=True),
    sa.Column('simat_id', sa.Integer(), nullable=True),
    sa.Column('codice_expediente', sa.Text(), nullable=True),
    sa.Column('id', sa.UUID(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('origen', sa.Enum('simat', 'prisma', 'codice', 'manual', 'ia', name='origen'), nullable=False),
    sa.Column('calidad', sa.Enum('original', 'corregido_ia', 'validado', name='calidad'), nullable=False),
    sa.ForeignKeyConstraint(['estado'], ['estado_caso.codigo'], name=op.f('fk_caso_estado_estado_caso')),
    sa.ForeignKeyConstraint(['fase'], ['fase.codigo'], name=op.f('fk_caso_fase_fase')),
    sa.ForeignKeyConstraint(['institucion_propietaria_id'], ['entidad.id'], name=op.f('fk_caso_institucion_propietaria_id_entidad')),
    sa.ForeignKeyConstraint(['municipio_ine'], ['municipio.codigo_ine'], name=op.f('fk_caso_municipio_ine_municipio')),
    sa.ForeignKeyConstraint(['sector_id'], ['sector.codigo'], name=op.f('fk_caso_sector_id_sector')),
    sa.ForeignKeyConstraint(['tendencia'], ['tendencia.codigo'], name=op.f('fk_caso_tendencia_tendencia')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_caso')),
    sa.UniqueConstraint('codigo', name=op.f('uq_caso_codigo')),
    sa.UniqueConstraint('simat_id', name=op.f('uq_caso_simat_id'))
    )
    op.create_index(op.f('ix_caso_estado'), 'caso', ['estado'], unique=False)
    op.create_index(op.f('ix_caso_institucion_propietaria_id'), 'caso', ['institucion_propietaria_id'], unique=False)
    op.create_index(op.f('ix_caso_municipio_ine'), 'caso', ['municipio_ine'], unique=False)
    op.create_table('documento',
    sa.Column('tipo', sa.String(length=50), nullable=False),
    sa.Column('archivo_path', sa.Text(), nullable=False),
    sa.Column('texto_extraido', sa.Text(), nullable=True),
    sa.Column('sha256', sa.String(length=64), nullable=False),
    sa.Column('id', sa.UUID(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.ForeignKeyConstraint(['tipo'], ['tipo_documento.codigo'], name=op.f('fk_documento_tipo_tipo_documento')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_documento'))
    )
    op.create_index(op.f('ix_documento_sha256'), 'documento', ['sha256'], unique=False)
    op.create_table('organizacion',
    sa.Column('nombre_normalizado', sa.Text(), nullable=False),
    sa.Column('sigla', sa.Text(), nullable=True),
    sa.Column('alias', postgresql.ARRAY(sa.Text()), nullable=False),
    sa.Column('tipo', sa.String(length=50), nullable=True),
    sa.Column('alcance', sa.Enum('municipal', 'departamental', 'nacional', name='alcance'), nullable=True),
    sa.Column('municipio_ine', sa.String(length=6), nullable=True),
    sa.Column('embedding', pgvector.sqlalchemy.vector.VECTOR(dim=1024), nullable=True),
    sa.Column('id', sa.UUID(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('origen', sa.Enum('simat', 'prisma', 'codice', 'manual', 'ia', name='origen'), nullable=False),
    sa.Column('calidad', sa.Enum('original', 'corregido_ia', 'validado', name='calidad'), nullable=False),
    sa.ForeignKeyConstraint(['municipio_ine'], ['municipio.codigo_ine'], name=op.f('fk_organizacion_municipio_ine_municipio')),
    sa.ForeignKeyConstraint(['tipo'], ['tipo_organizacion.codigo'], name=op.f('fk_organizacion_tipo_tipo_organizacion')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_organizacion'))
    )
    op.create_index(op.f('ix_organizacion_nombre_normalizado'), 'organizacion', ['nombre_normalizado'], unique=False)
    op.create_table('proyecto',
    sa.Column('prisma_id', sa.Integer(), nullable=False),
    sa.Column('sisin', sa.Text(), nullable=True),
    sa.Column('nombre', sa.Text(), nullable=False),
    sa.Column('objeto', sa.Text(), nullable=True),
    sa.Column('sector', sa.Text(), nullable=True),
    sa.Column('subsector', sa.Text(), nullable=True),
    sa.Column('programa', sa.Text(), nullable=True),
    sa.Column('municipio_ine', sa.String(length=6), nullable=True),
    sa.Column('comunidades', sa.Text(), nullable=True),
    sa.Column('avance_fisico', sa.Numeric(precision=7, scale=2), nullable=True),
    sa.Column('avance_financiero', sa.Numeric(precision=7, scale=2), nullable=True),
    sa.Column('estado', sa.Text(), nullable=True),
    sa.Column('fecha_inicio', sa.Date(), nullable=True),
    sa.Column('fecha_conclusion', sa.Date(), nullable=True),
    sa.Column('inversion_total', sa.Numeric(precision=16, scale=2), nullable=True),
    sa.Column('entidad_ejecutora', sa.Text(), nullable=True),
    sa.Column('viceministerio', sa.Text(), nullable=True),
    sa.Column('beneficiarios', sa.Integer(), nullable=True),
    sa.Column('flags_calidad', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    sa.Column('hash_registro', sa.String(length=64), nullable=True),
    sa.Column('embedding', pgvector.sqlalchemy.vector.VECTOR(dim=1024), nullable=True),
    sa.Column('id', sa.UUID(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('origen', sa.Enum('simat', 'prisma', 'codice', 'manual', 'ia', name='origen'), nullable=False),
    sa.Column('calidad', sa.Enum('original', 'corregido_ia', 'validado', name='calidad'), nullable=False),
    sa.ForeignKeyConstraint(['municipio_ine'], ['municipio.codigo_ine'], name=op.f('fk_proyecto_municipio_ine_municipio')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_proyecto')),
    sa.UniqueConstraint('prisma_id', name=op.f('uq_proyecto_prisma_id'))
    )
    op.create_index(op.f('ix_proyecto_municipio_ine'), 'proyecto', ['municipio_ine'], unique=False)
    op.create_table('usuario',
    sa.Column('email', sa.Text(), nullable=False),
    sa.Column('nombre', sa.Text(), nullable=False),
    sa.Column('password_hash', sa.Text(), nullable=True),
    sa.Column('rol', sa.Enum('admin', 'analista', 'autoridad', 'entidad', 'consulta', name='rol'), nullable=False),
    sa.Column('institucion_id', sa.UUID(), nullable=True),
    sa.Column('entidad_id', sa.UUID(), nullable=True),
    sa.Column('activo', sa.Boolean(), nullable=False),
    sa.Column('intentos_fallidos', sa.SmallInteger(), nullable=False),
    sa.Column('bloqueado_hasta', sa.DateTime(timezone=True), nullable=True),
    sa.Column('id', sa.UUID(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.ForeignKeyConstraint(['entidad_id'], ['entidad.id'], name=op.f('fk_usuario_entidad_id_entidad')),
    sa.ForeignKeyConstraint(['institucion_id'], ['entidad.id'], name=op.f('fk_usuario_institucion_id_entidad')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_usuario')),
    sa.UniqueConstraint('email', name=op.f('uq_usuario_email'))
    )
    op.create_index(op.f('ix_usuario_institucion_id'), 'usuario', ['institucion_id'], unique=False)
    op.create_table('acuerdo',
    sa.Column('caso_id', sa.UUID(), nullable=False),
    sa.Column('fecha_firma', sa.Date(), nullable=True),
    sa.Column('lugar', sa.Text(), nullable=True),
    sa.Column('documento_id', sa.UUID(), nullable=True),
    sa.Column('id', sa.UUID(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('origen', sa.Enum('simat', 'prisma', 'codice', 'manual', 'ia', name='origen'), nullable=False),
    sa.Column('calidad', sa.Enum('original', 'corregido_ia', 'validado', name='calidad'), nullable=False),
    sa.ForeignKeyConstraint(['caso_id'], ['caso.id'], name=op.f('fk_acuerdo_caso_id_caso'), ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['documento_id'], ['documento.id'], name=op.f('fk_acuerdo_documento_id_documento')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_acuerdo'))
    )
    op.create_index(op.f('ix_acuerdo_caso_id'), 'acuerdo', ['caso_id'], unique=False)
    op.create_table('auditoria',
    sa.Column('usuario_id', sa.UUID(), nullable=True),
    sa.Column('accion', sa.String(length=20), nullable=False),
    sa.Column('objeto_tipo', sa.String(length=50), nullable=False),
    sa.Column('objeto_id', sa.String(length=64), nullable=True),
    sa.Column('antes', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    sa.Column('despues', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    sa.Column('fecha', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('id', sa.UUID(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.ForeignKeyConstraint(['usuario_id'], ['usuario.id'], name=op.f('fk_auditoria_usuario_id_usuario')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_auditoria'))
    )
    op.create_index(op.f('ix_auditoria_objeto_id'), 'auditoria', ['objeto_id'], unique=False)
    op.create_index(op.f('ix_auditoria_usuario_id'), 'auditoria', ['usuario_id'], unique=False)
    op.create_table('caso_actor',
    sa.Column('caso_id', sa.UUID(), nullable=False),
    sa.Column('organizacion_id', sa.UUID(), nullable=False),
    sa.Column('rol', sa.Enum('demandante', 'demandado', name='rolactor'), nullable=False),
    sa.Column('id', sa.UUID(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.ForeignKeyConstraint(['caso_id'], ['caso.id'], name=op.f('fk_caso_actor_caso_id_caso'), ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['organizacion_id'], ['organizacion.id'], name=op.f('fk_caso_actor_organizacion_id_organizacion')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_caso_actor'))
    )
    op.create_index(op.f('ix_caso_actor_caso_id'), 'caso_actor', ['caso_id'], unique=False)
    op.create_index(op.f('ix_caso_actor_organizacion_id'), 'caso_actor', ['organizacion_id'], unique=False)
    op.create_table('demanda',
    sa.Column('caso_id', sa.UUID(), nullable=False),
    sa.Column('numero', sa.Integer(), nullable=False),
    sa.Column('texto', sa.Text(), nullable=False),
    sa.Column('sector_id', sa.String(length=50), nullable=True),
    sa.Column('entidad_responsable_id', sa.UUID(), nullable=True),
    sa.Column('base_legal', sa.Text(), nullable=True),
    sa.Column('plazo', sa.Date(), nullable=True),
    sa.Column('estado', sa.Enum('pendiente', 'en_atencion', 'atendida', 'rechazada', name='estadodemanda'), nullable=False),
    sa.Column('fecha_atencion', sa.Date(), nullable=True),
    sa.Column('simat_punto_id', sa.Integer(), nullable=True),
    sa.Column('id', sa.UUID(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('origen', sa.Enum('simat', 'prisma', 'codice', 'manual', 'ia', name='origen'), nullable=False),
    sa.Column('calidad', sa.Enum('original', 'corregido_ia', 'validado', name='calidad'), nullable=False),
    sa.ForeignKeyConstraint(['caso_id'], ['caso.id'], name=op.f('fk_demanda_caso_id_caso'), ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['entidad_responsable_id'], ['entidad.id'], name=op.f('fk_demanda_entidad_responsable_id_entidad')),
    sa.ForeignKeyConstraint(['sector_id'], ['sector.codigo'], name=op.f('fk_demanda_sector_id_sector')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_demanda')),
    sa.UniqueConstraint('simat_punto_id', name=op.f('uq_demanda_simat_punto_id'))
    )
    op.create_index(op.f('ix_demanda_caso_id'), 'demanda', ['caso_id'], unique=False)
    op.create_index(op.f('ix_demanda_entidad_responsable_id'), 'demanda', ['entidad_responsable_id'], unique=False)
    op.create_index(op.f('ix_demanda_plazo'), 'demanda', ['plazo'], unique=False)
    op.create_table('evento',
    sa.Column('caso_id', sa.UUID(), nullable=True),
    sa.Column('tipo_evento_id', sa.String(length=50), nullable=False),
    sa.Column('estado', sa.Enum('anunciado', 'activo', 'intermitente', 'levantado', name='estadoevento'), nullable=False),
    sa.Column('inicio', sa.DateTime(timezone=True), nullable=True),
    sa.Column('fin', sa.DateTime(timezone=True), nullable=True),
    sa.Column('municipio_ine', sa.String(length=6), nullable=True),
    sa.Column('ruta', sa.Text(), nullable=True),
    sa.Column('progresiva_km', sa.Numeric(precision=8, scale=3), nullable=True),
    sa.Column('geom', geoalchemy2.types.Geometry(geometry_type='POINT', srid=4326, from_text='ST_GeomFromEWKT', name='geometry'), nullable=True),
    sa.Column('fuentes', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    sa.Column('id', sa.UUID(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('origen', sa.Enum('simat', 'prisma', 'codice', 'manual', 'ia', name='origen'), nullable=False),
    sa.Column('calidad', sa.Enum('original', 'corregido_ia', 'validado', name='calidad'), nullable=False),
    sa.ForeignKeyConstraint(['caso_id'], ['caso.id'], name=op.f('fk_evento_caso_id_caso')),
    sa.ForeignKeyConstraint(['municipio_ine'], ['municipio.codigo_ine'], name=op.f('fk_evento_municipio_ine_municipio')),
    sa.ForeignKeyConstraint(['tipo_evento_id'], ['tipo_evento.codigo'], name=op.f('fk_evento_tipo_evento_id_tipo_evento')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_evento'))
    )
    op.create_index(op.f('ix_evento_caso_id'), 'evento', ['caso_id'], unique=False)
    op.create_table('propuesta',
    sa.Column('agente', sa.String(length=50), nullable=False),
    sa.Column('version_prompt', sa.String(length=20), nullable=True),
    sa.Column('objeto_tipo', sa.String(length=50), nullable=False),
    sa.Column('objeto_id', sa.UUID(), nullable=True),
    sa.Column('contenido', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('confianza', sa.Float(), nullable=True),
    sa.Column('justificacion', sa.Text(), nullable=True),
    sa.Column('estado', sa.Enum('pendiente', 'aprobada', 'corregida', 'rechazada', 'requiere_revision', name='estadopropuesta'), nullable=False),
    sa.Column('revisor_id', sa.UUID(), nullable=True),
    sa.Column('correccion', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    sa.Column('motivo', sa.Text(), nullable=True),
    sa.Column('revisado_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('id', sa.UUID(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.ForeignKeyConstraint(['revisor_id'], ['usuario.id'], name=op.f('fk_propuesta_revisor_id_usuario')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_propuesta'))
    )
    op.create_index(op.f('ix_propuesta_agente'), 'propuesta', ['agente'], unique=False)
    op.create_index(op.f('ix_propuesta_estado'), 'propuesta', ['estado'], unique=False)
    op.create_index(op.f('ix_propuesta_objeto_id'), 'propuesta', ['objeto_id'], unique=False)
    op.create_table('seguimiento',
    sa.Column('caso_id', sa.UUID(), nullable=False),
    sa.Column('fecha', sa.Date(), nullable=True),
    sa.Column('situacion', sa.Text(), nullable=True),
    sa.Column('fase', sa.String(length=50), nullable=True),
    sa.Column('tendencia', sa.String(length=50), nullable=True),
    sa.Column('medida_presion_id', sa.String(length=50), nullable=True),
    sa.Column('fuente', sa.Text(), nullable=True),
    sa.Column('fecha_dudosa', sa.Boolean(), nullable=False),
    sa.Column('autor_id', sa.UUID(), nullable=True),
    sa.Column('id', sa.UUID(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('origen', sa.Enum('simat', 'prisma', 'codice', 'manual', 'ia', name='origen'), nullable=False),
    sa.Column('calidad', sa.Enum('original', 'corregido_ia', 'validado', name='calidad'), nullable=False),
    sa.ForeignKeyConstraint(['autor_id'], ['usuario.id'], name=op.f('fk_seguimiento_autor_id_usuario')),
    sa.ForeignKeyConstraint(['caso_id'], ['caso.id'], name=op.f('fk_seguimiento_caso_id_caso'), ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['fase'], ['fase.codigo'], name=op.f('fk_seguimiento_fase_fase')),
    sa.ForeignKeyConstraint(['medida_presion_id'], ['medida_presion.codigo'], name=op.f('fk_seguimiento_medida_presion_id_medida_presion')),
    sa.ForeignKeyConstraint(['tendencia'], ['tendencia.codigo'], name=op.f('fk_seguimiento_tendencia_tendencia')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_seguimiento'))
    )
    op.create_index(op.f('ix_seguimiento_caso_id'), 'seguimiento', ['caso_id'], unique=False)
    op.create_table('compromiso',
    sa.Column('acuerdo_id', sa.UUID(), nullable=False),
    sa.Column('demanda_id', sa.UUID(), nullable=True),
    sa.Column('texto', sa.Text(), nullable=False),
    sa.Column('entidad_responsable_id', sa.UUID(), nullable=True),
    sa.Column('fecha_limite', sa.Date(), nullable=True),
    sa.Column('estado', sa.Enum('pendiente', 'en_cumplimiento', 'cumplido', 'incumplido', name='estadocompromiso'), nullable=False),
    sa.Column('evidencia_documento_id', sa.UUID(), nullable=True),
    sa.Column('id', sa.UUID(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('origen', sa.Enum('simat', 'prisma', 'codice', 'manual', 'ia', name='origen'), nullable=False),
    sa.Column('calidad', sa.Enum('original', 'corregido_ia', 'validado', name='calidad'), nullable=False),
    sa.ForeignKeyConstraint(['acuerdo_id'], ['acuerdo.id'], name=op.f('fk_compromiso_acuerdo_id_acuerdo'), ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['demanda_id'], ['demanda.id'], name=op.f('fk_compromiso_demanda_id_demanda')),
    sa.ForeignKeyConstraint(['entidad_responsable_id'], ['entidad.id'], name=op.f('fk_compromiso_entidad_responsable_id_entidad')),
    sa.ForeignKeyConstraint(['evidencia_documento_id'], ['documento.id'], name=op.f('fk_compromiso_evidencia_documento_id_documento')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_compromiso'))
    )
    op.create_index(op.f('ix_compromiso_acuerdo_id'), 'compromiso', ['acuerdo_id'], unique=False)
    op.create_index(op.f('ix_compromiso_entidad_responsable_id'), 'compromiso', ['entidad_responsable_id'], unique=False)
    op.create_index(op.f('ix_compromiso_fecha_limite'), 'compromiso', ['fecha_limite'], unique=False)
    op.create_table('respuesta',
    sa.Column('demanda_id', sa.UUID(), nullable=True),
    sa.Column('compromiso_id', sa.UUID(), nullable=True),
    sa.Column('entidad_id', sa.UUID(), nullable=True),
    sa.Column('fecha', sa.Date(), nullable=True),
    sa.Column('documento_id', sa.UUID(), nullable=True),
    sa.Column('cite', sa.Text(), nullable=True),
    sa.Column('evaluacion', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    sa.Column('id', sa.UUID(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('origen', sa.Enum('simat', 'prisma', 'codice', 'manual', 'ia', name='origen'), nullable=False),
    sa.Column('calidad', sa.Enum('original', 'corregido_ia', 'validado', name='calidad'), nullable=False),
    sa.CheckConstraint('(demanda_id IS NULL) <> (compromiso_id IS NULL)', name=op.f('ck_respuesta_demanda_o_compromiso')),
    sa.ForeignKeyConstraint(['compromiso_id'], ['compromiso.id'], name=op.f('fk_respuesta_compromiso_id_compromiso')),
    sa.ForeignKeyConstraint(['demanda_id'], ['demanda.id'], name=op.f('fk_respuesta_demanda_id_demanda')),
    sa.ForeignKeyConstraint(['documento_id'], ['documento.id'], name=op.f('fk_respuesta_documento_id_documento')),
    sa.ForeignKeyConstraint(['entidad_id'], ['entidad.id'], name=op.f('fk_respuesta_entidad_id_entidad')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_respuesta'))
    )
    op.create_index(op.f('ix_respuesta_compromiso_id'), 'respuesta', ['compromiso_id'], unique=False)
    op.create_index(op.f('ix_respuesta_demanda_id'), 'respuesta', ['demanda_id'], unique=False)


def downgrade() -> None:
    op.drop_index(op.f('ix_respuesta_demanda_id'), table_name='respuesta')
    op.drop_index(op.f('ix_respuesta_compromiso_id'), table_name='respuesta')
    op.drop_table('respuesta')
    op.drop_index(op.f('ix_compromiso_fecha_limite'), table_name='compromiso')
    op.drop_index(op.f('ix_compromiso_entidad_responsable_id'), table_name='compromiso')
    op.drop_index(op.f('ix_compromiso_acuerdo_id'), table_name='compromiso')
    op.drop_table('compromiso')
    op.drop_index(op.f('ix_seguimiento_caso_id'), table_name='seguimiento')
    op.drop_table('seguimiento')
    op.drop_index(op.f('ix_propuesta_objeto_id'), table_name='propuesta')
    op.drop_index(op.f('ix_propuesta_estado'), table_name='propuesta')
    op.drop_index(op.f('ix_propuesta_agente'), table_name='propuesta')
    op.drop_table('propuesta')
    op.drop_index(op.f('ix_evento_caso_id'), table_name='evento')
    op.drop_table('evento')
    op.drop_index(op.f('ix_demanda_plazo'), table_name='demanda')
    op.drop_index(op.f('ix_demanda_entidad_responsable_id'), table_name='demanda')
    op.drop_index(op.f('ix_demanda_caso_id'), table_name='demanda')
    op.drop_table('demanda')
    op.drop_index(op.f('ix_caso_actor_organizacion_id'), table_name='caso_actor')
    op.drop_index(op.f('ix_caso_actor_caso_id'), table_name='caso_actor')
    op.drop_table('caso_actor')
    op.drop_index(op.f('ix_auditoria_usuario_id'), table_name='auditoria')
    op.drop_index(op.f('ix_auditoria_objeto_id'), table_name='auditoria')
    op.drop_table('auditoria')
    op.drop_index(op.f('ix_acuerdo_caso_id'), table_name='acuerdo')
    op.drop_table('acuerdo')
    op.drop_index(op.f('ix_usuario_institucion_id'), table_name='usuario')
    op.drop_table('usuario')
    op.drop_index(op.f('ix_proyecto_municipio_ine'), table_name='proyecto')
    op.drop_table('proyecto')
    op.drop_index(op.f('ix_organizacion_nombre_normalizado'), table_name='organizacion')
    op.drop_table('organizacion')
    op.drop_index(op.f('ix_documento_sha256'), table_name='documento')
    op.drop_table('documento')
    op.drop_index(op.f('ix_caso_municipio_ine'), table_name='caso')
    op.drop_index(op.f('ix_caso_institucion_propietaria_id'), table_name='caso')
    op.drop_index(op.f('ix_caso_estado'), table_name='caso')
    op.drop_table('caso')
    op.drop_table('tipo_organizacion')
    op.drop_table('tipo_evento')
    op.drop_table('tipo_documento')
    op.drop_table('tendencia')
    op.drop_index(op.f('ix_sync_simat_objeto_id'), table_name='sync_simat')
    op.drop_index(op.f('ix_sync_simat_estado'), table_name='sync_simat')
    op.drop_table('sync_simat')
    op.drop_index(op.f('ix_staging_simat_seguimiento_id_fuente'), table_name='staging_simat_seguimiento')
    op.drop_table('staging_simat_seguimiento')
    op.drop_index(op.f('ix_staging_simat_punto_id_fuente'), table_name='staging_simat_punto')
    op.drop_table('staging_simat_punto')
    op.drop_index(op.f('ix_staging_simat_caso_id_fuente'), table_name='staging_simat_caso')
    op.drop_table('staging_simat_caso')
    op.drop_index(op.f('ix_staging_prisma_proyecto_id_fuente'), table_name='staging_prisma_proyecto')
    op.drop_table('staging_prisma_proyecto')
    op.drop_table('sector')
    op.drop_index(op.f('ix_municipio_departamento'), table_name='municipio')
    op.drop_table('municipio')
    op.drop_table('medida_presion')
    op.drop_table('fase')
    op.drop_table('estado_caso')
    op.drop_table('entidad')
    op.drop_index(op.f('ix_alerta_objeto_id'), table_name='alerta')
    op.drop_table('alerta')
    for enum in (
        "alcance",
        "calidad",
        "origen",
        "rol",
        "tipoorigen",
        "rolactor",
        "estadodemanda",
        "estadocompromiso",
        "estadoevento",
        "estadopropuesta",
        "tipoalerta",
        "nivelalerta",
        "estadosync",
    ):
        op.execute(f"DROP TYPE IF EXISTS {enum}")
