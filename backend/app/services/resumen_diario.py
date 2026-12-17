"""One morning digest per analyst with only what needs their decision (spec B.7).

One `Alerta` per analyst (objeto_tipo "usuario", key: objeto_id + tipo), re-armed every business
day: `enviada_at` and the per-recipient flags reset so the mailer sends it again. The content is
built at send time by `armar`, so the mail never shows stale numbers; if nothing is left by then,
no mail goes out.
"""

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import filtrar_casos
from app.api.propuestas import filtro_bandeja
from app.core.config import settings
from app.core.dates import LA_PAZ, hoy_la_paz
from app.models import Alerta, Caso, CasoActor, Organizacion, Persona, Propuesta, Usuario
from app.models.alerta import NivelAlerta, TipoAlerta
from app.models.aprendizaje import MuestraRevision
from app.models.base import Rol
from app.models.propuesta import EstadoPropuesta
from app.services.asignacion import feriados
from app.services.propuestas import de_la_institucion

MAX_ANTIGUAS = 10
# Their own mails/blocks: not counted again as "critical alerts".
_APARTE = (TipoAlerta.resumen_diario, TipoAlerta.falta_documento)


async def armar(session: AsyncSession, usuario: Usuario) -> dict | None:
    """What awaits this analyst, or None when nothing does. Filtered by their institution."""
    revision, documentos = [], []
    # The same filter as the Validación inbox, so the counts match what the analyst sees there.
    pendientes = await session.scalars(
        select(Propuesta)
        .where(
            *await filtro_bandeja(session, usuario),
            Propuesta.estado == EstadoPropuesta.requiere_revision,
        )
        .order_by(Propuesta.created_at)
    )
    for p in pendientes:
        c = p.contenido or {}
        if c.get("falta_documento"):
            org = (c.get("deteccion") or {}).get("organizacion") or "organización sin identificar"
            documentos.append({"nur": c.get("nur") or "sin hoja de ruta", "organizacion": org})
        else:
            revision.append(
                {
                    "referencia": c.get("referencia") or c.get("nur") or "sin referencia",
                    "desde": p.created_at.astimezone(LA_PAZ).date(),
                }
            )
    muestras = 0
    for p in await session.scalars(
        select(Propuesta)
        .join(MuestraRevision, MuestraRevision.propuesta_id == Propuesta.id)
        .where(~MuestraRevision.revisada, ~Propuesta.historica)
    ):
        muestras += await de_la_institucion(session, p, usuario, estricto=True)
    criticas = list(
        await session.scalars(
            select(Alerta.tipo).where(
                Alerta.nivel == NivelAlerta.critica,
                Alerta.tipo.not_in(_APARTE),
                Alerta.destinatarios.contains([{"usuario_id": str(usuario.id)}]),
                ~Alerta.leida_por.contains([str(usuario.id)]),
            )
        )
    )
    # actors the system linked with doubt (low-confidence research): rule 8 scope
    por_confirmar = await session.execute(
        filtrar_casos(
            select(Caso.codigo, func.coalesce(Organizacion.nombre_normalizado, Persona.nombre))
            .join(CasoActor, CasoActor.caso_id == Caso.id)
            .outerjoin(Organizacion, Organizacion.id == CasoActor.organizacion_id)
            .outerjoin(Persona, Persona.id == CasoActor.persona_id)
            .where(CasoActor.por_confirmar)
            .order_by(CasoActor.created_at),
            usuario,
        )
    )
    actores = [{"caso": c, "nombre": n} for c, n in por_confirmar]
    if not (revision or documentos or muestras or criticas or actores):
        return None
    return {
        "revision_total": len(revision),
        "revision_antiguas": revision[:MAX_ANTIGUAS],
        "muestras": muestras,
        "documentos": documentos,
        "criticas": [str(t) for t in criticas],
        "actores_por_confirmar": actores,
        "enlace": f"{settings.sigc_url}/validacion",
    }


def texto(resumen: dict) -> str:
    """The digest body, shared by the mail and the simulation summary."""
    lineas = []
    if resumen["revision_total"]:
        lineas.append(f"Propuestas por validar: {resumen['revision_total']}")
        lineas += [f"  - {r['referencia']} (desde {r['desde']:%d/%m/%Y})"
                   for r in resumen["revision_antiguas"]]  # fmt: skip
    if resumen["muestras"]:
        lineas.append(f"Muestras de aprobación automática por revisar: {resumen['muestras']}")
    if resumen["documentos"]:
        lineas.append(f"Escaneos por subir: {len(resumen['documentos'])}")
        lineas += [f"  - {d['nur']} ({d['organizacion']})" for d in resumen["documentos"]]
    if resumen.get("actores_por_confirmar"):
        lineas.append(f"Actores por confirmar: {len(resumen['actores_por_confirmar'])}")
        lineas += [f"  - {a['caso']}: {a['nombre']}" for a in resumen["actores_por_confirmar"]]
    if resumen["criticas"]:
        lineas.append(f"Alertas críticas abiertas: {len(resumen['criticas'])}")
    return "\n".join(lineas)


async def generar(session: AsyncSession) -> int:
    """Arms today's digest for each active analyst with something pending; returns how many."""
    hoy = hoy_la_paz()
    if hoy.weekday() >= 5 or hoy in feriados():
        return 0
    n = 0
    analistas = await session.scalars(
        select(Usuario).where(Usuario.activo, Usuario.rol == Rol.analista)
    )
    for u in analistas:
        if await armar(session, u) is None:
            continue
        alerta = await session.scalar(
            select(Alerta).where(Alerta.objeto_id == u.id, Alerta.tipo == TipoAlerta.resumen_diario)
        )
        if alerta is None:
            alerta = Alerta(
                tipo=TipoAlerta.resumen_diario, objeto_tipo="usuario", objeto_id=u.id,
                nivel=NivelAlerta.info,
            )  # fmt: skip
            session.add(alerta)
        else:
            ultima = alerta.enviada_at or alerta.updated_at  # unsent: when it was last armed
            if ultima.astimezone(LA_PAZ).date() >= hoy:
                continue  # armed or sent today; an older unsent one is stale: re-arm
        alerta.destinatarios = [{"usuario_id": str(u.id), "email": u.email, "nombre": u.nombre}]
        alerta.leida_por = []  # unread again: it is a new day's digest
        alerta.enviada_at = None
        n += 1
    await session.commit()
    return n
