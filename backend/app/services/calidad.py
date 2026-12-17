"""Data-quality summary of the SIMAT migration, shared by the API and etl/report.py."""

import re
from collections import Counter
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.normalizer import config
from app.agents.normalizer.agent import AGENTE
from app.agents.normalizer.rules import has_mojibake, is_date_field, is_test_value, parse_date
from app.core.config import settings
from app.core.dates import hoy_la_paz
from app.models import (
    Caso,
    Demanda,
    Propuesta,
    Proyecto,
    StagingSimatCaso,
    StagingSimatPunto,
    StagingSimatPuntoSeguimiento,
    StagingSimatSeguimiento,
)
from app.models.base import Calidad, Origen
from app.services import prisma
from app.services.prisma import FLAGS as FLAGS_PRISMA

REGLAS = {
    "mojibake": "Texto con codificación rota (mojibake)",
    "fecha_cero": "Fecha 0000-00-00",
    "fecha_anterior_2000": "Fecha anterior al año 2000",
    "fecha_ilegible": "Fecha con formato ilegible",
    "seguimiento_antecedente": "Antecedente: seguimiento anterior al registro del caso",
    "valor_prueba": "Valor de prueba",
    "valor_vacio": 'Marcador vacío (p. ej. "0" en medidas de presión)',
    "ubicacion_todos": 'Ubicación "TODOS" (pasa a alcance departamental o nacional)',
    "ubicacion_ine": "Municipio resuelto contra el catálogo INE",
    "departamento_no_reconocido": "Departamento no reconocido",
    "municipio_no_reconocido": "Municipio no reconocido",
    "municipio_ambiguo": "Municipio ambiguo",
    "contacto_omitido": "Contacto de la fuente omitido",
    "fase_sin_mapeo": "Fase sin equivalente en el catálogo",
    "tendencia_sin_mapeo": "Tendencia sin equivalente en el catálogo",
    "medida_presion_sin_mapeo": "Medida de presión sin equivalente en el catálogo",
}
# How each problem ends (B5-46). "corregido": the normalizer fixes it and a check proves it is
# gone. "por_revisar": it is in the proposal's `revision` list and waits for a person. The rest
# are "resuelto": the rule applied is the whole job (a municipality matched, a contact left out).
_DESPUES = {
    "mojibake": "mojibake",
    "valor_prueba": "valor_prueba",
    "fecha_cero": "fecha_invalida",
    "fecha_anterior_2000": "fecha_invalida",
    "fecha_ilegible": "fecha_invalida",
}
# The rule that takes what a check still finds when no rule of the record had named it.
_SIN_REGLA = {
    "mojibake": "mojibake",
    "valor_prueba": "valor_prueba",
    "fecha_invalida": "fecha_ilegible",
}
_POR_REVISAR = {
    "departamento_no_reconocido", "municipio_no_reconocido", "municipio_ambiguo",
    "fase_sin_mapeo", "tendencia_sin_mapeo", "medida_presion_sin_mapeo",
}  # fmt: skip
_ABIERTAS = ("pendiente", "requiere_revision")
TABLAS = {
    "staging_simat_caso": "casos",
    "staging_simat_seguimiento": "seguimientos",
    "staging_simat_punto": "puntos",
    "staging_simat_punto_seguimiento": "seguimientos_de_puntos",
}
_STAGING = {
    "staging_simat_caso": StagingSimatCaso,
    "staging_simat_seguimiento": StagingSimatSeguimiento,
    "staging_simat_punto": StagingSimatPunto,
    "staging_simat_punto_seguimiento": StagingSimatPuntoSeguimiento,
}
_CAMPOS = {"descripcion": "Descripción", "situacionactual": "Situación actual", "tipo": "Tipo"}
_PRUEBA = re.compile(r"valor de prueba en (\w+): (.*)", re.DOTALL)
CORTE_SIMAT = 200  # simat_conciliacion cuts both values there, without a mark


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for v in value.values():
            yield from _strings(v)
    elif isinstance(value, list):
        for v in value:
            yield from _strings(v)


def _remaining(limpio: dict) -> set[str]:
    """Problems still present after normalization (all should be zero)."""
    left = set()
    if any(has_mojibake(s) for s in _strings(limpio)):
        left.add("mojibake")
    if any(is_test_value(s) for s in _strings(limpio)):
        left.add("valor_prueba")
    for campo, valor in limpio.items():
        if is_date_field(campo) and isinstance(valor, str) and parse_date(valor)[1]:
            left.add("fecha_invalida")
    return left


