"""CÓDICE route advances as case seguimientos (deterministic, no AI): internal documents issued
by units unrelated to the case's assigned units, and the relevant route steps (derivations and
acceptances). They never answer a point, change the case state nor feed the risk at once."""

import re
import unicodedata

from sqlalchemy import or_, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.llm import quitar_contactos
from app.core.audit import audit_bulk
from app.core.config import settings
from app.integrations.codice import FUENTE_V2, recorrido
from app.integrations.codice.documentos import EXTERNO
from app.models import (
    Acuerdo,
    Alerta,
    Cargo,
    Caso,
    CasoDocumento,
    Compromiso,
    Demanda,
    Documento,
    Entidad,
    Respuesta,
    Seguimiento,
    Usuario,
)
from app.models.alerta import NivelAlerta, TipoAlerta
from app.models.base import Calidad, Origen, Rol
from app.services.codice_unidades import oficina_de
from app.services.estados import COMPROMISO_CERRADO, DEMANDA_SIN_RESPUESTA_PENDIENTE

# Names of units at dirección level or above; any other mapped unit shows its parent too.
# shortcut: Entidad has no level column, so the level is read from the name.
_DIRECCION_O_MAS = ("direccion", "viceministerio", "despacho", "ministerio")
_LETRA = re.compile(r"[^\W\d_]")


def _norm(texto: str) -> str:
    return unicodedata.normalize("NFKD", texto).encode("ascii", "ignore").decode().lower()


def _cadena(eid, entidades: dict) -> set:
    """The entity and its ancestors."""
    out = set()
    while eid is not None and eid not in out:
        out.add(eid)
        e = entidades.get(eid)
        eid = e.padre_id if e else None
    return out


def _mal_ruteadas(destinos, asignadas, entidades: dict) -> list:
    """Mapped destinations that are neither an assigned unit, above one nor below one."""
    return [
        d
        for d in dict.fromkeys(destinos)
        if d is not None
        and asignadas
        and not any(r in _cadena(d, entidades) or d in _cadena(r, entidades) for r in asignadas)
    ]


def _limpio(texto: str | None) -> str:
    return quitar_contactos(" ".join((texto or "").split()))


def _y(nombres: list[str]) -> str:
    """ "a X", "a X y a Y", "a X, a Y y a Z"."""
    partes = [f"a {n}" for n in nombres]
    return " y ".join([", ".join(partes[:-1]), partes[-1]]) if len(partes) > 1 else partes[0]


