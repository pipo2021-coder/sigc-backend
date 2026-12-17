"""Read-only history of the SIMAT as it sits in staging_simat_* (Álvaro, 10/11/2026): analysts
need every SIMAT case and its follow-ups at hand, migrated to SIGC or not. Never touches the
live SIMAT and writes nothing; it is interface, so it does not pass through `auditoria`.
Raw on purpose (ruling of 12/11/2026): the data shows as it came from the SIMAT, with a mark on
what the normalizer excluded or corrected."""

import re

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.normalizer import config as normalizer_config
from app.agents.normalizer.agent import AGENTE as NORMALIZER
from app.agents.normalizer.rules import canon, fix_text
from app.api.deps import filtrar_casos, get_current_user, require_permission
from app.api.medios import del_ministerio
from app.core.config import settings
from app.core.db import get_session
from app.integrations.simat.extract import CARGA_FALLIDA
from app.models import (
    Auditoria,
    Caso,
    Propuesta,
    StagingSimatCaso,
    StagingSimatPunto,
    StagingSimatPuntoSeguimiento,
    StagingSimatSeguimiento,
    Usuario,
)
from app.services.carga_simat import casos_de_simat, casos_historico, en_historico_simat


async def _duena(
    session: AsyncSession = Depends(get_session), user: Usuario = Depends(get_current_user)
) -> Usuario:
    """The existing owner guard (`medios.del_ministerio`), run on the session's user before
    any permission check."""
    return await del_ministerio(session, user)


router = APIRouter(
    prefix="/simat/historico",
    tags=["simat"],
    # B5-15 (rule 8): the history is the SIMAT owner's, like Medios; anyone else gets 404.
    # The owner check goes first: a role without the permission learns nothing either.
    dependencies=[Depends(_duena), Depends(require_permission("ver_historico_simat"))],
)
# Archivo of a point follow-up -> archivo of its point: the two SIMAT tables number on their own.
_PUNTO_DE = {
    "simat:demandaseguimiento": "simat:demandapunto",
    "simat:convenioseguimiento": "simat:conveniopunto",
}
# Normalizer rules the screen already applies or that hide nothing the analyst sees.
_SIN_MARCA = {"mojibake", "valor_vacio", "contacto_omitido", "seguimiento_antecedente"}


def _txt(v) -> str | None:
    return fix_text(v) if isinstance(v, str) and v.strip() else None


def _fecha(v) -> str | None:
    """SIMAT dates are raw strings; "0000-00-00" and blanks mean no date."""
    v = (v or "")[:10]
    return None if not v or v.startswith("0000") else v


def _iso(d) -> str | None:
    return d.isoformat() if d else None


def _institucion(p: dict) -> str | None:
    """Shown only when it tells the case apart ("TODAS", "… - VDAYA"); None: the ministry."""
    inst = _txt(p.get("institucion"))
    return None if canon(inst or "") == canon(settings.simat_institucion_propia) else inst


async def _sigc(session: AsyncSession, user: Usuario, ids: list[int]) -> dict[int, dict]:
    de_simat = await casos_de_simat(session, ids)
    stmt = filtrar_casos(select(Caso.id, Caso.codigo).where(Caso.id.in_(de_simat.values())), user)
    casos = {cid: {"id": str(cid), "codigo": codigo} for cid, codigo in await session.execute(stmt)}
    return {sid: casos[cid] for sid, cid in de_simat.items() if cid in casos}


