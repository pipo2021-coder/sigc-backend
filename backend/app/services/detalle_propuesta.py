"""What the operator reads first in the inbox modal for a new case (Álvaro 2026-10-29, mezcla A).

Built from the proposal's validated content and the database only, no LLM. Every lookup is
scoped to the institution that owns the case (project rule).
"""

import uuid
from datetime import datetime

from sqlalchemy import Date, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.dates import LA_PAZ, hoy_la_paz, plazo_efectivo
from app.models import (
    Acuerdo,
    BorradorRespuesta,
    Cargo,
    Caso,
    CasoActor,
    Compromiso,
    Conocimiento,
    Demanda,
    Documento,
    Entidad,
    Evento,
    Municipio,
    Organizacion,
    Persona,
    Respuesta,
    Seguimiento,
)
from app.models.borrador import EstadoBorrador
from app.models.cargo import TOPE
from app.models.caso import RolActor
from app.models.catalogs import Fase, MedidaPresion, Ministerio, Sector
from app.models.demanda import EstadoCompromiso, EstadoDemanda
from app.models.propuesta import EstadoPropuesta, Propuesta
from app.services import abc, avances_hdr, bloqueos, medios, riesgo_caso
from app.services.derivacion import cargar_destinos
from app.services.parecidos import casos_parecidos
from app.services.riesgo import RIESGO_FASE, nivel_de
from app.services.tuicion import clave_sigla

TIPOS = ("clasificacion_caso", "caso_codice")
ORIGEN = {"pliego": "Pliego", "acuerdo": "Acuerdo", "acta": "Acta", "conflicto": "Conflicto"}


async def _nombre(session: AsyncSession, catalogo, codigo: str | None) -> str | None:
    fila = await session.get(catalogo, codigo) if codigo else None
    return fila.nombre if fila else codigo


async def _ruta(session: AsyncSession, cargo_id) -> list[str]:
    """Active cargos an aviso climbs to after `cargo_id`, up to the top of the ladder."""
    nombres, vistos = [], set()
    cargo = await session.get(Cargo, cargo_id) if cargo_id else None
    while cargo is not None and cargo.nivel not in TOPE and cargo.superior_id not in vistos:
        vistos.add(cargo.id)
        cargo = await session.get(Cargo, cargo.superior_id) if cargo.superior_id else None
        if cargo is not None and cargo.activo:
            nombres.append(cargo.nombre)
    return nombres


async def _destino(session: AsyncSession, punto: dict, inst: uuid.UUID, defecto) -> dict:
    """`encargado`: the titular's name of the cargo that receives the first aviso (None if not
    loaded); `ministerio`: code of the other ministry, for an out-of-scope point."""
    if punto.get("fuera_de_competencia"):
        codigo = punto.get("ministerio")
        m = await session.get(Ministerio, codigo) if codigo else None
        nombre = m.nombre if m else "Otro ministerio (sin indicar)"
        return {"tipo": "fuera", "nombre": nombre, "ruta": [], "ministerio": codigo,
                "encargado": None}  # fmt: skip
    if cargo_id := punto.get("cargo_id"):
        cargo = await session.get(Cargo, uuid.UUID(str(cargo_id)))
        if cargo is not None and cargo.institucion_id == inst:
            ruta = await _ruta(session, cargo.id)
            return {"tipo": "cargo", "nombre": cargo.nombre, "ruta": ruta,
                    "encargado": cargo.titular_nombre}  # fmt: skip
    if sigla := punto.get("entidad_sigla"):
        clave = clave_sigla(sigla)
        for e in await session.scalars(
            select(Entidad).where(Entidad.padre_id == inst, Entidad.bajo_tuicion.is_(True))
        ):
            if e.sigla and clave_sigla(e.sigla) == clave:
                tutor = await session.get(Cargo, e.cargo_tutor_id) if e.cargo_tutor_id else None
                ruta = [tutor.nombre, *await _ruta(session, tutor.id)] if tutor else []
                return {"tipo": "entidad", "nombre": f"{e.sigla} (bajo tuición)", "ruta": ruta,
                        "encargado": tutor.titular_nombre if tutor else None}  # fmt: skip
    nombre = f"{defecto.nombre} (por defecto)" if defecto else "Sin derivar"
    return {"tipo": "sin", "nombre": nombre, "ruta": [],
            "encargado": defecto.titular_nombre if defecto else None}  # fmt: skip