async def registrar(
    session: AsyncSession,
    fuente: str,
    nur: str,
    caso_ids: list,
    documentos: list[dict],
    pasos: list[recorrido.Paso],
    entidades: dict,
    siglas: dict[int, str] | None = None,
) -> dict[str, int]:
    """Runs after `registrar_respuestas` in the same batch: documents that became a `Respuesta`
    are left out. `entidades` is the loaded Entidad map; `siglas` the CÓDICE office siglas."""
    from app.services.respuestas import _abiertos, _fecha  # respuestas calls this module

    conteo = {"documentos": 0, "derivaciones": 0}
    estados = dict(
        (
            await session.execute(
                select(Caso.id, Caso.estado).where(Caso.id.in_(caso_ids), Caso.estado != "cerrado")
            )
        ).all()
    )
    casos = list(estados)
    if not casos:
        return conteo
    por_oficina = {
        oficina_de(e, fuente): e
        for e in entidades.values()
        if (fuente == FUENTE_V2 or e.codice_fuente == fuente) and oficina_de(e, fuente) is not None
    }

    def entidad_de(oficina):
        e = por_oficina.get(oficina)
        return e.id if e else None

    def unidad(oficina) -> str | None:
        """None for a missing office: the row is skipped."""
        if not oficina:
            return None
        e = por_oficina.get(oficina)
        if e is None:
            return (siglas or {}).get(oficina) or f"Oficina {oficina}"
        padre = entidades.get(e.padre_id)
        if (
            e.bajo_tuicion
            or padre is None
            or oficina_de(padre, fuente) is None
            or _norm(e.nombre).startswith(_DIRECCION_O_MAS)
        ):
            return e.nombre
        return f"{e.nombre} ({padre.nombre})"

    asignadas: dict = {}  # caso_id -> assigned units of its open items
    for q in _abiertos():
        for _, cid, resp, _ in (
            await session.execute(q.where(q.selected_columns[1].in_(casos)))
        ).all():
            asignadas.setdefault(cid, set()).add(resp)
    docs = [d for d in documentos if str(d["nur"]) == nur and d.get("id_tipo") != EXTERNO]
    respondidos = set(
        await session.scalars(
            select(Respuesta.codice_documento_id).where(
                Respuesta.codice_fuente == fuente,
                Respuesta.codice_documento_id.in_([d["id"] for d in docs]),
            )
        )
    )

    filas: list[tuple[str, dict]] = []  # (kind, values without caso_id)
    for d in docs:
        fecha = _fecha(d.get("fecha_creacion"))
        emisor = unidad(d.get("id_oficina"))
        if fecha is None or emisor is None or d["id"] in respondidos:
            continue
        ref = _limpio(d.get("referencia"))
        valores = {
            "codice_documento_id": d["id"], "codice_cite": d["codigo"], "fecha": fecha.date(),
            "entidad_id": entidad_de(d.get("id_oficina")),
            "situacion": f"{emisor} emitió {d['codigo']}"
            + (f": {ref}" if ref else ""),
        }  # fmt: skip
        filas.append(("documento", valores | {"_oficina": d.get("id_oficina")}))

    grupos: dict = {}  # (de_oficina, day) -> derivation steps
    # shortcut: a step returned after its seguimiento was registered keeps the seguimiento;
    # removing it would need a reconcile pass over the case's CÓDICE rows.
    for p in recorrido.pasos_vigentes(pasos):
        fecha = _fecha(p.fecha)
        if fecha is None or not _LETRA.search(p.texto or ""):
            continue
        if recorrido.es_aceptacion(p):
            if unidad(p.a_oficina) is None:
                continue
            filas.append(
                (
                    "paso",
                    {
                        "codice_paso_id": p.id, "fecha": fecha.date(),
                        "entidad_id": entidad_de(p.a_oficina),
                        "situacion": f"{unidad(p.a_oficina)} aceptó la hoja de ruta",
                    },
                )
            )  # fmt: skip
        else:
            if unidad(p.de_oficina) is not None:
                grupos.setdefault((p.de_oficina, fecha.date()), []).append(p)
    # shortcut: a step added to an already registered group (same office and day) is not
    # appended to its text; it would need an update of that seguimiento.
    for (de, dia), ps in grupos.items():
        destinos = [u for u in dict.fromkeys(unidad(p.a_oficina) for p in ps) if u is not None]
        if not destinos:  # a derivation without a known destination says nothing useful
            continue
        proveidos = "; ".join(dict.fromkeys(_limpio(p.texto) for p in ps))
        filas.append(
            (
                "paso",
                {
                    "codice_paso_id": ps[0].id, "fecha": dia, "entidad_id": entidad_de(de),
                    "situacion": f"{unidad(de)} derivó la hoja de ruta {_y(destinos)}: {proveidos}",
                    "_destinos": [entidad_de(p.a_oficina) for p in ps],
                },
            )
        )  # fmt: skip

    nuevas: list[dict] = []
    for cid in casos:
        for tipo, valores in filas:
            valores = dict(valores)
            destinos = valores.pop("_destinos", [])
            if tipo == "documento":
                o = por_oficina.get(valores.pop("_oficina"))
                # the assigned unit, a unit below it (a reply) or above it is not "another unit"
                if o is not None and any(
                    r in _cadena(o.id, entidades) or o.id in _cadena(r, entidades)
                    for r in asignadas.get(cid, ())
                ):
                    continue
            col = f"codice_{tipo}_id"
            r = await session.execute(
                pg_insert(Seguimiento)
                .values(
                    caso_id=cid, codice_fuente=fuente, codice_nur=nur, fuente_tipo="codice",
                    origen=Origen.codice, calidad=Calidad.original, autor_id=None, **valores,
                )
                .on_conflict_do_nothing(
                    index_elements=["caso_id", "codice_fuente", col],
                    index_where=text(f"{col} IS NOT NULL"),
                )
                .returning(Seguimiento.id)
            )  # fmt: skip
            if (fila := r.first()) is not None:
                conteo["documentos" if tipo == "documento" else "derivaciones"] += 1
                if tipo == "documento":  # the Evaluador fetches its CÓDICE scan, if any
                    session.info.setdefault("evaluar_seguimiento", set()).add(fila[0])
                nuevas.append(
                    {"caso_id": str(cid), "seguimiento_id": str(fila[0]), col: valores[col]}
                )
                malas = _mal_ruteadas(destinos, asignadas.get(cid, ()), entidades)
                desde = settings.escalamiento_desde  # no looking back; unset = no notice
                if malas and desde and valores["fecha"] >= desde and estados[cid] != "vigilancia":
                    session.info.setdefault("hr_mal_ruteada", []).append(
                        {
                            "caso_id": cid, "seguimiento_id": fila[0], "fecha": valores["fecha"],
                            "malas": malas, "asignadas": sorted(asignadas[cid], key=str),
                        }
                    )  # fmt: skip
    if nuevas:
        audit_bulk(
            session, "seguimiento", {"fuente": fuente, "nur": nur, **conteo, "nuevas": nuevas},
            accion="sincronizar",
        )  # fmt: skip
    return conteo