async def _prisma(session: AsyncSession) -> dict:
    """Last PRISMA load and how many projects carry each quality flag."""
    # A project PRISMA no longer has is not a project of the total (Proyectos does not count it)
    # nor a quality warning (B5-54).
    presente = prisma.presente()
    claves = [k for k in FLAGS_PRISMA if k not in ("municipios", "ausente_en_prisma")]
    marcas = [Proyecto.flags_calidad[k].as_boolean().is_(True) for k in claves]
    fila = (
        await session.execute(
            select(
                func.count().filter(presente),
                func.count().filter(~presente),
                # projects with at least one mark: a project with three marks is one warning
                func.count().filter(presente, or_(*marcas)),
                # past its end date and PRISMA does not say its state: bad data, not a late work
                func.count().filter(presente, prisma.plazo_sin_estado(hoy_la_paz())),
                *(func.count().filter(presente, m) for m in marcas),
            ).where(Proyecto.origen == Origen.prisma)
        )
    ).one()
    # the load as every screen tells it (B5-04): one reading, in services/prisma
    carga = await prisma.ultima_carga(session) or {}
    return {
        "ultima_carga": carga.get("fecha"),
        "aviso": carga.get("aviso"),
        "incompleta": bool(carga.get("incompleta")),
        "leidos": carga.get("leidos"),
        "vigentes": carga.get("vigentes"),
        "total": fila[0],
        "ausentes": fila[1],
        "con_avisos": fila[2],
        "plazo_sin_estado": fila[3],
        "flags": dict(zip(claves, fila[4:], strict=True)),
    }


async def _staging(session: AsyncSession, historico: list) -> dict:
    """What was copied from the SIMAT, as the Histórico counts it (B5-26): its cases, and the
    children of those cases that the SIMAT still has."""
    ids = [str(f.payload.get("id")) for f in historico]
    staging = {"casos": len(historico)}
    for nombre, model in _STAGING.items():
        if model is StagingSimatCaso:
            continue
        staging[TABLAS[nombre]] = await session.scalar(
            select(func.count())
            .select_from(model)
            .where(model.payload["idprincipal"].astext.in_(ids), model.ausente_desde.is_(None))
        )
    return staging


async def _migracion(session: AsyncSession, historico: list, excluidos: list) -> dict:
    """Progress of the migration (B5-58): every case of the history once. Which case is the
    ministry's own and which is already in the SIGC is decided in services/carga_simat."""
    from app.services.carga_simat import casos_de_simat, del_ministerio_simat

    por_id = {sid: f for f in historico if (sid := _entero(f.payload.get("id"))) is not None}
    en_sigc = await casos_de_simat(session, list(por_id))
    fuera = {p.objeto_id for p in excluidos if p.objeto_tipo == "staging_simat_caso"}
    cuenta: Counter[str] = Counter()
    for sid, f in por_id.items():
        if sid in en_sigc:
            cuenta["en_sigc"] += 1
        elif f.id in fuera:
            cuenta["excluidos"] += 1
        elif not del_ministerio_simat(f.payload.get("institucion")):
            cuenta["no_migran"] += 1  # marked for every institution: in the history, not migrated
        elif f.ausente_desde is not None:
            cuenta["ausentes"] += 1  # the SIMAT no longer has it (B5-17)
        else:
            cuenta["esperan"] += 1
    partes = ("en_sigc", "excluidos", "no_migran", "ausentes", "esperan")
    return {"casos": len(por_id)} | {k: cuenta[k] for k in partes}


def motivo(p) -> str | None:
    """Why a proposal is excluded or waits, in plain words: no rule keys or field names (B5-49)."""
    c = p.contenido
    if c.get("excluir"):
        texto = c.get("motivo_exclusion") or ""
        if m := _PRUEBA.fullmatch(texto):
            campo = _CAMPOS.get(m.group(1), m.group(1).replace("_", " ").capitalize())
            return f"Valor de prueba en «{campo}»: {m.group(2)}"
        return texto[:1].upper() + texto[1:] or None
    if c.get("revision"):
        codigos = sorted(set(c["revision"]))
        return "Revisar: " + ", ".join(REGLAS.get(r, r.replace("_", " ")) for r in codigos) + "."
    return p.justificacion


