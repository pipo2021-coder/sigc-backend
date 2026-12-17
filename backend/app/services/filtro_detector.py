"""The detector's keyword filter lives in the database; words are suggested from missed pliegos.

The list is a comma-separated string, as in `settings.detector_palabras`. A suggestion is a
proposal only an admin may approve: it waits for one, nothing is added by itself (B5-59).
"""

import re

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.detector.agent import normalizar
from app.core.config import settings
from app.core.dates import LA_PAZ
from app.models import Auditoria, CasoHdr, Propuesta, StagingCodiceDocumento, Usuario
from app.models.aprendizaje import Configuracion
from app.models.base import Rol
from app.models.propuesta import EstadoPropuesta
from app.services import carga_simat, etiquetas
from app.services.consultas import sin_tildes

CLAVE = "detector_palabras"
DESCARTADAS = "detector_palabras_descartadas"  # stems the administrator does not want suggested
TIPO = "filtro_detector"
TOP = 10
STEM = 7  # shortcut: a fixed-length prefix stands for the word family; upgrade to a stemmer
MIN_PERDIDOS = 3  # missed pliegos a stem needs as evidence
MAX_RUIDO = 5  # non-pliego hits allowed per missed hit
PALABRA = re.compile(r"^[a-z]{3,40}$")
STOPWORDS = {
    "sobre", "entre", "desde", "hasta", "favor", "cuyo", "cuya", "donde", "cuando", "porque",
    "solicitud", "solicita", "respuesta", "informe", "nota", "carta", "remite", "adjunto",
    "estimado", "saludo", "atenta", "ministerio", "viceministerio", "direccion", "unidad",
    "general", "relacionado", "referencia", "copia", "envio", "presente", "mediante",
}  # fmt: skip
# Prefixes of generic words that match half the corpus: never suggested.
GENERICOS = (
    "contra", "proyec", "solici", "minist", "gobier", "munici", "depart", "nacion", "direcc",
    "inform", "respon", "reunio", "document", "tramite", "public", "present", "remit",
)  # fmt: skip


def _lista(valor: str) -> list[str]:
    return [p.strip() for p in valor.split(",") if p.strip()]


async def palabras_activas(session: AsyncSession) -> list[str]:
    valor = await session.scalar(select(Configuracion.valor).where(Configuracion.clave == CLAVE))
    return _lista(valor or "") or _lista(settings.detector_palabras)  # blank: the env list


async def descartadas(session: AsyncSession) -> list[str]:
    return _lista(
        await session.scalar(select(Configuracion.valor).where(Configuracion.clave == DESCARTADAS))
        or ""
    )


async def detalle(session: AsyncSession) -> list[dict]:
    """The active words with who added each: the initial list, the system (before the ruling of
    12/11/2026 it applied its own suggestions) or an administrator; read from `auditoria`."""
    from app.services.aprobacion_automatica import id_sistema  # noqa: PLC0415  (cycle)

    sistema, quien = await id_sistema(session), {}
    cambios = await session.execute(
        select(Auditoria.usuario_id, Auditoria.fecha, Auditoria.antes, Auditoria.despues)
        .where(Auditoria.objeto_tipo == TIPO, Auditoria.objeto_id == CLAVE)
        .order_by(Auditoria.fecha)
    )
    for usuario_id, fecha, antes, despues in cambios:  # the latest addition of each word wins
        for w in set((despues or {}).get("palabras") or ()) - set(
            (antes or {}).get("palabras") or ()
        ):
            quien[w] = ("sistema" if usuario_id == sistema else "administrador", fecha)
    base = set(_lista(settings.detector_palabras))
    out = []
    for w in await palabras_activas(session):
        origen, fecha = ("base", None) if w in base or w not in quien else quien[w]
        out.append({
            "palabra": w, "origen": origen,
            "fecha": fecha.astimezone(LA_PAZ).date().isoformat() if fecha else None,
        })  # fmt: skip
    return out


def _raices(referencia: str) -> set[str]:
    """Candidate stems of one reference: words of 5+ letters, not generic."""
    out = set()
    for w in re.findall(r"[a-z]+", normalizar(referencia or "")):
        raiz = w[:STEM]
        if len(w) >= 5 and w not in STOPWORDS and raiz not in STOPWORDS \
                and not raiz.startswith(GENERICOS):  # fmt: skip
            out.add(raiz)
    return out


async def _perdidos(session: AsyncSession, activas: list[str]) -> list[dict]:
    institucion = await carga_simat.institucion_simat(session)
    return await etiquetas.falsos_negativos(session, institucion, activas)


async def sugerir(session: AsyncSession) -> list[tuple[str, int]]:
    """Stems from the missed pliegos, best first: many misses contain it, few other documents."""
    activas = await palabras_activas(session)
    conteo: dict[str, int] = {}
    for fn in await _perdidos(session, activas):
        for raiz in _raices(fn["referencia"]):
            conteo[raiz] = conteo.get(raiz, 0) + 1
    activas_n = [normalizar(p) for p in activas]
    fuera = set(await descartadas(session))
    conteo = {
        k: n for k, n in conteo.items()
        if n >= MIN_PERDIDOS and k not in fuera
        and not any(a and (a in k or k in a) for a in activas_n)
    }  # fmt: skip
    S = StagingCodiceDocumento
    con_caso = select(CasoHdr.nur).where(CasoHdr.fuente == S.archivo)
    puntuado = []
    for stem, aciertos in sorted(conteo.items(), key=lambda x: -x[1])[: TOP * 3]:
        ruido = await session.scalar(
            select(func.count())
            .select_from(S)
            .where(
                sin_tildes(S.payload["referencia"].astext).contains(stem),
                S.payload["nur"].astext.not_in(con_caso),
            )
        )  # documents containing it that belong to no case: not pliegos
        if ruido <= MAX_RUIDO * aciertos:
            puntuado.append((stem, aciertos, ruido))
    puntuado.sort(key=lambda x: (-x[1], x[2]))
    return [(s, n) for s, n, _ in puntuado[:TOP]]


