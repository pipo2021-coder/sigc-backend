"""Recommender agent: per case, the plain texts the authority reads ("Hoy" screen, daily report),
what comes next and 1-4 grounded recommendations.

It writes only `recomendacion_caso` (a cache, not a business table), so the project rules rule 1 holds.
Contacts (table `contacto`) never reach the prompt: a person is named only as a registered actor.
"""

import hashlib
import logging
import re
import uuid
from datetime import datetime
from pathlib import Path
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents import llm
from app.agents.recomendador.schema import Salida
from app.core import dates
from app.core.context import user_id_var
from app.core.dates import ahora
from app.models import (
    Acuerdo,
    Cargo,
    Caso,
    CasoActor,
    Compromiso,
    Demanda,
    Escalamiento,
    Evento,
    Organizacion,
    Persona,
    RecomendacionCaso,
    Seguimiento,
    TipoEvento,
    Usuario,
)
from app.models.base import Rol
from app.models.evento import EstadoEvento
from app.services import escalera, gasto_ia, urgencias
from app.services.parecidos import antecedentes as buscar_antecedentes
from app.services.parecidos_desenlace import parecidos_con_lecciones

log = logging.getLogger("sigc.agents.recomendador")
AGENTE = "recomendador"
# v6: a new case still gets 1-4 recommendations reasoned from its own data;
# v5: the case's current data win over what an older follow-up says (eval of 12/11, r08);
# v4: unreviewed AI text, follow-ups ground «qué hacemos», no button (B4-23, B4-27);
# v3: no authority decision; v2: never write phones, CI or e-mails
PROMPT_VERSION = "prompt_v6"
PROMPT = (Path(__file__).parent / f"{PROMPT_VERSION}.md").read_text(encoding="utf-8")
MAX_TEXTO = 20_000  # same cap as evaluador: a huge pliego must not blow the prompt
SEGUIMIENTOS = 10  # the latest follow-ups the model reads for «qué hacemos»
CODIGO = re.compile(r"SIGC-\d{4}-T?\d+", re.I)
VIGENTES = (EstadoEvento.anunciado, EstadoEvento.activo, EstadoEvento.intermitente)
OMITIDO = "[dato omitido]"
# CI-like numbers: 6-10 digits, optional complement ("-1B") and department ("LP"). Not after a
# word character or "-", so case codes (SIGC-2026-00031) and ISO dates are never hit.
# An unformatted amount is kept when a currency marker precedes it ("Bs 1500000", "$us 250000")
# or a currency word follows it ("1500000 bolivianos"); grouped amounts are llm._CONTACTO's job.
_CI = re.compile(
    r"(?P<monto>(?i:bs\.?|\$us|\$|usd)\s?\d{4,}(?!\d)|(?<![\w-])\d{4,}\s?(?i:bolivianos|d[oó]lares)\b)"
    r"|(?<![\w-])\d{6,10}(?:-\d[A-Z])?(?:\s?(?:LP|CB|SC|OR|PT|CH|TJ|BE|PD)\b)?(?![\d-])"
)


def lector(institucion_id: UUID) -> Usuario:
    """Transient analyst-like reader (never saved): the institution's whole view (rule 8)."""
    # never session.add() it: it is only a scope for filtrar_casos, not a real account
    return Usuario(rol=Rol.analista, institucion_id=institucion_id, activo=True)


def huella(texto: str) -> str:
    """Fingerprint of the exact user prompt (`armar_usuario`): whatever the model reads (title,
    texts, sector, holders...) regenerates when it changes, and the two cannot drift (B4-03)."""
    return hashlib.sha256(f"{PROMPT_VERSION}|{texto}".encode()).hexdigest()


def _f(valor) -> str:
    return valor.strftime("%d/%m/%Y") if valor else "sin fecha"


def _seccion(titulo: str, lineas: list[str]) -> str:
    return f"{titulo}\n" + ("\n".join(lineas) if lineas else "(ninguno)")


