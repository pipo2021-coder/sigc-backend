"""Holiday catalog (B3-08) and aviso delivery state (B3-03, B3-07).

`feriado`: national holidays of Bolivia, seeded for 2026 and 2027; the admin keeps it.
- 2026: calendar of Decreto Supremo 5521 (13/01/2026), art. 5, which adds 5 June and 7 August
  and moves 22 January to the 23rd and 21 June to the 22nd.
- 2027: the standing list of Decreto Supremo 2750 (01/05/2016, as amended by DS 5019 and
  DS 5483); movable dates from Easter (28/03/2027). No holiday falls on a Sunday. The yearly
  decree may still add or move dates: the admin corrects the catalog then.

`aviso.llegada`: the aviso tells a cargo the ladder reached its rung (the climb waits for it).
`aviso.no_antes`: not to be sent before this moment (office hours, spaced retries).

Revision ID: 0083
Revises: 0082
"""

from datetime import date

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0083"
down_revision = "0082"
branch_labels = None
depends_on = None

FERIADOS = [
    (date(2026, 1, 1), "Año Nuevo"),
    (date(2026, 1, 23), "Día del Estado Plurinacional (trasladado del 22)"),
    (date(2026, 2, 16), "Carnaval"),
    (date(2026, 2, 17), "Carnaval"),
    (date(2026, 4, 3), "Viernes Santo"),
    (date(2026, 5, 1), "Día del Trabajo"),
    (date(2026, 6, 4), "Corpus Christi"),
    (date(2026, 6, 5), "Feriado adicional de Corpus Christi"),
    (date(2026, 6, 22), "Año Nuevo Andino Amazónico Chaqueño (trasladado del 21)"),
    (date(2026, 8, 6), "Día de la Independencia"),
    (date(2026, 8, 7), "Feriado adicional de la Independencia"),
    (date(2026, 11, 2), "Día de Todos los Difuntos"),
    (date(2026, 12, 25), "Navidad"),
    (date(2027, 1, 1), "Año Nuevo"),
    (date(2027, 1, 22), "Día del Estado Plurinacional"),
    (date(2027, 2, 8), "Carnaval"),
    (date(2027, 2, 9), "Carnaval"),
    (date(2027, 3, 26), "Viernes Santo"),
    (date(2027, 5, 1), "Día del Trabajo"),
    (date(2027, 5, 27), "Corpus Christi"),
    (date(2027, 6, 21), "Año Nuevo Andino Amazónico Chaqueño"),
    (date(2027, 8, 6), "Día de la Independencia"),
    (date(2027, 11, 2), "Día de Todos los Difuntos"),
    (date(2027, 12, 25), "Navidad"),
]


def upgrade() -> None:
    feriado = op.create_table(
        "feriado",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column("fecha", sa.Date(), nullable=False, unique=True),
        sa.Column("nombre", sa.String(120), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    )
    op.bulk_insert(feriado, [{"fecha": f, "nombre": n} for f, n in FERIADOS])
    op.add_column(
        "aviso", sa.Column("llegada", sa.Boolean(), server_default="false", nullable=False)
    )
    op.add_column("aviso", sa.Column("no_antes", sa.DateTime(timezone=True)))


def downgrade() -> None:
    op.drop_column("aviso", "no_antes")
    op.drop_column("aviso", "llegada")
    op.drop_table("feriado")
