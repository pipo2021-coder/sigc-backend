"""Links each Cargo to its CÓDICE office by normalized name (Cargo.unidad = office name).

Normalization drops accents, case and the Spanish articles/prepositions, so the core DB's
"...DE COMUNIDADES PRODUCTORAS..." matches CÓDICE's "...DE LAS COMUNIDADES PRODUCTORAS..."
(real mismatch found on 2026-11-01)."""

import re
import unicodedata
import uuid
from collections import defaultdict

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Cargo, Entidad

_VACIAS = {"de", "del", "la", "las", "el", "los", "y", "e", "al", "a"}


def _norm(texto: str) -> str:
    sin = unicodedata.normalize("NFKD", texto).encode("ascii", "ignore").decode()
    sin = re.sub(r"[^a-z0-9 ]", " ", sin.lower())  # commas, dashes, slashes
    return " ".join(p for p in sin.split() if p not in _VACIAS)


async def vincular(session: AsyncSession) -> int:
    """Fills `Cargo.codice_oficina_id`; ambiguous or missing matches stay null. Returns linked."""
    entidades = {e.id: e for e in await session.scalars(select(Entidad))}

    def institucion_de(e: Entidad) -> uuid.UUID:
        while e.padre_id in entidades:
            e = entidades[e.padre_id]
        return e.id

    oficinas: dict[tuple[uuid.UUID, str], set[int]] = defaultdict(set)
    for e in entidades.values():
        if e.codice_oficina_id is not None and e.nombre.strip():
            oficinas[(institucion_de(e), _norm(e.nombre))].add(e.codice_oficina_id)
    oficinas_v2: dict[tuple[uuid.UUID, str], set[int]] = defaultdict(set)
    for e in entidades.values():
        if e.codice_v2_oficina_id is not None and e.nombre.strip():
            oficinas_v2[(institucion_de(e), _norm(e.nombre))].add(e.codice_v2_oficina_id)
    vinculados = 0
    cargos = await session.scalars(
        select(Cargo).where(
            Cargo.codice_oficina_id.is_(None) | Cargo.codice_v2_oficina_id.is_(None),
            Cargo.unidad.is_not(None),
        )
    )
    for c in cargos:
        if not c.unidad.strip():
            continue
        clave = (c.institucion_id, _norm(c.unidad))
        nuevo = False
        ids = oficinas.get(clave, set())
        if c.codice_oficina_id is None and len(ids) == 1:
            c.codice_oficina_id, nuevo = next(iter(ids)), True
        ids = oficinas_v2.get(clave, set())
        if c.codice_v2_oficina_id is None and len(ids) == 1:
            c.codice_v2_oficina_id, nuevo = next(iter(ids)), True
        vinculados += nuevo
    await session.flush()
    return vinculados
