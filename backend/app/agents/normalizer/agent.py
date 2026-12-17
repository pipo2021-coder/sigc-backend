"""Normalizer agent: staging_simat_* rows -> `propuesta` rows. Never writes business tables."""

import logging
import uuid
from collections import Counter
from datetime import date

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.normalizer import config
from app.agents.normalizer.geo import GeoResolver
from app.agents.normalizer.orgs import (
    Embedder,
    cluster_organizations,
    looks_like_person,
    split_actors,
)
from app.agents.normalizer.rules import (
    canon,
    fix_text,
    has_mojibake,
    is_date_field,
    is_test_value,
    map_catalog,
    parse_date,
)
from app.agents.normalizer.schema import (
    Cambio,
    OrganizacionPropuesta,
    RegistroNormalizado,
)
from app.core.config import settings
from app.core.context import con_propuesta
from app.models import (
    Fase,
    MedidaPresion,
    Municipio,
    Propuesta,
    StagingSimatCaso,
    StagingSimatPunto,
    StagingSimatPuntoSeguimiento,
    StagingSimatSeguimiento,
    Tendencia,
)
from app.models.propuesta import EstadoPropuesta

log = logging.getLogger("sigc.agents.normalizer")
AGENTE = "normalizer"


def caso_ref(payload: dict, *, is_caso: bool) -> str:
    """The SIMAT case id: `id` on a case, `idprincipal` on its follow-ups."""
    return str(payload.get("id" if is_caso else "idprincipal"))


class Context:
    def __init__(self, geo: GeoResolver, catalogos: dict[str, dict[str, str]]):
        self.geo = geo
        self.catalogos = catalogos
        self.fecha_caso: dict[str, date | None] = {}


def _catalog(rows) -> dict[str, str]:
    out = {}
    for codigo, nombre in rows:
        out[canon(codigo)] = codigo
        out[canon(nombre)] = codigo
    return out


async def load_context(session: AsyncSession) -> Context:
    municipios = (
        await session.execute(
            select(Municipio.codigo_ine, Municipio.nombre, Municipio.departamento)
        )
    ).all()
    catalogos = {
        "fase": _catalog((await session.execute(select(Fase.codigo, Fase.nombre))).all()),
        "tendencia": _catalog(
            (await session.execute(select(Tendencia.codigo, Tendencia.nombre))).all()
        ),
        "medida_presion": _catalog(
            (await session.execute(select(MedidaPresion.codigo, MedidaPresion.nombre))).all()
        ),
    }
    return Context(GeoResolver(municipios, settings.normalizer_geo_threshold), catalogos)


def normalize_record(tabla: str, payload: dict, ctx: Context) -> RegistroNormalizado:
    limpio: dict = {}
    cambios: list[Cambio] = []
    revision: list[str] = []
    excluir, motivo = False, None
    empty = config.EMPTY_VALUES

    for campo, valor in payload.items():
        if campo in config.CONTACT_FIELDS:
            # the project rules rule 3: never copied; the raw value stays only in staging.
            if valor:
                cambios.append(Cambio(campo=campo, antes="(omitido)", regla="contacto_omitido"))
            continue
        if not isinstance(valor, str):
            limpio[campo] = valor
            continue
        nuevo = fix_text(valor)
        if has_mojibake(valor):
            cambios.append(Cambio(campo=campo, antes=valor, despues=nuevo, regla="mojibake"))
        if is_test_value(nuevo):
            if campo in config.MAIN_FIELDS[tabla]:
                excluir, motivo = True, f"valor de prueba en {campo}: {nuevo}"
            cambios.append(Cambio(campo=campo, antes=nuevo, despues=None, regla="valor_prueba"))
            nuevo = None
        elif nuevo.upper() in empty.get(campo, ()):
            cambios.append(Cambio(campo=campo, antes=nuevo, despues=None, regla="valor_vacio"))
            nuevo = None
        if nuevo and is_date_field(campo):
            fecha, problema = parse_date(nuevo)
            if problema:
                cambios.append(Cambio(campo=campo, antes=nuevo, despues=None, regla=problema))
            nuevo = fecha.isoformat() if fecha else None
        limpio[campo] = nuevo or None

    if tabla == "staging_simat_caso":
        actores = []
        for campo, rol in (("ActorDemandante", "demandante"), ("ActorDemandado", "demandado")):
            for nombre in split_actors(limpio.get(campo)):
                persona = looks_like_person(nombre)
                actores.append({"nombre": nombre, "rol": rol, "posible_persona": persona})
        limpio["actores"] = actores  # a person stays the actor: carga_simat registers a Persona

    if tabla == "staging_simat_seguimiento":
        _seguimiento(payload, limpio, cambios, revision, ctx)

    return RegistroNormalizado(
        limpio=limpio, cambios=cambios, excluir=excluir, motivo_exclusion=motivo, revision=revision
    )


