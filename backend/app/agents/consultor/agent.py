"""Consultor of the "Hoy" screen: answers questions about the user's institution in two model
calls. The first picks queries from the closed catalog (consultas.py), the second writes the
answer from their results. It never writes: no `propuesta`, no business table, no cache."""

import json
import logging
from datetime import date, datetime
from pathlib import Path

from sqlalchemy.ext.asyncio import AsyncSession

from app.agents import llm
from app.agents.consultor.consultas import contexto_catalogos, ejecutar
from app.agents.consultor.schema import Cita, Plan
from app.agents.consultor.schema import Respuesta as RespuestaIA
from app.core.config import settings
from app.core.dates import LA_PAZ
from app.models import Usuario

log = logging.getLogger("sigc.agents.consultor")
AGENTE = "consultor"
# v3 / respuesta_v2: sector, escalations, 48 h, totals and notices (B4-26, B4-30)
PROMPT_VERSION = "prompt_v3"
PROMPT_RESPUESTA_VERSION = "prompt_respuesta_v2"
_DIR = Path(__file__).parent
PROMPT_PLAN = (_DIR / f"{PROMPT_VERSION}.md").read_text(encoding="utf-8")
PROMPT_RESPUESTA = (_DIR / f"{PROMPT_RESPUESTA_VERSION}.md").read_text(encoding="utf-8")
MAX_HISTORIAL = 6  # turns kept from the browser's history
MAX_JSON = 40_000  # characters of query results sent to the answer call
FILAS_SI_LARGO = 8
TIMEOUT_S = 30  # someone is waiting at the screen: fail fast instead of the global LLM timeout

NO_ENTIENDO = "No pude entender la pregunta. Pruebe con otra formulación."
FUERA_DE_TEMA = "Solo puedo responder sobre los casos, bloqueos y plazos de su institución."
SIN_DATO = "No tengo ese dato."
NO_DISPONIBLE = "El consultor no está disponible ahora. Intente en unos minutos."


def _encabezado(historial: list[dict], hoy: date) -> list[str]:
    lineas = [f"Hoy es {hoy:%d/%m/%Y}."]
    if turnos := historial[-MAX_HISTORIAL:]:
        lineas += ["", "Conversación previa:"]
        lineas += [
            f"{'Usuario' if t['rol'] == 'usuario' else 'Consultor'}: {t['texto']}" for t in turnos
        ]
    return lineas


def armar_plan_usuario(pregunta: str, historial: list[dict], hoy: date, catalogos: dict) -> str:
    lineas = _encabezado(historial, hoy)
    lineas += [
        "",
        "Departamentos: " + ", ".join(catalogos.get("departamentos", [])) + ".",
        "Sectores: " + ", ".join(catalogos.get("sectores", [])) + ".",
        f"Municipios: los {len(catalogos.get('municipios', []))} municipios del catálogo INE; "
        "usá el nombre tal como se escribe.",
        "",
        f"Pregunta: {pregunta}",
    ]
    return "\n".join(lineas)


def _json(x) -> str:
    return json.dumps(x, ensure_ascii=False, default=str)


def _recortar(resultados: list[dict]) -> tuple[str, list[dict], list[str]]:
    """Results as the model sees them: (json, results kept, note). Too long → first 8 rows per
    query, then drop rows from the longest query until it fits; citas only for kept rows."""
    datos = _json(resultados)
    if len(datos) <= MAX_JSON:
        return datos, resultados, []
    cortos = [r | {"filas": r["filas"][:FILAS_SI_LARGO]} for r in resultados]
    while len(_json(cortos)) > MAX_JSON and any(r["filas"] for r in cortos):
        largo = max(cortos, key=lambda r: len(r["filas"]))
        largo["filas"] = largo["filas"][:-1]
    # the model cannot cite rows it did not see
    cortos = [
        r | {"citas": [c for c in r["citas"] if c["id"] in _json(r["filas"])]} for r in cortos
    ]
    nota = f"(Por tamaño, se muestran solo las primeras {FILAS_SI_LARGO} filas de cada consulta.)"
    return _json(cortos)[:MAX_JSON], cortos, [nota]