def contar(propuestas) -> dict:
    """The counts of the summary from the normalizer's proposals (pure: no database)."""
    antes: Counter[str] = Counter()
    restan: Counter[str] = Counter()  # by rule: what the normalizer should have fixed and is there
    abiertos: Counter[str] = Counter()  # by rule: what still waits for a person
    excluidos, pendientes = [], []
    variantes = organizaciones = personas = sin_corregir = 0
    for p in propuestas:
        c = p.contenido
        abierta = p.estado.value in _ABIERTAS
        if p.objeto_tipo == "organizacion":
            organizaciones += 1
            variantes += 1 + len(c.get("alias", []))
        elif p.objeto_tipo == "actor_posible_persona":
            # Rule 3 changed on 31/10: persons are actors and these are no longer created. Only
            # the old ones still open are something to do (B5-50).
            personas += abierta
        else:
            revision = set(c.get("revision", []))
            reglas = {cb["regla"] for cb in c.get("cambios", [])} | revision
            # What is still there after normalizing counts against the rules this record had
            # for it, so no rule shows more left than it found. Left with no rule that named
            # it, it is a problem nobody had seen: counted before and after.
            for control in _remaining(c.get("limpio", {})):
                suyas = {r for r in reglas if _DESPUES.get(r) == control} or {_SIN_REGLA[control]}
                reglas |= suyas
                restan.update(suyas)
                sin_corregir += 1
            antes.update(reglas)
            if c.get("excluir"):
                # A test record is left out of the migration: nobody has to approve it and no
                # screen could (B5-47). It is listed as excluded, not as pending.
                excluidos.append(p)
                continue
            if abierta:
                abiertos.update(revision)
        if p.estado.value == "requiere_revision":
            pendientes.append(p)

    def problema(regla: str, descripcion: str) -> dict:
        if regla in _DESPUES:
            tipo, despues = "corregido", restan.get(regla, 0)
        elif regla in _POR_REVISAR:
            tipo, despues = "por_revisar", abiertos.get(regla, 0)
        else:
            tipo, despues = "resuelto", 0
        return {
            "regla": regla,
            "descripcion": descripcion,
            "antes": antes.get(regla, 0),
            "despues": despues,
            "tipo": tipo,
        }

    return {
        "propuestas": {"total": len(propuestas), **Counter(p.estado.value for p in propuestas)},
        "problemas": [problema(r, d) for r, d in REGLAS.items()],
        # one number for the pill: the date rules share one check, so it is not a sum of rows
        "por_revisar": sum(abiertos.values()) + sin_corregir,
        "organizaciones": {
            "variantes": variantes,
            "organizaciones": organizaciones,
            "posibles_personas": personas,
        },
        "excluidos": excluidos,
        "pendientes": pendientes,
    }


def _entero(v) -> int | None:
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


async def _referencias(session: AsyncSession, propuestas) -> dict:
    """SIMAT id of each staging row and of its case, to say which record a row is (B5-49)."""
    out = {}
    for tipo, model in _STAGING.items():
        ids = [p.objeto_id for p in propuestas if p.objeto_tipo == tipo]
        if not ids:
            continue
        filas = await session.execute(select(model.id, model.payload).where(model.id.in_(ids)))
        for fila_id, payload in filas:
            propio = _entero(payload.get("id"))
            es_caso = model is StagingSimatCaso
            out[fila_id] = (propio, propio if es_caso else _entero(payload.get("idprincipal")))
    return out


async def _version(session: AsyncSession) -> str:
    """The normalizer version to report: the current one, or the last that ran while the new one
    has not run yet, so the screen does not read «nothing to review» over a full staging (B5-52)."""
    versiones = dict(
        (
            await session.execute(
                select(Propuesta.version_prompt, func.max(Propuesta.created_at))
                .where(Propuesta.agente == AGENTE, Propuesta.version_prompt.is_not(None))
                .group_by(Propuesta.version_prompt)
            )
        ).all()
    )
    if config.VERSION in versiones or not versiones:
        return config.VERSION
    return max(versiones, key=versiones.get)


async def resumen(
    session: AsyncSession, limite_pendientes: int = 100, pendientes_desde: int = 0
) -> dict:
    from app.services.carga_simat import casos_historico

    historico = await casos_historico(session)
    staging = await _staging(session, historico)

    version = await _version(session)
    propuestas = (
        await session.scalars(
            select(Propuesta)
            .where(Propuesta.agente == AGENTE, Propuesta.version_prompt == version)
            .order_by(Propuesta.created_at, Propuesta.id)
        )
    ).all()
    c = contar(propuestas)
    pagina = c["pendientes"][pendientes_desde : pendientes_desde + limite_pendientes]
    refs = await _referencias(session, [*pagina, *c["excluidos"]])

    def ref(p) -> dict:
        propio, caso = refs.get(p.objeto_id, (None, None))
        return {"simat_id": propio, "caso_simat_id": caso, "motivo": motivo(p)}

    return {
        "staging": staging,
        "version": version,
        "version_actual": config.VERSION,
        "propuestas": c["propuestas"],
        "problemas": c["problemas"],
        "por_revisar": c["por_revisar"],
        "organizaciones": c["organizaciones"],
        "excluidos": [
            {"tabla": TABLAS.get(p.objeto_tipo, p.objeto_tipo), "staging_id": str(p.objeto_id)}
            | ref(p)
            for p in c["excluidos"]
        ],
        "pendientes": [
            {
                "id": str(p.id),
                "objeto_tipo": p.objeto_tipo,
                "estado": p.estado.value,
                "justificacion": p.justificacion,
            }
            | ref(p)
            for p in pagina
        ],
        "pendientes_total": len(c["pendientes"]),
        "prisma": await _prisma(session),
        "migracion": await _migracion(session, historico, c["excluidos"]),
    }