async def _similares(session, inst, organizacion, municipio_ine, sector) -> list[dict]:
    casos = await casos_parecidos(
        session, inst, organizacion, municipio_ine, sector, estados=None, estados_por_municipio=None
    )
    salida = []
    for caso in casos[:3]:
        incumplidos = await session.scalar(
            select(func.count()).where(
                Demanda.caso_id == caso.id, Demanda.estado == EstadoDemanda.incumplida
            )
        ) + await session.scalar(
            select(func.count())
            .select_from(Compromiso)
            .join(Acuerdo, Acuerdo.id == Compromiso.acuerdo_id)
            .where(Acuerdo.caso_id == caso.id, Compromiso.estado == EstadoCompromiso.incumplido)
        )
        respondido = await session.scalar(
            select(func.count())
            .select_from(Respuesta)
            .join(Demanda, Demanda.id == Respuesta.demanda_id)
            .where(Demanda.caso_id == caso.id)
        )
        if incumplidos:
            estado, tono = f"{incumplidos} incumplido(s)", "mal"
        elif caso.estado == "cerrado":
            estado, tono = "Cerrado", "bien"
        elif respondido:
            estado, tono = "Con respuesta", "medio"
        else:
            estado, tono = "Sin respuesta", "medio"
        salida.append(
            {"caso_id": str(caso.id), "codigo": caso.codigo, "titulo": caso.titulo,
             "estado": estado, "tono": tono, "incumplidos": incumplidos}
        )  # fmt: skip
    return salida


async def _destinos(session: AsyncSession, inst: uuid.UUID) -> list[dict]:
    """Choices for the correction panel: the same lists the agents derive to."""
    d = await cargar_destinos(session, inst)
    return [{"valor": f"cargo:{c.id}", "nombre": c.nombre} for c in d.cargos] + [
        {"valor": f"entidad:{e.sigla}", "nombre": f"{e.sigla} — {e.nombre}"} for e in d.entidades
    ]


def _riesgo(fase: str | None, fase_nombre: str | None, similares: list[dict]) -> dict:
    """Estimate only: the case does not exist yet; services.riesgo computes it once approved."""
    incumplidos = sum(s["incumplidos"] for s in similares)
    valor = RIESGO_FASE.get(fase)
    motivos = [f"Fase: {fase_nombre}"] if valor is not None else []
    if incumplidos:
        motivos.append(f"{incumplidos} incumplido(s) en casos parecidos")
        valor = max(valor or 0.0, min(0.4 + 0.15 * incumplidos, 1.0))
    if valor is None:
        return {"nivel": None, "motivos": []}
    return {"nivel": nivel_de(valor), "motivos": motivos}


async def documento_de(session: AsyncSession, p: Propuesta) -> dict | None:
    """The date written on the document and the pressure measures the detector read, for the
    inbox card; None for a proposal made before prompt_v5."""
    c = p.contenido or {}
    x = c.get("deteccion") or {}
    if "fecha_documento" not in x and "medidas" not in x:
        return None
    nombres = dict(
        (await session.execute(select(MedidaPresion.codigo, MedidaPresion.nombre))).all()
    )
    return {
        "fecha": x.get("fecha_documento"),
        "medidas": [
            {"nombre": nombres.get(m["codigo"], m["codigo"]), "situacion": m["situacion"],
             "cita": m["cita"]}
            for m in x.get("medidas") or []
            if m["codigo"] != "ninguna"
        ],
    }  # fmt: skip


def vista(p: Propuesta) -> dict | None:
    """Inbox row for a new case: org, place and a phase-only risk (no queries, 50 rows per page)."""
    if p.objeto_tipo not in TIPOS:
        return None
    c = p.contenido or {}
    if p.objeto_tipo == "clasificacion_caso":
        x = c.get("clasificacion") or {}
        org = next(iter(x.get("organizaciones") or []), None)
        lugar = (x.get("lugar_mencionado") or {}).get("municipio")
    else:
        x = c.get("deteccion") or {}
        org, lugar = x.get("organizacion"), x.get("municipio")
    nivel = _riesgo(x.get("fase"), None, [])
    return {"titulo": org, "lugar": lugar, "riesgo": nivel["nivel"]}


