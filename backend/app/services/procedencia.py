"""Where a case came from, as the screens say it: CÓDICE, a manual upload, the press, SIMAT,
the ABC or a hand-typed registration. Additive: `Caso.origen` keeps its meaning."""

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Caso, CasoDocumento, CasoHdr, Evento
from app.models.base import Origen
from app.models.medios import FuenteMedio, Noticia
from app.services import bloqueos

ETIQUETAS = {
    "codice": "CÓDICE", "manual": "Carga manual", "prensa": "Prensa", "simat": "SIMAT",
    "abc": "ABC", "registro": "Registrado a mano", "sistema": "Sistema",
}  # fmt: skip


def _hr(h: CasoHdr | None) -> str | None:
    return h and h.nur and f"HR {h.nur}"


async def _medios_por_caso(session: AsyncSession, ids: list[uuid.UUID]) -> dict[uuid.UUID, str]:
    """caso id -> outlet of a stored press note behind one of its events (the first found)."""
    if not ids:
        return {}
    eventos = (
        await session.execute(
            select(Evento.caso_id, Evento.fuentes).where(
                Evento.caso_id.in_(ids), Evento.fuentes.isnot(None)
            )
        )
    ).all()
    urls = {
        f for _, fuentes in eventos for f in fuentes or []
        if isinstance(f, str) and f.startswith("http")
    }  # fmt: skip
    if not urls:
        return {}
    medios = dict(
        (
            await session.execute(
                select(Noticia.url, FuenteMedio.nombre)
                .join(FuenteMedio, FuenteMedio.id == Noticia.fuente_id)
                .where(Noticia.url.in_(urls))
            )
        ).all()
    )
    out: dict[uuid.UUID, str] = {}
    for caso_id, fuentes in eventos:
        for f in fuentes or []:
            if caso_id not in out and f in medios:
                out[caso_id] = medios[f]
    return out


def _de(caso: Caso, hdr: CasoHdr | None, medio: str | None, con_documento: bool) -> dict:
    # Born from the press only when the detector created it; a press blockade linked later
    # to an older case does not change where that case came from.
    if medio and caso.origen == Origen.ia:
        codigo, ref = "prensa", medio
    elif caso.origen == Origen.simat:
        codigo, ref = "simat", caso.simat_id and str(caso.simat_id)
    elif caso.origen == Origen.abc:
        codigo, ref = "abc", None
    elif hdr is not None and hdr.fuente == "manual":
        codigo, ref = "manual", _hr(hdr)
    elif hdr is not None or caso.origen == Origen.codice:
        codigo, ref = "codice", _hr(hdr) or caso.codice_expediente
    elif con_documento:  # a pliego or acta uploaded by hand, no HR yet
        codigo, ref = "manual", "Documento subido"
    elif caso.origen == Origen.manual:
        codigo, ref = "registro", None
    else:
        codigo, ref = "sistema", None
    return {"codigo": codigo, "etiqueta": ETIQUETAS[codigo], "referencia": ref or None}


async def procedencia_casos(session: AsyncSession, casos: list[Caso]) -> dict[uuid.UUID, dict]:
    ids = [c.id for c in casos]
    hdrs: dict[uuid.UUID, CasoHdr] = {}
    if ids:
        for h in await session.scalars(
            select(CasoHdr).where(CasoHdr.caso_id.in_(ids)).order_by(CasoHdr.created_at)
        ):
            hdrs.setdefault(h.caso_id, h)  # the first HR is the one it came in with
    medios = await _medios_por_caso(session, ids)
    con_doc = set(
        await session.scalars(
            select(CasoDocumento.caso_id).where(CasoDocumento.caso_id.in_(ids)).distinct()
        )
    ) if ids else set()  # fmt: skip
    return {c.id: _de(c, hdrs.get(c.id), medios.get(c.id), c.id in con_doc) for c in casos}


async def prensa_de_caso(session: AsyncSession, caso_id: uuid.UUID) -> dict | None:
    """The press behind the case: the detector's synopsis, photo and notes of its events."""
    caso_origen = await session.scalar(select(Caso.origen).where(Caso.id == caso_id))
    eventos = (
        await session.scalars(
            select(Evento).where(Evento.caso_id == caso_id).order_by(Evento.created_at)
        )
    ).all()
    for e in eventos:
        notas, prensa = await bloqueos.notas_de(session, e.fuentes)
        if notas:
            return {
                "nacio": caso_origen == Origen.ia,  # else: a press blockade linked to the case
                "bloqueo_id": str(e.id) if e.tipo_evento_id == "bloqueo" else None,
                "sinopsis": prensa.get("sinopsis"),
                "imagen": next((n["imagen"] for n in notas if n["imagen"]), None),
                "notas": [{k: v for k, v in n.items() if k != "imagen"} for n in notas],
            }
    return None