def cortado(valor: str | None) -> bool:
    """simat_conciliacion keeps the first 200 characters of each value: say so (B5-51)."""
    return valor is not None and len(valor) >= CORTE_SIMAT


async def diferencias_simat(session: AsyncSession, user, limite: int = 200) -> dict:
    """SIGC <-> SIMAT differences of the user's institution (daily reconciliation)."""
    from app.api.deps import filtrar_casos
    from app.models import SimatDiferencia, SyncSimat
    from app.models.sync import EstadoSync
    from app.services.carga_simat import institucion_simat
    from app.services.simat_conciliacion import ultima_comparacion, ultimo_fallo_comparacion

    base = filtrar_casos(select(Caso.id), user)
    por_tipo = dict(
        (
            await session.execute(
                select(SimatDiferencia.tipo, func.count())
                .where(SimatDiferencia.caso_id.in_(base))
                .group_by(SimatDiferencia.tipo)
            )
        ).all()
    )
    filas = await session.execute(
        select(SimatDiferencia, Caso)
        .join(Caso, Caso.id == SimatDiferencia.caso_id)
        .where(SimatDiferencia.caso_id.in_(base))
        .order_by(Caso.created_at.desc(), SimatDiferencia.tabla, SimatDiferencia.id)
        .limit(limite)
    )
    calculado = await ultima_comparacion(session)
    # The comparison's own trace (B5-53): sends use the same measured connection, so the last
    # `simat_envio` row would pass a send off as the comparison, or hide one behind the other.
    fallo = await ultimo_fallo_comparacion(session)
    if fallo and calculado and fallo <= calculado:
        fallo = None  # it compared after that: the failure is over
    if not settings.simat_escritura_host:
        comparacion = "sin_configurar"
    elif fallo:
        comparacion = "fallida"
    elif calculado is None:
        comparacion = "nunca"
    elif datetime.now(UTC) - calculado > timedelta(days=2):  # it runs every day at 05:30
        comparacion = "atrasada"
    else:
        comparacion = "al_dia"
    en_cola = None  # `sync_simat` has no institution: only its owner is told (rule 8)
    if user.institucion_id is not None and user.institucion_id == await institucion_simat(session):
        en_cola = await session.scalar(
            select(func.count())
            .select_from(SyncSimat)
            .where(SyncSimat.estado == EstadoSync.pendiente)
        )
    return {
        "calculado_at": calculado.isoformat() if calculado else None,
        "comparacion": comparacion,
        "ultimo_intento_at": fallo.isoformat() if fallo else None,
        "en_cola": en_cola,
        "total": sum(por_tipo.values()),
        "por_tipo": por_tipo,
        "diferencias": [
            {
                "caso": {"id": str(c.id), "codigo": c.codigo, "titulo": c.titulo},
                "tabla": d.tabla,
                "simat_id": d.simat_id,
                "tipo": d.tipo,
                "columna": d.columna,
                "valor_sigc": d.valor_sigc,
                "valor_simat": d.valor_simat,
                "cortado": cortado(d.valor_sigc) or cortado(d.valor_simat),
            }  # fmt: skip
            for d, c in filas
        ],
    }


async def registros(session: AsyncSession, user) -> dict:
    """Cases and points of the user's institution by quality and by origin (rule 7, B5-57).
    `corregido_ia` is what the system applied and nobody has validated yet."""
    from app.api.deps import filtrar_casos

    base = filtrar_casos(select(Caso.id), user)

    async def cuenta(model, filtro) -> dict:
        por_calidad = {c.value: 0 for c in Calidad}
        por_origen: Counter[str] = Counter()
        filas = await session.execute(
            select(model.origen, model.calidad, func.count())
            .where(filtro)
            .group_by(model.origen, model.calidad)
        )
        for origen, cal, n in filas:
            por_calidad[cal.value] += n
            por_origen[origen.value] += n
        return {
            "total": sum(por_calidad.values()),
            "por_calidad": por_calidad,
            "por_origen": dict(por_origen),
        }

    return {
        "casos": await cuenta(Caso, Caso.id.in_(base)),
        "puntos": await cuenta(Demanda, Demanda.caso_id.in_(base)),
    }
