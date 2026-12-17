"""Recent mistakes as few-shot examples: appended to the user text, never to the prompt files.

Flow: `cargar` builds a pool of candidates once per run (cache dict owned by the caller, no module
state), `elegir` drops the object under evaluation and caps the block, per call.
"""

import json
import logging
import uuid
from dataclasses import dataclass

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models import (
    Cargo,
    Caso,
    Demanda,
    Etiqueta,
    Propuesta,
    StagingCodiceDocumento,
)
from app.models.aprendizaje import FuenteEtiqueta
from app.models.propuesta import EstadoPropuesta
from app.services.codice_unidades import columna_oficina

log = logging.getLogger("sigc.ejemplos")

MAX_ENTRADA = 2_000
MAX_RENDER = 800  # chars of each rendered propuesta / correcto
MAX_BLOQUE = 6_000  # chars of all examples together: they are paid for on every call
# Bookkeeping and echoes of the input: the agent does not answer them, so they only cost tokens.
RUIDO = frozenset(
    "telefonos tokens ejemplos intentos hash_registro catalogos revision municipio_ine caso_id "
    "error razones evidencias evidencia_medida_estatal calculo parecidos fuente nur cite fecha "
    "referencia "
    "institucion_remitente con_texto_hdr deteccion_original".split()
)
ENCABEZADO = "EJEMPLOS DE CORRECCIONES ANTERIORES"


@dataclass
class Ejemplo:
    propuesta_id: uuid.UUID
    entrada: str
    propuesta: dict
    correcto: dict | str
    objeto_id: uuid.UUID | None = None
    caso_id: uuid.UUID | None = None


async def _entrada(session: AsyncSession, p: Propuesta) -> tuple[str, uuid.UUID | None]:
    """What the agent read for that object, rebuilt from it (proposals do not store the text),
    and the case it belongs to."""
    # Lazy imports: the agents import this module.
    if p.objeto_tipo == "competencia_demanda":
        d = await session.get(Demanda, p.objeto_id)
        return (d.texto, d.caso_id) if d else ("", None)
    if p.objeto_tipo == "riesgo_caso":
        from app.agents.riesgo.texto import texto_del_caso as texto_riesgo

        caso = await session.get(Caso, p.objeto_id)
        return (await texto_riesgo(session, caso), caso.id) if caso else ("", None)
    if p.objeto_tipo == "clasificacion_caso_existente":
        from app.agents.classifier.casos import texto_del_caso as texto_caso

        caso = await session.get(Caso, p.objeto_id)
        return (await texto_caso(session, caso), caso.id) if caso else ("", None)
    if p.objeto_tipo == "clasificacion_caso":
        from app.agents.classifier.agent import texto_del_caso as texto_clasificador
        from app.agents.normalizer import config as normalizer_config
        from app.agents.normalizer.agent import AGENTE as NORMALIZER

        # The classifier reads the normalizer's clean record, not the raw payload.
        limpio = await session.scalar(
            select(Propuesta.contenido)
            .where(
                Propuesta.agente == NORMALIZER,
                Propuesta.version_prompt == normalizer_config.VERSION,
                Propuesta.objeto_tipo == "staging_simat_caso",
                Propuesta.objeto_id == p.objeto_id,
            )
            .order_by(Propuesta.created_at.desc())
            .limit(1)
        )
        if not limpio or limpio.get("excluir"):
            return "", None
        # shortcut: no seguimientos/contacts in the example input; add if examples look thin
        return texto_clasificador(limpio["limpio"], []), None
    if p.objeto_tipo == "caso_codice":
        from app.agents.detector.agent import _mensaje

        fila = await session.get(StagingCodiceDocumento, p.objeto_id)
        return (_mensaje(fila.payload, ""), None) if fila else ("", None)
    return "", None


def _de_la_institucion(objeto_tipo: str, institucion_id: uuid.UUID):
    """Only case-bound objects have an owner; the staging ones all belong to the ministry."""
    if objeto_tipo == "competencia_demanda":
        return Propuesta.objeto_id.in_(
            select(Demanda.id)
            .join(Caso, Caso.id == Demanda.caso_id)
            .where(Caso.institucion_propietaria_id == institucion_id)
        )
    if objeto_tipo == "riesgo_caso":
        return Propuesta.objeto_id.in_(
            select(Caso.id).where(Caso.institucion_propietaria_id == institucion_id)
        )
    return None


async def _cargo_correcto(session: AsyncSession, et: Etiqueta, institucion_id) -> dict | None:
    """The cargo of the office CÓDICE says attended, in the closed list the agents answer with."""
    d = et.detalle or {}
    oficina = d.get("area_atendida")
    if oficina is None and d.get("areas"):
        oficina = d["areas"][0]
    if oficina is None:
        return None
    columna = columna_oficina(Cargo, d.get("fuente"))  # labels without fuente are v1
    q = select(Cargo).where(columna == oficina, Cargo.activo.is_(True))
    if institucion_id is not None:
        q = q.where(Cargo.institucion_id == institucion_id)
    cargo = await session.scalar(q.order_by(Cargo.nombre, Cargo.id).limit(1))
    if cargo is None:
        return None
    nombre = f"{cargo.nombre} ({cargo.unidad})" if cargo.unidad else cargo.nombre
    return {"cargo_id": str(cargo.id), "nombre": nombre}