async def armar(session: AsyncSession, p: Propuesta, inst: uuid.UUID | None) -> dict | None:
    if p.objeto_tipo not in TIPOS or inst is None:
        return None
    c = p.contenido or {}
    if p.objeto_tipo == "clasificacion_caso":
        x = c.get("clasificacion") or {}
        tipo, fase, sector, alcance = (
            x.get("tipo_origen"),
            x.get("fase"),
            x.get("sector"),
            x.get("alcance"),
        )
        organizacion = next(iter(x.get("organizaciones") or []), None)
        lugar_txt = x.get("lugar_mencionado") or {}
        puntos = [{"texto": pt.get("que_piden"), **pt} for pt in x.get("puntos") or []] or [
            {"texto": t, "numero": None} for t in x.get("demandas") or []
        ]
        subtitulo = f"{ORIGEN.get(tipo, 'Caso')} nuevo · SIMAT"
        por_que, confianza = x.get("justificacion"), x.get("confianza", p.confianza)
    else:
        x = c.get("deteccion") or {}
        tipo, fase, sector, alcance = x.get("tipo"), x.get("fase"), None, None
        organizacion = x.get("organizacion")
        lugar_txt = {"municipio": x.get("municipio"), "departamento": x.get("departamento")}
        # CÓDICE corrections address a point by its position (carga_codice._con_correccion).
        puntos = [{**pt, "numero": n} for n, pt in enumerate(x.get("puntos") or [], start=1)]
        fecha = c.get("fecha")
        cuando = datetime.fromisoformat(fecha).strftime("%d/%m/%Y") if fecha else "sin fecha"
        via = "Carga manual" if c.get("fuente") == "manual" else "CÓDICE"
        via = f"{via} {c.get('nur') or ''}".strip()
        subtitulo = f"{ORIGEN.get(tipo, 'Documento')} · {via} · {cuando}"
        por_que, confianza = x.get("justificacion"), x.get("confianza", p.confianza)

    muni = await session.get(Municipio, c["municipio_ine"]) if c.get("municipio_ine") else None
    lugar = (
        f"{muni.nombre}, {muni.departamento}"
        if muni
        else ", ".join(v for v in (lugar_txt.get("municipio"), lugar_txt.get("departamento")) if v)
    )
    defecto = await session.scalar(
        select(Cargo).where(Cargo.institucion_id == inst, Cargo.por_defecto)
    )
    fase_nombre = await _nombre(session, Fase, fase)
    sector_nombre = await _nombre(session, Sector, sector)
    similares = await _similares(session, inst, organizacion, c.get("municipio_ine"), sector)
    return {
        "titulo": organizacion or x.get("titulo") or "Caso sin organización",
        "subtitulo": subtitulo,
        "lugar": lugar or "Lugar no identificado",
        "puntos": [
            {
                "n": n,
                "numero": pt.get("numero"),
                "texto": pt.get("texto") or pt.get("que_piden") or "",
                "destino": await _destino(session, pt, inst, defecto),
                "actual": {
                    "cargo_id": pt.get("cargo_id"),
                    "entidad_sigla": pt.get("entidad_sigla"),
                    "fuera": bool(pt.get("fuera_de_competencia")),
                    "ministerio": pt.get("ministerio"),
                },
            }
            for n, pt in enumerate(puntos, start=1)
        ],
        "destinos": await _destinos(session, inst),
        "ministerios": [
            {"codigo": m.codigo, "nombre": m.nombre}
            for m in await session.scalars(select(Ministerio).order_by(Ministerio.orden))
        ],
        "faltantes": x.get("faltantes") or [],
        # Analysts only (rule 3): the API drops it for anyone without `ver_contactos`.
        "representante": (
            {**x["representante"], "telefonos": c.get("telefonos") or []}
            if x.get("representante")
            else None
        ),
        "riesgo": _riesgo(fase, fase_nombre, similares),
        "clasificacion": {
            "tipo": ORIGEN.get(tipo, tipo),
            "sector": sector_nombre,
            "fase": fase_nombre,
            "alcance": alcance,
            "confianza": confianza,
        },
        "por_que": por_que,
        "documento": await documento_de(session, p),
        "similares": [{k: v for k, v in s.items() if k != "incumplidos"} for s in similares],
        "intervalo_texto": f"{settings.escalamiento_dias_habiles} días hábiles",
    }