async def _normalizador(session: AsyncSession, filas: list) -> dict:
    """B5-24: staging row id -> what the normalizer did with it (absent: left as it came)."""
    props = await session.execute(
        select(Propuesta.objeto_id, Propuesta.contenido)
        .where(
            Propuesta.agente == NORMALIZER,
            Propuesta.version_prompt == normalizer_config.VERSION,
            Propuesta.objeto_id.in_([f.id for f in filas]),
        )
        .order_by(Propuesta.created_at)
    )
    marcas = {}
    for objeto_id, c in props:  # oldest first: the latest proposal wins
        campos = sorted({x["campo"] for x in c.get("cambios", []) if x["regla"] not in _SIN_MARCA})
        if c.get("excluir"):
            marcas[objeto_id] = {
                "estado": "excluido", "motivo": c.get("motivo_exclusion"), "campos": [],
            }  # fmt: skip
        elif campos:
            marcas[objeto_id] = {"estado": "corregido", "motivo": None, "campos": campos}
        else:
            marcas.pop(objeto_id, None)
    return marcas


async def _extraccion(session: AsyncSession) -> dict:
    """B5-23: when the copy was last read from the SIMAT, and a later read that failed."""

    def ultima(accion: str):
        return select(func.max(Auditoria.fecha)).where(
            Auditoria.objeto_tipo == StagingSimatCaso.__tablename__, Auditoria.accion == accion
        )

    ok, fallo = await session.scalar(ultima("carga")), await session.scalar(ultima(CARGA_FALLIDA))
    fallo = fallo if fallo and (not ok or fallo > ok) else None
    detalle = fallo and await session.scalar(
        select(Auditoria.despues).where(
            Auditoria.objeto_tipo == StagingSimatCaso.__tablename__,
            Auditoria.accion == CARGA_FALLIDA,
            Auditoria.fecha == fallo,
        )
    )
    return {
        "ultima": _iso(ok),
        "fallo": _iso(fallo),
        "motivo": (detalle or {}).get("motivo"),  # plain words, for the screen
        # Without SIMAT_DB_HOST the nightly read does nothing: the screen must say so.
        "configurado": bool(settings.simat_db_host),
    }


async def _conteo(session: AsyncSession, model, ids: list[int]) -> dict[int, int]:
    key = model.payload["idprincipal"].astext
    # B5-17: the columns count what the SIMAT has; what it deleted shows marked in the detail.
    rows = await session.execute(
        select(key).where(key.in_([str(i) for i in ids]), model.ausente_desde.is_(None))
    )
    conteo: dict[int, int] = {}
    for (sid,) in rows:
        conteo[int(sid)] = conteo.get(int(sid), 0) + 1
    return conteo


@router.get("")
async def listar(
    q: str | None = None,
    tipo: str | None = None,
    activo: str | None = None,
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
    user: Usuario = Depends(require_permission("ver_historico_simat")),
    session: AsyncSession = Depends(get_session),
):
    filas = await casos_historico(session)
    en_historico = len(filas)
    estados = sorted({e for f in filas if (e := (_txt(f.payload.get("activo")) or "").upper())})
    por_id = {int(f.payload["id"]): f for f in filas}
    casos = [f.payload for f in filas]
    if tipo:
        casos = [c for c in casos if (c.get("tipo") or "").upper() == tipo.upper()]
    if activo:
        casos = [c for c in casos if (c.get("activo") or "").upper() == activo.upper()]
    if q:
        aguja = canon(q)
        campos = ("descripcion", "detallecda", "ActorDemandante", "ActorDemandado")
        casos = [c for c in casos if aguja in canon(" ".join(_txt(c.get(k)) or "" for k in campos))]
    casos.sort(key=lambda c: (_fecha(c.get("fechatipo")) or "", int(c["id"])), reverse=True)
    pagina = casos[offset : offset + limit]
    ids = [int(c["id"]) for c in pagina]
    sigc = await _sigc(session, user, ids)
    seg_caso = await _conteo(session, StagingSimatSeguimiento, ids)
    seg_punto = await _conteo(session, StagingSimatPuntoSeguimiento, ids)
    puntos = await _conteo(session, StagingSimatPunto, ids)
    marcas = await _normalizador(session, [por_id[i] for i in ids])
    return {
        "total": len(casos),
        "en_historico": en_historico,  # B5-23: tells an empty history from a filter with no match
        "estados": estados,  # B5-22: every state the SIMAT uses («reactivo» included)
        "extraccion": await _extraccion(session),
        "items": [
            {
                "simat_id": int(c["id"]),
                "descripcion": _txt(c.get("descripcion")),
                "tipo": _txt(c.get("tipo")),
                "activo": _txt(c.get("activo")),
                "fecha": _fecha(c.get("fechatipo")),
                "actor_demandante": _txt(c.get("ActorDemandante")),
                "actor_demandado": _txt(c.get("ActorDemandado")),
                "seguimientos": seg_caso.get(int(c["id"]), 0) + seg_punto.get(int(c["id"]), 0),
                "puntos": puntos.get(int(c["id"]), 0),
                "caso": sigc.get(int(c["id"])),
                "institucion": _institucion(c),
                "normalizador": marcas.get(por_id[int(c["id"])].id),
                "ausente_desde": _iso(por_id[int(c["id"])].ausente_desde),
            }
            for c in pagina
        ],
    }