def armar_usuario(
    caso,
    puntos,
    compromisos,
    eventos,
    escalamientos,
    encargados,
    lecciones,
    antecedentes,
    actores,
    seguimientos=(),
) -> str:
    """`eventos`: (Evento, type name); `escalamientos`: (Escalamiento, cargo name | None);
    `encargados`: object id -> cargo names; `lecciones`: `parecidos_con_lecciones` output;
    `actores`: (rol, organization name | None, person name | None, person cargo | None);
    `seguimientos`: the latest Seguimiento rows, newest first (what the ministry registered)."""

    def tiene(obj) -> str:
        nombres = encargados.get(obj.id) or []
        return f" | lo tiene: {nombres[0]}" if nombres else ""

    cabeza = [
        f"Título: {caso.titulo}",
        f"Estado: {caso.estado} | Fase: {caso.fase or 'sin fase'} | Sector: "
        f"{caso.sector_id or 'sin sector'} | Desde: {_f(caso.fecha_inicio)}",
    ]
    if caso.descripcion:
        cabeza.append(f"Resumen: {caso.descripcion[:MAX_TEXTO]}")
    pts = [
        f"- Punto {p.numero} [{p.estado}, plazo {_f(p.plazo)}] {p.texto}{tiene(p)}" for p in puntos
    ]
    comp = [f"- [{c.estado}, vence {_f(c.fecha_limite)}] {c.texto}{tiene(c)}" for c in compromisos]
    med = [
        f"- {tipo} ({e.estado}, desde {_f(e.inicio)})"
        + (f" en {e.tramo_texto or e.ruta}" if e.tramo_texto or e.ruta else "")
        + (f", unas {e.personas_estimadas} personas" if e.personas_estimadas else "")
        for e, tipo in eventos
    ]
    esc = [
        f"- {x.motivo} ({x.objeto_tipo}), escalón {x.escalon}"
        + (f", ahora en: {cargo}" if cargo else "")
        + f", desde {_f(x.iniciado_at)}"
        for x, cargo in escalamientos
    ]
    act = [
        f"- {rol}: organización {org}"
        if org
        else f"- {rol}: persona {per} ({cargo or 'sin cargo'})"
        for rol, org, per, cargo, *_ in actores
        if org or per
    ]
    par = [
        f"- {i['codigo']} ({i['anio']}) {i['titulo']} | {i['desenlace']} | {i['resumen']}"
        for i in lecciones.get("casos") or []
    ]
    lec = lecciones.get("lecciones") or {}
    for clave, nombre in (("funciono", "Funcionó"), ("no_funciono", "No funcionó")):
        par += [f"  {nombre}: {x['texto']} [{', '.join(x['casos'])}]" for x in lec.get(clave, [])]
    seg = [
        f"- {_f(s.fecha)}"
        + (f" [{s.tipo_dialogo}]" if s.tipo_dialogo else "")
        + f" {(s.situacion or 'sin texto')[:2000]}"
        for s in seguimientos
    ]
    ant = [
        f"- {a['codigo']} ({a['anio']}) {a['titulo']} | estado {a['estado']} | {a['organizacion']}"
        for a in antecedentes
    ]
    return "\n\n".join([
        _seccion("CASO", cabeza),
        _seccion("PUNTOS", pts)[:MAX_TEXTO],
        _seccion("COMPROMISOS", comp),
        _seccion("MEDIDAS DE PRESIÓN", med),
        _seccion("ESCALAMIENTOS ABIERTOS", esc),
        _seccion("SEGUIMIENTOS RECIENTES", seg)[:MAX_TEXTO],
        _seccion("Actores", act),
        _seccion("Casos parecidos", par),
        _seccion("Antecedentes (otros casos de la misma organización)", ant),
    ])  # fmt: skip


def omitir_datos(texto: str) -> str:
    """Rule 3 hard stop on the model's output: phones and e-mails (the notices' detector) and
    CI-like numbers become OMITIDO."""
    return _CI.sub(lambda m: m["monto"] or OMITIDO, llm.quitar_contactos(texto, OMITIDO))


def _cadenas(valor) -> list[str]:
    if isinstance(valor, str):
        return [valor]
    hijos = valor.values() if isinstance(valor, dict) else valor if isinstance(valor, list) else []
    return [t for v in hijos for t in _cadenas(v)]


def _sin_datos(pieza) -> bool:
    """False when any text of the piece carries a phone, CI or e-mail: the piece is dropped."""
    return pieza is None or all(omitir_datos(t) == t for t in _cadenas(pieza.model_dump()))