TIPOS_CONTEXTO = (
    "evaluacion_respuesta", "escalado_caso", "competencia_demanda", "riesgo_caso",
    "evaluacion_seguimiento", "arbol_causas_caso",
)  # fmt: skip


async def _punto_de(session: AsyncSession, r: Respuesta, caso_id) -> dict | None:
    """The demand (numbered) or commitment (no number) a response answers, if of that case."""
    if r.demanda_id:
        d = await session.get(Demanda, r.demanda_id)
        return {"numero": d.numero, "texto": d.texto} if d and d.caso_id == caso_id else None
    c = await session.get(Compromiso, r.compromiso_id) if r.compromiso_id else None
    a = await session.get(Acuerdo, c.acuerdo_id) if c else None
    return {"numero": None, "texto": c.texto} if a and a.caso_id == caso_id else None


async def _revision_previa(session: AsyncSession, r: Respuesta) -> dict | None:
    """Latest finished draft review of the same unit on the same demand, made before the reply."""
    if not (r.demanda_id and r.entidad_id):
        return None
    # "Before the reply": the draft's La Paz day is not after the reply's date.
    antes = (
        func.timezone("America/La_Paz", BorradorRespuesta.created_at).cast(Date) <= r.fecha
        if r.fecha
        else BorradorRespuesta.created_at < r.created_at
    )
    b = await session.scalar(
        select(BorradorRespuesta)
        .where(
            BorradorRespuesta.demanda_id == r.demanda_id,
            BorradorRespuesta.entidad_id == r.entidad_id,
            BorradorRespuesta.estado == EstadoBorrador.listo,
            antes,
        )
        .order_by(BorradorRespuesta.created_at.desc())
        .limit(1)
    )
    if b is None or not b.revision:
        return None
    return {
        "fecha": b.created_at.astimezone(LA_PAZ).date().isoformat(),
        "resultado": b.revision["resultado"],
    }


def _caso_de(p: Propuesta):
    """The case a proposal of these types is about; None when its content has no valid id."""
    if p.objeto_tipo in ("escalado_caso", "riesgo_caso", "arbol_causas_caso"):
        return p.objeto_id
    try:
        return uuid.UUID(str((p.contenido or {}).get("caso_id")))
    except ValueError:
        return None


async def _caso_completo(session: AsyncSession, p: Propuesta, caso: Caso) -> dict:
    """The Caso column beside an applied risk: the case as the analyst needs it to judge."""
    muni = await session.get(Municipio, caso.municipio_ine) if caso.municipio_ine else None
    actor = (
        await session.execute(
            select(
                func.coalesce(Organizacion.nombre_normalizado, Persona.nombre),
                CasoActor.persona_id,
                CasoActor.organizacion_id,
            )
            .outerjoin(Organizacion, Organizacion.id == CasoActor.organizacion_id)
            .outerjoin(Persona, Persona.id == CasoActor.persona_id)
            .where(CasoActor.caso_id == caso.id)
            .order_by(CasoActor.rol, CasoActor.created_at)  # demandante first
            .limit(1)
        )
    ).first()
    ficha = actor and await session.scalar(
        select(Conocimiento)
        .where(
            Conocimiento.persona_id == actor[1]
            if actor[1]
            else Conocimiento.organizacion_id == actor[2]
        )
        .order_by(Conocimiento.updated_at.desc())
        .limit(1)
    )
    puntos = []
    for d in await session.scalars(
        select(Demanda).where(Demanda.caso_id == caso.id).order_by(Demanda.numero)
    ):
        e = d.entidad_responsable_id and await session.get(Entidad, d.entidad_responsable_id)
        cargo = d.cargo_competente_id and await session.get(Cargo, d.cargo_competente_id)
        unidad = (e and (e.sigla or e.nombre)) or (cargo and cargo.nombre) or None
        plazo = plazo_efectivo(d)
        puntos.append({"numero": d.numero, "texto": d.texto, "unidad": unidad,
                       "plazo": plazo and plazo.isoformat()})  # fmt: skip
    anterior = await riesgo_caso.ultima_decidida(session, caso.id, antes_de=p.created_at)
    return {
        "codigo": caso.codigo,
        "titulo": caso.titulo,
        "tipo": caso.tipo_origen.value,
        "estado": caso.estado,
        "fase": caso.fase,
        "lugar": f"{muni.nombre}, {muni.departamento}" if muni else None,
        "fecha_inicio": caso.fecha_inicio and caso.fecha_inicio.isoformat(),
        "origen": caso.origen.value,
        "actor": actor
        and {
            "nombre": actor[0],
            "tipo": "persona" if actor[1] else "organizacion",
            "resumen": ficha.resumen if ficha else None,
            "confianza": ficha.confianza if ficha else None,
        },
        "puntos": puntos,
        "riesgo_anterior": anterior and riesgo_caso.nivel_decidido(anterior),
        "aplicado_por_sistema": p.aprobada_por_sistema and p.estado == EstadoPropuesta.aprobada,
        "evaluado_at": p.created_at.isoformat(),
        "confianza": p.confianza,
    }