async def proponer(session: AsyncSession) -> Propuesta | None:
    pendiente = await session.scalar(
        select(Propuesta.id).where(
            Propuesta.objeto_tipo == TIPO,
            Propuesta.estado.in_((EstadoPropuesta.pendiente, EstadoPropuesta.requiere_revision)),
        )
    )
    if pendiente is not None:
        return None
    sugeridas = await sugerir(session)
    palabras = [s for s, _ in sugeridas]
    if not palabras:
        return None
    # distinct missed pliegos that contain any suggested stem
    perdidos = await _perdidos(session, await palabras_activas(session))
    evidencia = sum(1 for fn in perdidos if _raices(fn["referencia"]) & set(palabras))
    p = Propuesta(
        agente="detector", objeto_tipo=TIPO, estado=EstadoPropuesta.pendiente,
        contenido={"agregar": palabras, "evidencia": evidencia, "por_palabra": dict(sugeridas)},
        justificacion="Palabras frecuentes en pliegos que el filtro descartó.",
    )  # fmt: skip
    session.add(p)
    try:  # B5-59: it waits for the administrator; the system never applies it
        await session.commit()
    except IntegrityError:  # a concurrent run won the unique index
        await session.rollback()
        return None
    return p


async def aplicar(session: AsyncSession, p: Propuesta, usuario: Usuario) -> None:
    if usuario.rol != Rol.admin:
        raise carga_simat.CargaError("Solo un administrador puede cambiar el filtro.", 403)
    nuevas = (p.contenido or {}).get("agregar")
    if not (
        isinstance(nuevas, list)
        and 1 <= len(nuevas) <= 20
        and all(isinstance(w, str) and PALABRA.fullmatch(w) for w in nuevas)
    ):
        raise carga_simat.CargaError("Las palabras de la propuesta no son válidas.", 422)
    await _candado(session)
    antes = await palabras_activas(session)
    fuera = await descartadas(session)  # discarded after the suggestion was written: skipped
    despues = antes + [w for w in dict.fromkeys(nuevas) if w not in antes and w not in fuera]
    if despues == antes:  # nothing to add: said plainly, no empty audit row
        raise carga_simat.CargaError(
            "No quedaba ninguna palabra por agregar: todas se descartaron o ya están en la "
            "lista. Rechace la propuesta para que el sistema pueda sugerir otras."
        )
    await _guardar(session, usuario, antes, despues, fuera, fuera)


async def _candado(session: AsyncSession) -> None:
    """Both lists are read, changed and written whole: one writer at a time, until its commit
    (an advisory lock, because either configuration row may not exist yet)."""
    await session.execute(select(func.pg_advisory_xact_lock(func.hashtext(CLAVE))))


async def _poner(session: AsyncSession, clave: str, palabras: list[str], usuario: Usuario) -> None:
    fila = await session.get(Configuracion, clave)
    if fila is None:
        session.add(
            Configuracion(clave=clave, valor=",".join(palabras), actualizado_por=usuario.id)
        )
    else:
        fila.valor, fila.actualizado_por = ",".join(palabras), usuario.id


async def _guardar(
    session: AsyncSession, usuario: Usuario, antes: list[str], despues: list[str],
    fuera_antes: list[str], fuera: list[str],
) -> None:  # fmt: skip
    """Both lists and the audit row (rule 5); `detalle` reads who added what from these rows."""
    if despues != antes:
        await _poner(session, CLAVE, despues, usuario)
    if fuera != fuera_antes:
        await _poner(session, DESCARTADAS, fuera, usuario)
    session.add(
        Auditoria(
            usuario_id=usuario.id, accion="actualizar", objeto_tipo=TIPO, objeto_id=CLAVE,
            antes={"palabras": antes, "descartadas": fuera_antes},
            despues={"palabras": despues, "descartadas": fuera},
        )
    )  # fmt: skip


def _valida(palabra: str, usuario: Usuario) -> None:
    if usuario.rol != Rol.admin:
        raise carga_simat.CargaError("Solo un administrador puede cambiar el filtro.", 403)
    if not PALABRA.fullmatch(palabra):
        raise carga_simat.CargaError("La palabra no es válida.", 422)


async def descartar(session: AsyncSession, palabra: str, usuario: Usuario) -> None:
    """The administrator takes a word out: off the list if it was added to it (the initial ones
    stay), and never suggested again until `permitir`."""
    _valida(palabra, usuario)
    if palabra in _lista(settings.detector_palabras):
        raise carga_simat.CargaError("Esa palabra es de la lista inicial: no se quita desde aquí.")
    await _candado(session)
    antes, fuera_antes = await palabras_activas(session), await descartadas(session)
    despues = [w for w in antes if w != palabra]
    fuera = fuera_antes + [palabra] * (palabra not in fuera_antes)
    if despues != antes or fuera != fuera_antes:
        await _guardar(session, usuario, antes, despues, fuera_antes, fuera)


async def permitir(session: AsyncSession, palabra: str, usuario: Usuario) -> None:
    """Undo of `descartar`: the word may be suggested again (it is not added back)."""
    _valida(palabra, usuario)
    await _candado(session)
    activas, fuera_antes = await palabras_activas(session), await descartadas(session)
    if palabra in fuera_antes:
        fuera = [w for w in fuera_antes if w != palabra]
        await _guardar(session, usuario, activas, activas, fuera_antes, fuera)
