"""Preventive alert without a case: a delayed PRISMA project in a risk zone.

Risk zone, per institution: a municipio whose semáforo was alto/crítico in the last 90 days, or
one within 30 km of a live blockade of the institution. One alert row per project (unique on
objeto, tipo), created when it first qualifies (never refreshed); every institution concerned
adds its analysts to it, each recipient with its own institution's reason (rule 8, B3-24).
Projects that already are a case `Palanca` are skipped."""

from datetime import date, timedelta

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import audit_bulk
from app.models import Alerta, Palanca, Proyecto, SemaforoMunicipio, Usuario
from app.models.alerta import NivelAlerta, TipoAlerta
from app.models.base import Rol
from app.services.prisma import atrasado, presente

VENTANA_DIAS = 90
RADIO_BLOQUEO_M = 30_000

# Municipios within range of each live blockade (its point, else its municipio), nearest first.
_BLOQUEOS = text("""
SELECT m.codigo_ine, min(ST_Distance(m.geom::geography, COALESCE(e.geom, me.geom)::geography)) d
FROM evento e LEFT JOIN municipio me ON me.codigo_ine = e.municipio_ine
JOIN municipio m ON ST_DWithin(m.geom::geography, COALESCE(e.geom, me.geom)::geography, :radio)
WHERE e.tipo_evento_id = 'bloqueo' AND e.estado IN ('activo', 'intermitente')
  AND e.fusionado_en_id IS NULL AND e.institucion_id = :inst
GROUP BY m.codigo_ine
""")


async def _zona(session: AsyncSession, inst, hoy: date) -> dict[str, str]:
    """codigo_ine -> reason. The semáforo reason wins when both apply."""
    zona: dict[str, str] = {}
    for cod, d in await session.execute(_BLOQUEOS, {"radio": RADIO_BLOQUEO_M, "inst": inst}):
        zona[cod] = f"bloqueo activo a {round(d / 1000)} km"
    filas = await session.execute(
        select(SemaforoMunicipio.codigo_ine, SemaforoMunicipio.fecha, SemaforoMunicipio.nivel)
        .where(
            SemaforoMunicipio.institucion_id == inst,
            SemaforoMunicipio.nivel.in_(("alto", "critico")),
            SemaforoMunicipio.fecha >= hoy - timedelta(days=VENTANA_DIAS),
        )
        .order_by(SemaforoMunicipio.fecha)  # the latest date ends up in the dict
    )
    for cod, f, nivel in filas:
        zona[cod] = f"semáforo {'crítico' if nivel == 'critico' else nivel} el {f:%d/%m}"
    return zona


async def alertar(session: AsyncSession, hoy: date) -> int:
    """Creates the missing alerts; returns how many. Commits."""
    creadas = 0
    instituciones = await session.scalars(
        select(Usuario.institucion_id)
        .where(Usuario.activo, Usuario.rol == Rol.analista, Usuario.institucion_id.is_not(None))
        .distinct()
    )
    for inst in list(instituciones):
        zona = await _zona(session, inst, hoy)
        if not zona:
            continue
        proyectos = list(
            await session.scalars(
                select(Proyecto).where(
                    Proyecto.municipio_ine.in_(zona),
                    atrasado(hoy),
                    presente(),
                    Proyecto.id.not_in(select(Palanca.proyecto_id)),
                )
            )
        )
        existentes = {
            a.objeto_id: a
            for a in await session.scalars(
                select(Alerta).where(
                    Alerta.tipo == TipoAlerta.proyecto_en_riesgo,
                    Alerta.objeto_id.in_([p.id for p in proyectos]),
                )
            )
        }
        analistas = list(
            await session.scalars(
                select(Usuario).where(
                    Usuario.activo, Usuario.rol == Rol.analista, Usuario.institucion_id == inst
                )
            )
        )
        mios = {str(u.id) for u in analistas}
        for p in proyectos:
            motivo = zona[p.municipio_ine]
            previa = existentes.get(p.id)
            if previa is not None:
                if not mios & {d.get("usuario_id") for d in previa.destinatarios}:
                    previa.destinatarios = [
                        *previa.destinatarios,
                        *({"usuario_id": str(u.id), "email": u.email, "nombre": u.nombre,
                           "motivo": motivo} for u in analistas),
                    ]  # fmt: skip
                    previa.enviada_at = None  # mail the new ones; the others keep `enviado`
                    creadas += 1
                continue
            r = await session.execute(
                pg_insert(Alerta)
                .values(
                    tipo=TipoAlerta.proyecto_en_riesgo,
                    nivel=NivelAlerta.advertencia,
                    objeto_tipo="proyecto",
                    objeto_id=p.id,
                    destinatarios=[
                        {
                            "usuario_id": str(u.id),
                            "email": u.email,
                            "nombre": u.nombre,
                            "motivo": motivo,
                        }
                        for u in analistas
                    ],
                )  # fmt: skip
                .on_conflict_do_nothing()
                .returning(Alerta.id)
            )
            if (fila := r.scalar()) is not None:
                creadas += 1
                audit_bulk(
                    session,
                    "alerta",
                    {"agente": "riesgo_preventivo", "tipo": "proyecto_en_riesgo", "id": str(fila)},
                )
    await session.commit()
    return creadas