def armar_respuesta_usuario(
    pregunta: str, historial: list[dict], resultados: list[dict], hoy: date
) -> str:
    datos, _, nota = _recortar(resultados)
    lineas = _encabezado(historial, hoy)
    lineas += ["", "Resultados de las consultas:", datos, *nota, "", f"Pregunta: {pregunta}"]
    return "\n".join(lineas)


def filtrar_citas(citas: list[Cita], resultados: list[dict]) -> list[dict]:
    """Only citas the queries returned (the model cannot cite what it did not see)."""
    conocidas = {(c["tipo"], c["id"]): c for r in resultados for c in r["citas"]}
    out = []
    for c in citas:
        hit = conocidas.get((c.tipo, c.id))
        if hit and hit not in out:
            out.append({"tipo": hit["tipo"], "id": hit["id"], "codigo": hit["codigo"]})
    return out


async def _modelo(sistema: str, usuario: str, esquema, **kw):
    return await llm.completar_json(
        sistema, usuario, esquema, agente=AGENTE,
        timeout_seconds=min(settings.llm_timeout_seconds, TIMEOUT_S), **kw,
    )  # fmt: skip


async def _ejecutar_todas(session: AsyncSession, user: Usuario, consultas, ahora) -> list[dict]:
    resultados = []
    for c in consultas:
        try:
            resultados.append(await ejecutar(session, user, c, ahora))
        except Exception:
            log.exception("consultor: falló la consulta %s", c.nombre)
            # read-only: a failed query must not abort the transaction for the next ones
            await session.rollback()
            if user in session:  # rollback expires the request's user; reload it
                await session.refresh(user)
    return resultados


async def responder(
    session: AsyncSession, user: Usuario, pregunta: str, historial: list[dict], ahora: datetime
) -> dict:
    hoy = ahora.astimezone(LA_PAZ).date()
    quien = {"usuario": str(user.id), "institucion": str(user.institucion_id),
             "rol": user.rol.value}  # fmt: skip
    # `ia`: the answer text was written by the model (the screen marks it, B4-30)
    salida = {"respuesta": NO_ENTIENDO, "citas": [], "consultas": [], "sin_datos": True,
              "fuera_de_tema": False, "prompt_version": PROMPT_VERSION,
              "prompt_respuesta_version": PROMPT_RESPUESTA_VERSION, "ia": False}  # fmt: skip
    tokens, error = 0, False
    try:
        catalogos = await contexto_catalogos(session)
        usuario = armar_plan_usuario(pregunta, historial, hoy, catalogos)
        plan = await _modelo(PROMPT_PLAN, usuario, Plan, contexto=catalogos)
        tokens += plan.tokens
        if plan.datos is not None and plan.datos.fuera_de_tema:
            salida |= {"respuesta": FUERA_DE_TEMA, "sin_datos": False, "fuera_de_tema": True}
        elif plan.datos is not None:
            salida["consultas"] = [c.model_dump(mode="json") for c in plan.datos.consultas]
            resultados = await _ejecutar_todas(session, user, plan.datos.consultas, ahora)
            usuario = armar_respuesta_usuario(pregunta, historial, resultados, hoy)
            resp = await _modelo(PROMPT_RESPUESTA, usuario, RespuestaIA)
            tokens += resp.tokens
            if resp.datos is None:
                salida["respuesta"] = SIN_DATO
            else:
                salida |= {
                    "respuesta": resp.datos.respuesta,
                    "citas": filtrar_citas(resp.datos.citas, _recortar(resultados)[1]),
                    "sin_datos": resp.datos.sin_datos or not any(r["filas"] for r in resultados),
                    "ia": True,
                }
    except Exception:  # provider down, timeout, rate limit, context too long: never a 500
        log.exception("consultor: falló la llamada al modelo")
        salida |= {"respuesta": NO_DISPONIBLE, "citas": [], "sin_datos": True, "ia": False}
        error = True
    # never log the rows: they may hold contacts (analysts see phones)
    registro = quien | {
        "pregunta": pregunta, "consultas": salida["consultas"], "citas": salida["citas"],
        "sin_datos": salida["sin_datos"], "fuera_de_tema": salida["fuera_de_tema"],
        "tokens": tokens, "prompt_version": PROMPT_VERSION,
        "prompt_respuesta_version": PROMPT_RESPUESTA_VERSION, "error": error,
    }  # fmt: skip
    log.info("consultor %s", _json(registro))
    return salida
