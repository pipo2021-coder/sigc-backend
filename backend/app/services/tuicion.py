"""Entities under the ministry's tuición (D.S. 5675 organigrama), each with its tutor.

The catalog lives in data/catalogs/tuicion.csv. The tutor is the viceministerio cargo imported
from mdpyep-core (make cargos), so this load runs after it.
"""

import csv
import uuid
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models import Cargo, Entidad
from app.models.base import Alcance, Calidad, Origen
from app.models.cargo import NivelCargo
from app.services.cargos_core import _norm

# Sigla in the organigrama → start of the viceministerio's unit name in core (normalized).
VICEMINISTERIOS = {
    "VPISyA": "VICEMINISTERIO DE POLITICAS DE INDUSTRIALIZACION",
    "VMACCDFyB": "VICEMINISTERIO DE MEDIO AMBIENTE",
    "VDAyA": "VICEMINISTERIO DE DESARROLLO AGROPECUARIO",
    "VSHASByR": "VICEMINISTERIO DE SEGURIDAD HIDRICA",
    "VCLIyDUC": "VICEMINISTERIO DE COMERCIO Y LOGISTICA",
}


def clave_sigla(sigla: str) -> str:
    """ "IPD-PACU", "ipd pacu " and "IPD PACU" are the same entity."""
    return _norm(sigla)


def leer_catalogo() -> list[dict]:
    with (Path(settings.catalogs_dir) / "tuicion.csv").open(encoding="utf-8") as f:
        filas = list(csv.DictReader(f))
    for f in filas:
        if f["viceministerio"] not in VICEMINISTERIOS:
            raise ValueError(f"{f['sigla']}: viceministerio desconocido {f['viceministerio']!r}")
    return filas


async def cargar_tuicion(session: AsyncSession, filas: list[dict], institucion_id: uuid.UUID):
    """Upsert each entity by sigla among the institution's root entities (not CÓDICE offices).
    An existing entity keeps its name and origin; only bajo_tuicion and its tutor are set."""
    vices = (
        await session.scalars(
            select(Cargo).where(
                Cargo.institucion_id == institucion_id, Cargo.nivel == NivelCargo.viceministerio
            )
        )
    ).all()
    tutores = {}
    for sigla, prefijo in VICEMINISTERIOS.items():
        encontrados = [c.id for c in vices if _norm(c.unidad or "").startswith(prefijo)]
        if len(encontrados) > 1:
            raise ValueError(f"{sigla}: más de un cargo de viceministerio coincide; revisar cargos")
        if encontrados:
            tutores[sigla] = encontrados[0]
    faltan = sorted({f["viceministerio"] for f in filas} - tutores.keys())
    if faltan:
        raise ValueError(f"Sin cargo de viceministerio para {', '.join(faltan)}: make cargos")

    existentes: dict[str, Entidad] = {}
    for e in await session.scalars(
        select(Entidad).where(
            Entidad.padre_id == institucion_id,
            Entidad.codice_oficina_id.is_(None),
            Entidad.sigla.is_not(None),
        )
    ):
        if clave_sigla(e.sigla) in existentes:
            raise ValueError(f"Dos entidades con la sigla {e.sigla!r}; unirlas antes de cargar")
        existentes[clave_sigla(e.sigla)] = e
    r = {"creadas": 0, "actualizadas": 0, "sin_cambios": 0}
    for f in filas:
        tutor = tutores[f["viceministerio"]]
        entidad = existentes.get(clave_sigla(f["sigla"]))
        if entidad is None:
            session.add(
                Entidad(
                    nombre=f["nombre"],
                    sigla=f["sigla"],
                    nivel=Alcance.nacional,
                    padre_id=institucion_id,
                    origen=Origen.manual,
                    calidad=Calidad.validado,  # official decree, confirmed by the ministry
                    bajo_tuicion=True,
                    cargo_tutor_id=tutor,
                )
            )
            r["creadas"] += 1
        elif (entidad.bajo_tuicion, entidad.cargo_tutor_id) != (True, tutor):
            entidad.bajo_tuicion, entidad.cargo_tutor_id = True, tutor
            r["actualizadas"] += 1
        else:
            r["sin_cambios"] += 1
    await session.flush()
    return r