def _seguimiento(payload, limpio, cambios, revision, ctx: Context) -> None:
    dep, mun = limpio.get("departamento"), limpio.get("municipio")
    if dep or mun:
        geo = ctx.geo.resolve(dep, mun)
        limpio["municipio_ine"] = geo.municipio_ine
        limpio["departamento_normalizado"] = geo.departamento
        limpio["alcance"] = geo.alcance.value if geo.alcance else None
        regla = "ubicacion_todos" if geo.alcance and not geo.municipio_ine else "ubicacion_ine"
        despues = geo.municipio_ine or (geo.alcance.value if geo.alcance else None)
        cambios.append(
            Cambio(
                campo="municipio",
                antes=f"{dep} / {mun}",
                despues=despues,
                regla=geo.problema or regla,
            )
        )
        if geo.problema:
            revision.append(geo.problema)

    for campo, catalogo, destino in (
        ("fase", "fase", "fase_codigo"),
        ("tendencia", "tendencia", "tendencia_codigo"),
        ("medidaspresion", "medida_presion", "medida_presion_id"),
    ):
        if valor := limpio.get(campo):
            codigo = map_catalog(valor, ctx.catalogos[catalogo])
            limpio[destino] = codigo
            if codigo is None:
                revision.append(f"{catalogo}_sin_mapeo")

    fecha = limpio.get("fechaseg")
    inicio = ctx.fecha_caso.get(caso_ref(payload, is_caso=False))
    # SIMAT registers a conflict once it is under way and analysts back-fill its history, so a
    # follow-up older than the case is an antecedent, not a bad date (reglas_v3).
    limpio["fecha_dudosa"] = payload.get("fechaseg") not in (None, "") and fecha is None
    limpio["antecedente"] = bool(fecha and inicio and date.fromisoformat(fecha) < inicio)
    if limpio["antecedente"]:
        cambios.append(
            Cambio(campo="fechaseg", antes=fecha, despues=fecha, regla="seguimiento_antecedente")
        )


def _justificacion(reg: RegistroNormalizado) -> str:
    if reg.excluir:
        return f"Excluir: {reg.motivo_exclusion}."
    partes = [f"{r} ({n})" for r, n in Counter(c.regla for c in reg.cambios).items()]
    texto = "Cambios: " + ", ".join(partes) + "." if partes else "Sin cambios."
    if reg.revision:
        texto += " Revisar: " + ", ".join(sorted(set(reg.revision))) + "."
    return texto


def _propuesta(
    objeto_tipo: str,
    objeto_id,
    contenido: dict,
    confianza: float,
    justificacion: str,
    revisar: bool,
) -> Propuesta:
    p = Propuesta(
        id=uuid.uuid4(),
        agente=AGENTE,
        version_prompt=config.VERSION,
        objeto_tipo=objeto_tipo,
        objeto_id=objeto_id,
        contenido=contenido,
        confianza=confianza,
        justificacion=justificacion,
        estado=EstadoPropuesta.requiere_revision if revisar else EstadoPropuesta.pendiente,
    )
    with con_propuesta(p.id):
        log.debug("propuesta creada: %s", objeto_tipo)
    return p