async def _armar(session, p: Propuesta, et: Etiqueta | None, institucion_id) -> Ejemplo | None:
    corregida = p.estado == EstadoPropuesta.corregida and p.correccion is not None
    if p.objeto_tipo == "riesgo_caso":
        # Only an analyst's correction says what the level should have been.
        if not corregida or not p.correccion.get("nivel"):
            return None
        correcto: dict | str = (
            f"Nivel correcto según el analista: {p.correccion['nivel']}. Motivo: {p.motivo or '-'}"
        )
    elif corregida:
        correcto = _compacto(p.correccion)
    elif et is not None and et.fuente == FuenteEtiqueta.codice and not et.correcta:
        correcto = await _cargo_correcto(session, et, institucion_id)
        if correcto is None:
            return None  # no cargo maps to the office: nothing the agent could answer
    else:
        return None
    entrada, caso_id = await _entrada(session, p)
    if not entrada:
        return None
    return Ejemplo(
        p.id,
        entrada[:MAX_ENTRADA],
        _compacto(p.contenido),
        correcto,
        p.objeto_id,
        p.objeto_id if p.objeto_tipo == "riesgo_caso" else caso_id,
    )


async def cargar(
    session: AsyncSession,
    agente: str,
    objeto_tipo: str,
    n: int = 5,
    institucion_id: uuid.UUID | None = None,
    cache: dict | None = None,
) -> list[Ejemplo]:
    """Pool of the newest mistakes (2n, so exclusions still leave n). `cache` is a dict the
    caller keeps for one run: the same (agent, type, institution) is built only once."""
    if not settings.ejemplos_activos:
        return []
    clave = (agente, objeto_tipo, institucion_id)
    if cache is not None and clave in cache:
        return cache[clave]
    corregida = and_(
        Propuesta.estado == EstadoPropuesta.corregida, Propuesta.correccion.isnot(None)
    )
    q = (
        select(Propuesta, Etiqueta)
        .outerjoin(Etiqueta, Etiqueta.propuesta_id == Propuesta.id)
        .where(
            Propuesta.agente == agente,
            Propuesta.objeto_tipo == objeto_tipo,
            Propuesta.historica.is_(False),  # ruling: historical proposals never teach
            or_(  # only mistakes teach something
                corregida,
                and_(Etiqueta.fuente == FuenteEtiqueta.codice, Etiqueta.correcta.is_(False)),
            ),
        )
        .order_by(Propuesta.created_at.desc(), Propuesta.id)
    )
    if (
        institucion_id is not None
        and (f := _de_la_institucion(objeto_tipo, institucion_id)) is not None
    ):
        q = q.where(f)
    pool: list[Ejemplo] = []
    saltadas = 0
    # shortcut: looks at 4n rows; raise if the warning below shows up often
    for p, et in (await session.execute(q.limit(n * 4))).all():
        try:
            async with session.begin_nested():  # a bad row must not poison the transaction
                e = await _armar(session, p, et, institucion_id)
        except Exception as exc:  # one bad row never aborts a run; no row content in the log
            log.warning(
                "ejemplos: propuesta %s no se pudo reconstruir (%s)", p.id, type(exc).__name__
            )
            saltadas += 1
            continue
        if e is None:
            saltadas += 1
            continue
        pool.append(e)
        if len(pool) == 2 * n:
            break
    if len(pool) < n and saltadas:
        log.warning(
            "ejemplos: %s/%s con %d de %d pedidos (%d filas descartadas)",
            agente, objeto_tipo, len(pool), n, saltadas,
        )  # fmt: skip
    if cache is not None:
        cache[clave] = pool
    return pool


def elegir(
    pool: list[Ejemplo],
    n: int = 5,
    excluir_objeto_id: uuid.UUID | None = None,
    excluir_caso_id: uuid.UUID | None = None,
) -> list[Ejemplo]:
    """Newest first, without the object under evaluation (nor its case), within the size cap."""
    salida, usado = [], 0
    for e in pool:
        if excluir_objeto_id is not None and e.objeto_id == excluir_objeto_id:
            continue
        if excluir_caso_id is not None and e.caso_id == excluir_caso_id:
            continue
        usado += len(_bloque(e)) + 5
        if usado > MAX_BLOQUE:
            usado -= len(_bloque(e)) + 5
            continue  # a smaller, older one may still fit
        salida.append(e)
        if len(salida) == n:
            break
    return salida


async def ejemplos_para(
    session: AsyncSession,
    agente: str,
    objeto_tipo: str,
    n: int = 5,
    institucion_id: uuid.UUID | None = None,
    excluir_objeto_id: uuid.UUID | None = None,
    excluir_caso_id: uuid.UUID | None = None,
    cache: dict | None = None,
) -> list[Ejemplo]:
    pool = await cargar(session, agente, objeto_tipo, n, institucion_id, cache)
    return elegir(pool, n, excluir_objeto_id, excluir_caso_id)


def _compacto(d: dict) -> dict:
    return {k: v for k, v in d.items() if k not in RUIDO}


def _bloque(e: Ejemplo) -> str:
    def dump(x):
        t = x if isinstance(x, str) else json.dumps(x, ensure_ascii=False, default=str)
        return t[:MAX_RENDER]

    correcto = (
        dump(e.correcto)
        if isinstance(e.correcto, str)
        else f"Respuesta correcta: {dump(e.correcto)}"
    )
    return f"Entrada:\n{e.entrada}\nPropuesta: {dump(e.propuesta)}\n{correcto}"


def con_ejemplos(usuario: str, ejemplos: list[Ejemplo]) -> str:
    if not ejemplos:
        return usuario
    return f"{usuario}\n\n{ENCABEZADO}\n" + "\n---\n".join(_bloque(e) for e in ejemplos)


def tokens_aprox(ejemplos: list[Ejemplo]) -> int:
    """Rough overhead the examples add to each call (about 4 chars per token)."""
    return sum(len(_bloque(e)) for e in ejemplos) // 4
