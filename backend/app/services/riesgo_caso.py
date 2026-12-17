"""Agent risk on a case: the proposal is mirrored on the case; approval/rejection live here too."""

from datetime import datetime, time

from sqlalchemy import false, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.riesgo import rubrica
from app.core.audit import audit_bulk
from app.core.dates import LA_PAZ, ahora, hoy_la_paz
from app.models import Alerta, Caso, Propuesta
from app.models.alerta import NivelAlerta, TipoAlerta
from app.models.propuesta import EstadoPropuesta
from app.services import riesgo_cola
from app.services.carga_simat import CargaError
from app.services.riesgo import recalcular_riesgo

ALTOS = ("alto", "critico")


async def reflejar(session: AsyncSession, p: Propuesta) -> None:
    """Show a fresh `riesgo_caso` proposal on its case, marked as not yet validated."""
    caso = await session.get(
        Caso, p.objeto_id, with_for_update={"key_share": True}, populate_existing=True
    )
    caso.riesgo_calculado = p.contenido["numero"]
    caso.riesgo_nivel = p.contenido["calculo"]["nivel"]
    caso.riesgo_estado = "propuesto"
    caso.riesgo_propuesta_id = p.id


def _validar(p: Propuesta) -> None:
    if "calculo" not in p.contenido:  # requiere_revision: the agent never produced a score
        raise CargaError("La evaluación no se pudo completar; rechácela.", status=422)


async def aplicar(
    session: AsyncSession, p: Propuesta, correccion: dict | None, usuario=None
) -> None:
    """Approve (as proposed) or correct (analyst's level, band center) and validate it.
    `usuario` is who decided (None or the system user: applied by the system)."""
    _validar(p)
    caso = await session.get(
        Caso, p.objeto_id, with_for_update={"key_share": True}, populate_existing=True
    )
    nivel = (correccion or {}).get("nivel") or p.contenido["calculo"]["nivel"]
    numero = rubrica.centro(nivel) if correccion else p.contenido["numero"]
    previo = caso.riesgo_nivel_validado  # the level in force before this one
    caso.riesgo_calculado = caso.riesgo_validado = numero
    caso.riesgo_nivel = caso.riesgo_nivel_validado = nivel
    caso.riesgo_estado = "validado"
    caso.riesgo_propuesta_id = p.id  # in force now (a "no_sube" one was not reflected)
    # On the way up into Alto/Crítico, and again from Alto to Crítico (Álvaro, 2026-11-01).
    # B3-25: under manual priority the agent's level is not the case's: no notice.
    sube = previo not in ALTOS or (nivel == "critico" and previo == "alto")
    if nivel in ALTOS and sube and caso.riesgo_manual is None:
        from app.agents.deadlines.agent import _destinatarios  # noqa: PLC0415 (import cycle)
        from app.services.aprobacion_automatica import SISTEMA_EMAIL  # noqa: PLC0415 (cycle)

        por = None if usuario is None or usuario.email == SISTEMA_EMAIL else usuario.nombre
        destinatarios = await _destinatarios(session, None, caso.institucion_propietaria_id)
        alerta = insert(Alerta).values(
            tipo=TipoAlerta.riesgo_alto,
            nivel=NivelAlerta.critica if nivel == "critico" else NivelAlerta.advertencia,
            objeto_tipo="caso",
            objeto_id=caso.id,
            destinatarios=[d | {"por": por} for d in destinatarios],  # who set it, for the mail
        )
        riesgo_cola.marcar_envio(session, "alertas")  # sent on commit, not at the next tick
        inicio_hoy = datetime.combine(hoy_la_paz(), time(), LA_PAZ)
        # One row per case, reused: a new rise into Alto/Crítico shows as new and is sent again,
        # at most once a day, unless it now reaches Crítico (B3-25).
        await session.execute(
            alerta.on_conflict_do_update(
                index_elements=["objeto_id", "tipo"],
                where=(Alerta.created_at < inicio_hoy)
                | (
                    (Alerta.nivel != NivelAlerta.critica)
                    & (alerta.excluded.nivel == NivelAlerta.critica)
                ),
                set_={
                    "nivel": alerta.excluded.nivel,
                    "destinatarios": alerta.excluded.destinatarios,
                    "created_at": ahora(),
                    "enviada_at": None,
                    "leida_at": None,
                    "leida_por": [],
                },
            )
        )
        audit_bulk(session, "alerta", {"agente": "riesgo", "caso_id": str(caso.id), "nivel": nivel})


def nivel_decidido(p: Propuesta) -> str:
    """The level a decided evaluation put in force: the analyst's correction, else the agent's."""
    return (p.correccion or {}).get("nivel") or p.contenido["calculo"]["nivel"]