async def _destinatarios(session: AsyncSession, caso: Caso, unidades: list[Entidad]) -> list[dict]:
    """The units' liaisons plus the institution's analysts (scoped to the case's institution);
    a unit without liaison falls back to the e-mail of its cargo, matched by CÓDICE office."""
    usuarios = list(
        await session.scalars(
            select(Usuario).where(
                Usuario.activo,
                Usuario.institucion_id == caso.institucion_propietaria_id,
                (Usuario.rol == Rol.analista)
                | ((Usuario.rol == Rol.entidad) & Usuario.entidad_id.in_([u.id for u in unidades])),
            )
        )
    )
    out = [{"usuario_id": str(u.id), "email": u.email, "nombre": u.nombre} for u in usuarios]
    vistos = {u.email.lower() for u in usuarios}
    con_enlace = {u.entidad_id for u in usuarios if u.rol == Rol.entidad}
    sin_enlace = [u for u in unidades if u.id not in con_enlace]
    v1 = [u.codice_oficina_id for u in sin_enlace if u.codice_oficina_id]
    v2 = [u.codice_v2_oficina_id for u in sin_enlace if u.codice_v2_oficina_id]
    if v1 or v2:
        cargos = await session.scalars(
            select(Cargo).where(
                Cargo.institucion_id == caso.institucion_propietaria_id,
                Cargo.activo,
                Cargo.email.is_not(None),
                or_(Cargo.codice_oficina_id.in_(v1), Cargo.codice_v2_oficina_id.in_(v2)),
            )
        )
        for c in cargos:
            if c.email.lower() not in vistos:
                vistos.add(c.email.lower())
                out.append({"email": c.email, "nombre": c.nombre})
    return out


async def avisar_mal_ruteadas(session: AsyncSession) -> int:
    """Alerts for the route sheets `registrar` found at a unit that is not the assigned one (it
    leaves them in `session.info`). One alert per derivation seguimiento; CÓDICE is read-only,
    so this only notifies. The caller commits."""
    pendientes = session.info.pop("hr_mal_ruteada", [])
    if not pendientes:
        return 0
    entidades = {e.id: e for e in await session.scalars(select(Entidad))}
    filas = []
    for p in pendientes:
        caso = await session.get(Caso, p["caso_id"])
        seg = await session.get(Seguimiento, p["seguimiento_id"])
        if seg is None:  # its savepoint was rolled back
            continue
        malas = [entidades[i] for i in p["malas"]]
        corresponde = [entidades[i] for i in p["asignadas"]]
        datos = {
            "nur": seg.codice_nur, "fecha": p["fecha"].isoformat(),
            "donde": [e.nombre for e in malas], "corresponde": [e.nombre for e in corresponde],
        }  # fmt: skip
        filas.append(
            {
                "tipo": TipoAlerta.hr_mal_ruteada, "nivel": NivelAlerta.advertencia,
                "objeto_tipo": "seguimiento", "objeto_id": p["seguimiento_id"],
                "destinatarios": [
                    d | datos for d in await _destinatarios(session, caso, malas + corresponde)
                ],
            }
        )  # fmt: skip
    if not filas:
        return 0
    r = await session.execute(
        pg_insert(Alerta).values(filas).on_conflict_do_nothing().returning(Alerta.id)
    )
    ids = [str(i) for (i,) in r.all()]
    if ids:
        audit_bulk(session, "alerta", {"agente": "avances_hdr", "hr_mal_ruteada": ids})
    return len(ids)


async def puntos_abiertos(session: AsyncSession, caso_id) -> list[dict]:
    """The case's items still awaiting an answer, demands (by number) then commitments."""
    demandas = await session.execute(
        select(Demanda.id, Demanda.numero, Demanda.texto)
        .where(Demanda.caso_id == caso_id, Demanda.estado.not_in(DEMANDA_SIN_RESPUESTA_PENDIENTE))
        .order_by(Demanda.numero)
    )
    compromisos = await session.execute(
        select(Compromiso.id, Compromiso.texto)
        .join(Acuerdo, Acuerdo.id == Compromiso.acuerdo_id)
        .where(Acuerdo.caso_id == caso_id, Compromiso.estado.not_in(COMPROMISO_CERRADO))
        .order_by(Compromiso.created_at, Compromiso.id)
    )
    return [{"demanda_id": str(i), "numero": n, "texto": t} for i, n, t in demandas] + [
        {"compromiso_id": str(i), "numero": None, "texto": t} for i, t in compromisos
    ]


async def adjuntar(
    session: AsyncSession, seguimiento: Seguimiento, documento: Documento, origen: Origen
) -> None:
    """Links the document to the seguimiento and its case (ORM writes: audited)."""
    if not await session.scalar(
        select(CasoDocumento.id).where(
            CasoDocumento.caso_id == seguimiento.caso_id, CasoDocumento.documento_id == documento.id
        )
    ):
        session.add(
            CasoDocumento(caso_id=seguimiento.caso_id, documento_id=documento.id, origen=origen)
        )
    seguimiento.documento_id = documento.id