def _cita_solo_dadas(pieza, dadas: set[str]) -> bool:
    """A piece citing a case code it was not given (in `casos` or inside `datos`) is dropped."""
    if pieza is None:
        return True
    en_datos = {c.upper() for d in pieza.sustento.datos for c in CODIGO.findall(d)}
    return {c.upper() for c in pieza.sustento.casos} | en_datos <= {c.upper() for c in dadas}


async def generar(
    session: AsyncSession, caso_id: UUID, forzar: bool = False, usuario_id: UUID | None = None
) -> RecomendacionCaso | None:
    """`usuario_id`: who asked for it («Volver a generar»): the audit row names them (B4-28)."""
    caso = await session.get(Caso, caso_id)
    if caso is None or caso.estado == "cerrado":  # a closed case is read-only: no model
        return None
    inst = caso.institucion_propietaria_id
    puntos = list(
        await session.scalars(
            select(Demanda).where(Demanda.caso_id == caso_id).order_by(Demanda.numero)
        )
    )
    compromisos = list(
        await session.scalars(
            select(Compromiso)
            .join(Acuerdo, Acuerdo.id == Compromiso.acuerdo_id)
            .where(Acuerdo.caso_id == caso_id)
            # every list in a fixed order: the fingerprint is the prompt, and a row that only
            # moved must not pay for a new call (review of 12/11)
            .order_by(Compromiso.created_at, Compromiso.id)
        )
    )
    eventos = (
        await session.execute(
            select(Evento, TipoEvento.nombre)
            .join(TipoEvento, TipoEvento.codigo == Evento.tipo_evento_id)
            .where(
                Evento.caso_id == caso_id,
                Evento.fusionado_en_id.is_(None),
                Evento.estado.in_(VIGENTES),
            )
            .order_by(Evento.inicio.nullslast(), Evento.id)
        )
    ).all()
    escalamientos = (
        await session.execute(
            select(Escalamiento, Cargo.nombre)
            .outerjoin(Cargo, Cargo.id == Escalamiento.cargo_id)
            .where(Escalamiento.caso_id == caso_id, Escalamiento.resuelto_at.is_(None))
            .order_by(Escalamiento.iniciado_at, Escalamiento.id)
        )
    ).all()
    actores = (
        await session.execute(
            select(
                CasoActor.rol,
                Organizacion.nombre_normalizado,
                Persona.nombre,
                Persona.cargo,
                CasoActor.organizacion_id,
                CasoActor.persona_id,
            )
            .outerjoin(Organizacion, Organizacion.id == CasoActor.organizacion_id)
            .outerjoin(Persona, Persona.id == CasoActor.persona_id)
            .where(CasoActor.caso_id == caso_id)
            .order_by(CasoActor.rol, CasoActor.organizacion_id, CasoActor.persona_id)
        )
    ).all()
    seguimientos = list(
        await session.scalars(
            select(Seguimiento)
            .where(Seguimiento.caso_id == caso_id)
            .order_by(
                Seguimiento.fecha.desc().nullslast(),
                Seguimiento.created_at.desc(),
                Seguimiento.id,
            )
            .limit(SEGUIMIENTOS)
        )
    )
    usuario = lector(inst)
    lecciones = await parecidos_con_lecciones(session, caso, usuario)
    antecedentes = await buscar_antecedentes(session, caso, usuario)
    dadas = {i["codigo"] for i in lecciones.get("casos") or []} | {
        a["codigo"] for a in antecedentes
    }
    memo: dict = {}
    encargados = {}
    for obj in (*puntos, *compromisos):
        try:
            encargados[obj.id] = [
                c.nombre for c in await escalera.encargados(session, obj, inst, memo)
            ]
        except ValueError:  # a cycle in the cargo tree: the point shows without a holder
            encargados[obj.id] = []
    texto = armar_usuario(
        caso,
        puntos,
        compromisos,
        eventos,
        escalamientos,
        encargados,
        lecciones,
        antecedentes,
        actores,
        seguimientos,
    )
    h = huella(texto)
    fila = await session.get(RecomendacionCaso, caso_id)
    if fila is not None and fila.huella == h and not forzar:
        return fila

    if not await gasto_ia.presupuesto_disponible(session):  # B4-29: monthly cap reached
        log.warning("recomendador: presupuesto de IA agotado", extra={"caso_id": str(caso_id)})
        return None
    try:
        res = await llm.completar_json(PROMPT, texto, Salida, agente=AGENTE)
    except Exception as e:  # provider down: nothing is stored, the next run retries
        log.warning("recomendador: error del modelo (%s)", type(e).__name__)
        return None
    if res.datos is None:
        log.warning("recomendador: salida inválida tras reintento (%s)", caso_id)
        return None

    datos = res.datos
    piezas = (*datos.recomendaciones, datos.que_viene)
    if n := sum(not _cita_solo_dadas(p, dadas) for p in piezas):
        log.warning("recomendador: %d pieza(s) citan casos no dados (%s)", n, caso_id)
    if n := sum(not _sin_datos(p) for p in piezas):
        log.warning("recomendador: %d pieza(s) con teléfono, CI o correo (%s)", n, caso_id)

    def vale(p) -> bool:
        return _cita_solo_dadas(p, dadas) and _sin_datos(p)

    t = datos.textos
    textos = t.model_copy(
        update={k: omitir_datos(getattr(t, k)) for k in ("titulo", "que_piden", "que_hacemos")}
    )
    if textos != t:
        log.warning("recomendador: textos con teléfono, CI o correo, omitidos (%s)", caso_id)
    contenido = datos.model_copy(
        update={
            "textos": textos,
            "recomendaciones": [r for r in datos.recomendaciones if vale(r)],
            "que_viene": datos.que_viene if vale(datos.que_viene) else None,
        }
    ).model_dump(mode="json")

    # What Hoy checks before showing these texts: the case as the model read it (B4-03).
    contenido["firma_caso"] = urgencias.firma_caso(caso, puntos, compromisos)
    token = user_id_var.set(usuario_id) if usuario_id else None
    try:
        return await _guardar(session, caso_id, fila, h, contenido)
    finally:
        if token is not None:
            user_id_var.reset(token)


