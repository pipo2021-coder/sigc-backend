"""Persons as actors: 'persona', caso_actor of an organization or a person, 'por_confirmar'.

Revision ID: 0049
Revises: 0048
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY, ENUM, UUID

revision = "0049"
down_revision = "0048"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "persona",
        sa.Column(
            "id", UUID(as_uuid=True), server_default=sa.func.gen_random_uuid(), nullable=False
        ),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("origen", ENUM(name="origen", create_type=False), nullable=False),
        sa.Column("calidad", ENUM(name="calidad", create_type=False), nullable=False),
        sa.Column("nombre", sa.Text(), nullable=False),
        sa.Column("nombre_normalizado", sa.Text(), nullable=False),
        sa.Column("alias", ARRAY(sa.Text()), nullable=False),
        sa.Column("cargo", sa.Text()),
        sa.Column("organizacion_id", UUID(as_uuid=True)),
        sa.ForeignKeyConstraint(
            ["organizacion_id"], ["organizacion.id"], name="fk_persona_organizacion_id_organizacion"
        ),
        sa.PrimaryKeyConstraint("id", name="pk_persona"),
    )
    op.create_index("ix_persona_nombre_normalizado", "persona", ["nombre_normalizado"])

    op.alter_column("caso_actor", "organizacion_id", nullable=True)
    op.add_column("caso_actor", sa.Column("persona_id", UUID(as_uuid=True)))
    op.add_column(
        "caso_actor",
        sa.Column("por_confirmar", sa.Boolean(), server_default=sa.false(), nullable=False),
    )
    op.create_foreign_key(
        "fk_caso_actor_persona_id_persona", "caso_actor", "persona", ["persona_id"], ["id"]
    )
    op.create_index("ix_caso_actor_persona_id", "caso_actor", ["persona_id"])
    op.create_check_constraint(
        "ck_caso_actor_un_actor", "caso_actor", "num_nonnulls(organizacion_id, persona_id) = 1"
    )
    op.drop_constraint("uq_caso_actor", "caso_actor", type_="unique")
    op.create_index(
        "uq_caso_actor", "caso_actor", ["caso_id", "organizacion_id", "rol"], unique=True,
        postgresql_where=sa.text("organizacion_id IS NOT NULL"),
    )  # fmt: skip
    op.create_index(
        "uq_caso_actor_persona", "caso_actor", ["caso_id", "persona_id", "rol"], unique=True,
        postgresql_where=sa.text("persona_id IS NOT NULL"),
    )  # fmt: skip

    op.add_column("contacto", sa.Column("persona_id", UUID(as_uuid=True)))
    op.create_foreign_key(
        "fk_contacto_persona_id_persona", "contacto", "persona", ["persona_id"], ["id"]
    )
    # no person existed before: any id there points nowhere (also after a downgrade round trip)
    op.execute("UPDATE conocimiento SET persona_id = NULL WHERE persona_id IS NOT NULL")
    op.create_foreign_key(
        "fk_conocimiento_persona_id_persona", "conocimiento", "persona", ["persona_id"], ["id"]
    )


def downgrade() -> None:
    op.drop_constraint("fk_conocimiento_persona_id_persona", "conocimiento", type_="foreignkey")
    op.drop_constraint("fk_contacto_persona_id_persona", "contacto", type_="foreignkey")
    op.drop_column("contacto", "persona_id")
    op.execute("DELETE FROM caso_actor WHERE persona_id IS NOT NULL")
    op.drop_index("uq_caso_actor_persona", "caso_actor")
    op.drop_index("uq_caso_actor", "caso_actor")
    op.create_unique_constraint(
        "uq_caso_actor", "caso_actor", ["caso_id", "organizacion_id", "rol"]
    )
    op.drop_constraint("ck_caso_actor_un_actor", "caso_actor", type_="check")
    op.drop_index("ix_caso_actor_persona_id", "caso_actor")
    op.drop_column("caso_actor", "por_confirmar")
    op.drop_column("caso_actor", "persona_id")
    op.alter_column("caso_actor", "organizacion_id", nullable=False)
    op.drop_table("persona")