async def _hijos(session: AsyncSession, model, simat_id: int) -> list:
    return list(
        await session.scalars(
            select(model)
            .where(model.payload["idprincipal"].astext == str(simat_id))
            .order_by(model.id)
        )
    )


@router.get("/{simat_id}")
async def detalle(
    simat_id: int,
    user: Usuario = Depends(require_permission("ver_historico_simat")),
    session: AsyncSession = Depends(get_session),
):
    fila = await session.scalar(
        select(StagingSimatCaso).where(StagingSimatCaso.id_fuente == str(simat_id))
    )
    if fila is None or not en_historico_simat(fila.payload.get("institucion")):
        raise HTTPException(404, "Ese caso no está en el histórico del SIMAT.")
    c = fila.payload
    puntos = await _hijos(session, StagingSimatPunto, simat_id)
    seg_puntos = await _hijos(session, StagingSimatPuntoSeguimiento, simat_id)
    seg_caso = await _hijos(session, StagingSimatSeguimiento, simat_id)

    marcas = await _normalizador(session, [fila, *puntos, *seg_puntos, *seg_caso])

    def del_punto(s) -> tuple:
        """B5-16: a point is its table plus its id; the two tables repeat ids."""
        return _PUNTO_DE.get(s.archivo), str(s.payload.get("idpunto"))

    por_punto: dict[tuple, list] = {}
    for s in seg_puntos:
        if s.ausente_desde is None:  # a follow-up the SIMAT deleted no longer decides the state
            por_punto.setdefault(del_punto(s), []).append(s.payload)
    for lista in por_punto.values():
        # B5-25: no date sorts first, as in the migrated case (`carga_simat._ultimo_estado`).
        lista.sort(key=lambda p: _fecha(p.get("fechasegdem") or p.get("fechasegconv")) or "")

    salida_puntos, ref_punto = [], {}
    for n, p in enumerate(puntos, start=1):
        d = p.payload
        compromiso = p.archivo == "simat:conveniopunto"
        numero = int(m.group()) if (m := re.match(r"\d+", d.get("puntonro") or "")) else n
        propios = por_punto.get((p.archivo, p.id_fuente), [])
        ref_punto[p.archivo, p.id_fuente] = {
            "clase": "compromiso" if compromiso else "demanda",
            "numero": numero,
        }
        salida_puntos.append({
            **ref_punto[p.archivo, p.id_fuente],
            "texto": _txt(d.get("descripcionpunto") if compromiso else d.get("descripcionpto")),
            "plazo": _fecha(d.get("plazoatencion") if compromiso else d.get("fechaplazo")),
            "resultado": _txt(d.get("resultadoesperado") if compromiso else d.get("resultadopto")),
            "responsable_demandante": _txt(d.get("responsabledemandante")),
            "responsable_demandado": _txt(d.get("responsabledemandado")),
            "estado": (_txt(propios[-1].get("estado")) or "").upper() or None if propios else None,
            "seguimientos": len(propios),
            "normalizador": marcas.get(p.id),
            "ausente_desde": _iso(p.ausente_desde),
        })  # fmt: skip

    linea = [
        {
            "id": int(s.payload["id"]),
            "clave": f"{s.archivo}:{s.id_fuente}",
            "normalizador": marcas.get(s.id),
            "ausente_desde": _iso(s.ausente_desde),
            "fecha": _fecha(s.payload.get("fechaseg")),
            "texto": _txt(s.payload.get("situacionactual")),
            "respuesta": _txt(s.payload.get("respuesta")),
            "observaciones": _txt(s.payload.get("observaciones")),
            "fase": _txt(s.payload.get("fase")),
            "tendencia": _txt(s.payload.get("tendencia")),
            "medidas_presion": _txt(s.payload.get("medidaspresion")),
            "lugar": _txt(
                " ".join(
                    filter(
                        None,
                        (
                            s.payload.get("departamento"),
                            s.payload.get("municipio"),
                            s.payload.get("ubicacion"),
                        ),
                    )
                )
            ),
            "fuente": _txt(s.payload.get("fuente")),
            "contacto": _txt(s.payload.get("contacto_fuente")),
            "estado": None,
            "punto": None,
        }
        for s in seg_caso
    ] + [
        {
            "id": int(s.payload["id"]),
            "clave": f"{s.archivo}:{s.id_fuente}",
            "normalizador": marcas.get(s.id),
            "ausente_desde": _iso(s.ausente_desde),
            "fecha": _fecha(s.payload.get("fechasegdem") or s.payload.get("fechasegconv")),
            "texto": _txt(s.payload.get("seguimiento") or s.payload.get("seguimientocumplimiento")),
            "respuesta": None,
            "observaciones": _txt(s.payload.get("observaciones")),
            "fase": None,
            "tendencia": None,
            "medidas_presion": None,
            "lugar": None,
            "fuente": _txt(
                " ".join(filter(None, (s.payload.get("fuente"), s.payload.get("referenciafuente"))))
            ),
            "contacto": _txt(s.payload.get("datoscontacto")),
            "estado": (_txt(s.payload.get("estado")) or "").upper() or None,
            "punto": ref_punto.get(del_punto(s)),
        }
        for s in seg_puntos
    ]
    linea.sort(key=lambda s: (s["fecha"] is None, s["fecha"] or "", s["id"]))

    sigc = await _sigc(session, user, [simat_id])
    convenio = {
        "tipo": _txt(c.get("tipoconvenio")),
        "fecha_firma": _fecha(c.get("fechafirma")),
        "lugar": _txt(c.get("lugarfirma")),
        "vencimiento": _fecha(c.get("fechavencimiento")),
    }
    return {
        "caso": {
            "simat_id": simat_id,
            "descripcion": _txt(c.get("descripcion")),
            "detalle": _txt(c.get("detallecda")),
            "tipo": _txt(c.get("tipo")),
            "activo": _txt(c.get("activo")),
            "fecha": _fecha(c.get("fechatipo")),
            "fecha_registro": _fecha(c.get("fecharegistro")),
            "institucion": _txt(c.get("institucion")),
            "normalizador": marcas.get(fila.id),
            "ausente_desde": _iso(fila.ausente_desde),
            "actor_demandante": _txt(c.get("ActorDemandante")),
            "actor_demandado": _txt(c.get("ActorDemandado")),
            "presentacion": _txt(c.get("tipopresentacion")),
            "fecha_recepcion": _fecha(c.get("fecharecepcion")),
            "alarma": _txt(c.get("alarma")),
            "convenio": convenio if any(convenio.values()) else None,
            "sigc": sigc.get(simat_id),
        },
        "puntos": salida_puntos,
        "seguimientos": linea,
    }