async def contexto(session: AsyncSession, p: Propuesta, inst: uuid.UUID | None) -> dict | None:
    """What the inbox shows beside evaluator/escalation/competence proposals (not in `contenido`).

    Only for cases of `inst` (rule 8): the endpoint checks it too, this keeps the helper safe.
    """
    if p.objeto_tipo == "fusion_bloqueo":  # may have no case: owned by contenido.institucion_id
        if inst is None or str(inst) != p.contenido.get("institucion_id"):
            return None
        hoy = hoy_la_paz()
        out = {}
        for clave in ("sobrevive", "fusionar"):
            e = await session.get(Evento, uuid.UUID(p.contenido[f"{clave}_id"]))
            # Proposals reach analysts only, so the sources are visible here.
            out[clave] = await bloqueos.vista(session, e, hoy, con_fuentes=True) if e else None
        return out
    if p.objeto_tipo == "evento_medios":  # owned by contenido.institucion_id, like the blockade
        if inst is None or str(inst) != p.contenido.get("institucion_id"):
            return None
        return await medios.contexto(session, p)
    if p.objeto_tipo in ("bloqueo_abc", "levantamiento_abc"):
        if inst is None or str(inst) != p.contenido.get("institucion_id"):
            return None
        return await abc.contexto(session, p)
    if p.objeto_tipo not in TIPOS_CONTEXTO or inst is None:
        return None
    caso_id = _caso_de(p)
    if caso_id is None:
        return None
    caso = await session.scalar(
        select(Caso).where(Caso.id == caso_id, Caso.institucion_propietaria_id == inst)
    )
    if caso is None:
        return None
    if p.objeto_tipo == "riesgo_caso":
        ctx = await riesgo_caso.contexto(session, p, caso)
        return ctx and {**ctx, "caso_completo": await _caso_completo(session, p, caso)}
    if p.objeto_tipo == "arbol_causas_caso":
        return {"arbol_vigente": caso.arbol_causas}
    if p.objeto_tipo == "competencia_demanda":
        d = await session.get(Demanda, p.objeto_id)
        if d is None or d.caso_id != caso.id:
            return None
        return {"demanda": {"numero": d.numero, "texto": d.texto}}
    if p.objeto_tipo == "evaluacion_seguimiento":
        seg = await session.get(Seguimiento, p.objeto_id)
        if seg is None or seg.caso_id != caso.id:
            return None
        doc = await session.get(Documento, seg.documento_id) if seg.documento_id else None
        texto = doc and (doc.texto_extraido or "").strip()
        return {
            "seguimiento": {
                "fecha": seg.fecha and seg.fecha.isoformat(), "situacion": seg.situacion,
                "cite": seg.codice_cite,
            },
            "documento": doc and {"id": str(doc.id), "tiene_texto": bool(texto)},
            "puntos": await avances_hdr.puntos_abiertos(session, caso.id),
        }  # fmt: skip
    if p.objeto_tipo == "evaluacion_respuesta":
        r = await session.get(Respuesta, p.objeto_id)
        punto = await _punto_de(session, r, caso.id) if r else None
        if punto is None:
            return None
        unidad = await session.get(Entidad, r.entidad_id) if r.entidad_id else None
        return {
            "evaluacion": {
                "unidad": (unidad.sigla or unidad.nombre) if unidad else None,
                "cite": r.cite,
                "fecha": r.fecha.isoformat() if r.fecha else None,
                "punto": punto,
                "revision_previa": await _revision_previa(session, r),
            }
        }
    organizacion = await session.scalar(
        select(Organizacion.nombre_normalizado)
        .join(CasoActor, CasoActor.organizacion_id == Organizacion.id)
        .where(CasoActor.caso_id == caso.id, CasoActor.rol == RolActor.demandante)
        .order_by(Organizacion.nombre_normalizado)
    )
    return {"caso": {"estado": caso.estado, "organizacion": organizacion}}