def _aplicar(fila: RecomendacionCaso, h: str, contenido: dict) -> None:
    fila.huella, fila.version_prompt, fila.contenido = h, PROMPT_VERSION, contenido
    fila.valoraciones = []  # the ratings were for the texts being replaced (B2-19)
    fila.actualizado_at = ahora()  # only the agent bumps it, not ratings


async def _guardar(session, caso_id, fila, h, contenido) -> RecomendacionCaso:
    nueva = fila is None
    fila = fila or RecomendacionCaso(caso_id=caso_id)
    _aplicar(fila, h, contenido)
    session.add(fila)
    try:
        await session.commit()
    except IntegrityError:
        if not nueva:
            raise
        # another run inserted the row first (the sweep and "Recomendar" at once): update it
        await session.rollback()
        fila = await session.get(RecomendacionCaso, caso_id, populate_existing=True)
        _aplicar(fila, h, contenido)
        await session.commit()
    return fila


async def urgentes(session: AsyncSession, ahora: datetime | None = None) -> int:
    """Runs `generar` for every case on today's urgent list of each institution with active
    authorities or analysts; cases with a current fingerprint are reused. Returns cases seen."""
    ahora = ahora or dates.ahora()
    instituciones = list(
        await session.scalars(
            select(Usuario.institucion_id)
            .where(
                Usuario.activo,
                Usuario.rol.in_((Rol.autoridad, Rol.analista)),
                Usuario.institucion_id.is_not(None),
            )
            .distinct()
        )
    )
    vistos = 0
    for inst in instituciones:
        try:
            lista = await urgencias.armar(session, lector(inst), ahora)
        except Exception:  # one institution's list failing must not stop the others
            log.exception("recomendador: falló la lista de urgencias de %s", inst)
            await session.rollback()
            continue
        ids = {i["caso"]["id"] for i in lista["items"] if i.get("caso")}
        for cid in ids:
            vistos += 1
            try:
                await generar(session, uuid.UUID(cid))
            except Exception:  # one broken case must not stop the others
                log.exception("recomendador: falló el caso %s", cid)
                await session.rollback()
    return vistos