async def run(session: AsyncSession, embedder: Embedder | None = None) -> dict[str, int]:
    ctx = await load_context(session)
    # Latest proposal per staging row; a row whose payload changed since then is proposed again.
    existentes = {
        (p.objeto_tipo, p.objeto_id): p
        for p in await session.scalars(
            select(Propuesta)
            .where(Propuesta.agente == AGENTE, Propuesta.version_prompt == config.VERSION)
            .order_by(Propuesta.created_at)
        )
    }
    casos = (await session.scalars(select(StagingSimatCaso))).all()
    for c in casos:
        ctx.fecha_caso[caso_ref(c.payload, is_caso=True)] = parse_date(c.payload.get("fechatipo"))[
            0
        ]

    conteo: Counter[str] = Counter()
    actores: dict[str, list[str]] = {}
    for model in (
        StagingSimatCaso,
        StagingSimatSeguimiento,
        StagingSimatPunto,
        StagingSimatPuntoSeguimiento,
    ):
        tabla = model.__tablename__
        rows = casos if model is StagingSimatCaso else (await session.scalars(select(model))).all()
        for row in rows:
            reg = normalize_record(tabla, row.payload, ctx)
            if tabla == "staging_simat_caso" and not reg.excluir:
                for a in reg.limpio["actores"]:
                    actores.setdefault(a["nombre"], []).append(str(row.id))
            if previa := existentes.get((tabla, row.id)):
                if previa.contenido.get("hash_registro") == row.hash_registro:
                    continue
                previa = await session.get(
                    Propuesta, previa.id, with_for_update=True, populate_existing=True
                )
                if previa.estado in (EstadoPropuesta.pendiente, EstadoPropuesta.requiere_revision):
                    await session.delete(previa)  # superseded before anyone reviewed it
            revisar = bool(reg.revision)
            session.add(
                _propuesta(
                    tabla,
                    row.id,
                    reg.model_dump(mode="json") | {"hash_registro": row.hash_registro},
                    0.6 if revisar else 0.95,
                    _justificacion(reg),
                    revisar,
                )
            )
            conteo[tabla] += 1

    # shortcut: organizations are clustered once per rules version; new staging data after the
    # first run needs a VERSION bump (or sprint 3's incremental merge) to be grouped.
    if not any(t in ("organizacion", "actor_posible_persona") for t, _ in existentes):
        orgs = [n for n in actores if not looks_like_person(n)]  # persons: never organizations
        for cl in cluster_organizations(
            orgs,
            settings.normalizer_org_fuzzy_threshold,
            embedder,
            settings.normalizer_org_embedding_threshold,
        ):
            casos_ids = sorted({i for v in cl.variantes for i in actores[v]})
            contenido = OrganizacionPropuesta(
                nombre_normalizado=cl.nombre_normalizado,
                sigla=cl.sigla,
                alias=[v for v in cl.variantes if v != cl.nombre_normalizado],
                reglas=sorted(cl.reglas),
                casos=casos_ids,
            )
            just = (
                f"Une {len(cl.variantes)} variantes ({', '.join(sorted(cl.reglas))})."
                if len(cl.variantes) > 1
                else "Organización sin variantes."
            )
            p = _propuesta(
                "organizacion", None, contenido.model_dump(mode="json"), cl.confianza, just, False
            )
            session.add(p)
            await session.flush()
            # local: aprobacion_automatica -> carga_simat imports this module (worker import order)
            from app.services import aprobacion_automatica  # noqa: PLC0415

            await aprobacion_automatica.intentar(session, p)
            conteo["organizacion"] += 1

    await session.commit()
    log.info("normalizer: %s", dict(conteo))
    return dict(conteo)