async def resumenes(
    session: AsyncSession, filas: list[Propuesta], casos: dict, inst: uuid.UUID | None
) -> dict:
    """List-row summary per proposal id for the three types: a few queries per page, no N+1.

    Only proposals about cases of `inst` get one (rule 8, on top of the inbox filter).
    """
    out: dict = {}
    pedidos = {p.id: _caso_de(p) for p in filas if p.objeto_tipo in TIPOS_CONTEXTO}
    propios = set(
        await session.scalars(
            select(Caso.id).where(
                Caso.id.in_({c for c in pedidos.values() if c}),
                Caso.institucion_propietaria_id == inst,
            )
        )
    )
    filas = [p for p in filas if pedidos.get(p.id) in propios]
    dem = [p for p in filas if p.objeto_tipo == "competencia_demanda"]
    ev = [p for p in filas if p.objeto_tipo == "evaluacion_respuesta"]
    puntos = {}
    if dem:
        ids = [p.objeto_id for p in dem]
        puntos = {
            i: (c, f"Punto {n} · {t}")
            for i, c, n, t in await session.execute(
                select(Demanda.id, Demanda.caso_id, Demanda.numero, Demanda.texto).where(
                    Demanda.id.in_(ids)
                )
            )
        }
    for p in dem:
        caso_id, texto = puntos.get(p.objeto_id, (None, ""))
        out[p.id] = texto[:160] if caso_id == pedidos[p.id] else ""
    if ev:
        q = (
            select(
                Respuesta.id,
                func.coalesce(Demanda.caso_id, Acuerdo.caso_id),
                Demanda.numero,
                Demanda.texto,
                Compromiso.texto,
            )
            .outerjoin(Demanda, Demanda.id == Respuesta.demanda_id)
            .outerjoin(Compromiso, Compromiso.id == Respuesta.compromiso_id)
            .outerjoin(Acuerdo, Acuerdo.id == Compromiso.acuerdo_id)
            .where(Respuesta.id.in_([p.objeto_id for p in ev]))
        )
        resp = {i: (k, n, d or c) for i, k, n, d, c in await session.execute(q)}
        for p in ev:
            k, n, t = resp.get(p.objeto_id, (None, None, ""))
            ok = k == pedidos[p.id]
            out[p.id] = (f"Punto {n} · {t}" if n else t or "")[:160] if ok else ""
    ids_riesgo = [p.objeto_id for p in filas if p.objeto_tipo == "riesgo_caso"]
    previos = {}
    if ids_riesgo:  # no extra query for pages without risk proposals
        filas_previas = await session.execute(
            select(Caso.id, Caso.riesgo_nivel_validado).where(
                Caso.id.in_(ids_riesgo), Caso.riesgo_estado == "propuesto"
            )
        )
        previos = dict(filas_previas.all())
    for p in filas:
        if p.objeto_tipo == "riesgo_caso":
            out[p.id] = riesgo_caso.resumen(p, previos.get(p.objeto_id))
        elif p.objeto_tipo == "escalado_caso":
            titulo = (casos.get(p.objeto_id) or {}).get("titulo", "")
            out[p.id] = f"Pase a escalado · {titulo}"[:160]
    return out