async def ultima_decidida(session: AsyncSession, caso_id, antes_de=None) -> Propuesta | None:
    """The newest applied evaluation of the case (optionally created before `antes_de`)."""
    q = select(Propuesta).where(
        Propuesta.agente == "riesgo",
        Propuesta.objeto_tipo == "riesgo_caso",
        Propuesta.objeto_id == caso_id,
        Propuesta.historica.is_(False),
        Propuesta.estado.in_((EstadoPropuesta.aprobada, EstadoPropuesta.corregida)),
    )
    if antes_de is not None:
        q = q.where(Propuesta.created_at < antes_de)
    return await session.scalar(
        q.order_by(Propuesta.revisado_at.desc().nulls_last(), Propuesta.created_at.desc()).limit(1)
    )


async def no_sube(session: AsyncSession, p: Propuesta) -> bool:
    """After a person set the level (approved, or corrected the system's), a new evaluation
    that does not raise it still applies but is marked `no_sube` and always sampled. Signal: the
    newest decided evaluation is not one the system approved untouched (a correction turns it
    `corregida`)."""
    caso = await session.get(Caso, p.objeto_id)
    if "calculo" not in p.contenido or caso is None or caso.riesgo_nivel_validado is None:
        return False
    v = await ultima_decidida(session, caso.id)
    if v is None or (v.estado == EstadoPropuesta.aprobada and v.aprobada_por_sistema):
        return False
    nuevo = p.contenido["calculo"]["nivel"]
    return rubrica.NIVELES.index(nuevo) <= rubrica.NIVELES.index(caso.riesgo_nivel_validado)


async def revertir(session: AsyncSession, p: Propuesta) -> None:
    """Rejected: back to the last validated agent level, else to the daily formula."""
    caso = await session.get(
        Caso, p.objeto_id, with_for_update={"key_share": True}, populate_existing=True
    )
    if caso.riesgo_propuesta_id != p.id:
        return  # an older or failed evaluation: nothing visible to undo
    if caso.riesgo_validado is not None:
        caso.riesgo_calculado = caso.riesgo_validado
        caso.riesgo_nivel = caso.riesgo_nivel_validado
        caso.riesgo_estado = "validado"
        # Point back at the validated evaluation so the file keeps its reasons.
        v = await ultima_decidida(session, caso.id)  # never an imported (historical) one
        caso.riesgo_propuesta_id = v and v.id
    else:
        caso.riesgo_estado, caso.riesgo_nivel = "formula", None
        caso.riesgo_propuesta_id = None
        await recalcular_riesgo(session, caso)


def razones(p: Propuesta, n: int = 4) -> list[dict]:
    """The agent's plain reasons with their quotes, strongest first (weight x points)."""
    c = p.contenido
    fuertes = sorted(
        (f for f, pts in c["puntos"].items() if pts),
        key=lambda f: rubrica.PESOS[f] * c["puntos"][f],
        reverse=True,
    )
    return [{"texto": c["razones"][f], "cita": c["evidencias"].get(f)} for f in fuertes[:n]]


async def contexto(session: AsyncSession, p: Propuesta, caso: Caso) -> dict | None:
    if "calculo" not in p.contenido:
        return None
    previo = caso.riesgo_nivel_validado if caso.riesgo_estado == "propuesto" else None
    return {
        "riesgo": {
            "nivel": p.contenido["calculo"]["nivel"],
            "nivel_anterior": previo,
            "provisional": p.contenido["calculo"]["provisional"],
            "razones": razones(p),
        }
    }


def resumen(p: Propuesta, previo: str | None) -> str:
    if "calculo" not in p.contenido:
        return "Riesgo: no se pudo evaluar"
    nivel = p.contenido["calculo"]["nivel"].capitalize().replace("Critico", "Crítico")
    cabeza = f"{previo.capitalize().replace('Critico', 'Crítico')} → {nivel}" if previo else nivel
    primera = (razones(p, 1) or [{"texto": ""}])[0]["texto"]
    return f"Riesgo: {cabeza} · {primera}"[:160]


def provisional_sql(c=Caso):
    """SQL twin of the case file's `provisional`: a still-proposed agent level the agent marked so
    (validated or manual-priority levels are not provisional).
    `c` as in riesgo_vigente_sql; needs Propuesta outer-joined on its riesgo_propuesta_id."""
    marca = Propuesta.contenido["calculo"]["provisional"].as_boolean()
    vivo = (c.riesgo_estado == "propuesto") & c.riesgo_manual.is_(None)
    return func.coalesce(marca & vivo, false())
