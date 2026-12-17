"""Final load of a validated SIMAT case: staging + agent proposals -> business tables (SPEC §5).

Only called from services.propuestas when an analyst approves or corrects a proposal, inside that
request's transaction; every ORM write is audited by the before_flush listener (project rule).
"""

import re
import uuid
from datetime import date

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.normalizer import config as normalizer_config
from app.agents.normalizer.agent import AGENTE as NORMALIZER
from app.agents.normalizer.rules import canon
from app.core import dates
from app.core.config import settings
from app.models import (
    Acuerdo,
    Caso,
    CasoActor,
    Compromiso,
    Demanda,
    Entidad,
    Fase,
    Municipio,
    Organizacion,
    Propuesta,
    Sector,
    Seguimiento,
    SimatVinculo,
    StagingSimatCaso,
    StagingSimatPunto,
    StagingSimatPuntoSeguimiento,
    StagingSimatSeguimiento,
    Usuario,
)
from app.models.base import Alcance, Calidad, Origen
from app.models.caso import CASO_CODIGO_SEQ, RolActor, TipoOrigen
from app.models.demanda import EstadoCompromiso, EstadoDemanda
from app.models.propuesta import EstadoPropuesta
from app.services import riesgo_cola
from app.services.actores import aplicar_actores, buscar_o_crear_persona
from app.services.asignacion import asignar_demandas_nuevas
from app.services.derivacion import cargar_destinos
from app.services.riesgo import recalcular_riesgo

# SIMAT (tipo, activo) -> estado_caso. Closing a case is left to the analyst.
ESTADO_CASO = {
    ("DEMANDA", "ACTIVO"): "en_atencion",
    ("DEMANDA", "ATENDIDO"): "respondido",
    ("CONFLICTO", "ACTIVO"): "conflicto",
    ("CONFLICTO", "ATENDIDO"): "vigilancia",
    ("ACUERDO", "ACTIVO"): "acuerdo",
    ("ACUERDO", "ATENDIDO"): "vigilancia",
}
ESTADO_DEMANDA = {
    "EN PROCESO": EstadoDemanda.en_atencion,
    "CONCLUIDO": EstadoDemanda.cumplida,
    "NO ATENDIDO": EstadoDemanda.pendiente,
}
ESTADO_COMPROMISO = {
    "EN PROCESO": EstadoCompromiso.en_cumplimiento,
    "CONCLUIDO": EstadoCompromiso.cumplido,
    "NO ATENDIDO": EstadoCompromiso.pendiente,  # overdue is derived from fecha_limite (sprint 4)
}
_SIN_REVISAR = (EstadoPropuesta.pendiente, EstadoPropuesta.requiere_revision)


class CargaError(Exception):
    """The proposal cannot be applied as it stands; the message is shown to the analyst."""

    def __init__(self, mensaje: str, status: int = 409):
        super().__init__(mensaje)
        self.status = status


def _fecha(valor: str | None) -> date | None:
    return date.fromisoformat(valor[:10]) if valor else None


def _limpio(p: Propuesta) -> dict:
    """The normalizer's clean record, with the analyst's correction on top if there is one."""
    return {**p.contenido["limpio"], **((p.correccion or {}).get("limpio") or {})}


async def normalizadas(session: AsyncSession, model, **payload) -> list[tuple]:
    """(staging row, latest normalizer proposal) for staging rows whose payload matches."""
    filas = await session.scalars(
        select(model).where(*(model.payload[k].astext == str(v) for k, v in payload.items()))
    )
    out = []
    for fila in filas:
        prop = await session.scalar(
            select(Propuesta)
            .where(
                Propuesta.agente == NORMALIZER,
                Propuesta.version_prompt == normalizer_config.VERSION,
                Propuesta.objeto_id == fila.id,
            )
            .order_by(Propuesta.created_at.desc())
            .limit(1)
        )
        if prop is not None and not prop.contenido["excluir"]:
            out.append((fila, prop))
    return out


def _vigentes(filas: list[tuple]) -> list[tuple]:
    """B5-17: what the SIMAT deleted is not migrated (it stays in the history, marked)."""
    return [(fila, prop) for fila, prop in filas if fila.ausente_desde is None]


def _marcar(props: list[Propuesta], usuario: Usuario) -> None:
    """Child normalizer proposals are approved together with the case the analyst validated."""
    ahora = dates.ahora()
    for p in props:
        if p.estado in _SIN_REVISAR:
            p.estado, p.revisor_id, p.revisado_at = EstadoPropuesta.aprobada, usuario.id, ahora


def _titulo(descripcion: str) -> str:
    return descripcion[:117] + "…" if len(descripcion) > 120 else descripcion or "Sin título"


def _calidad(prop: Propuesta) -> Calidad:
    return Calidad.corregido_ia if prop.contenido["cambios"] else Calidad.original


def _ultimo_estado(segs: list[tuple], idpunto) -> tuple[str | None, date | None]:
    propios = [_limpio(p) for _, p in segs if str(p.contenido["limpio"].get("idpunto")) == idpunto]
    propios.sort(key=lambda s: s.get("fechasegdem") or s.get("fechasegconv") or "")
    if not propios:
        return None, None
    ultimo = propios[-1]
    return (ultimo.get("estado") or "").strip().upper(), _fecha(
        ultimo.get("fechasegdem") or ultimo.get("fechasegconv")
    )


async def _validar(session: AsyncSession, cls: dict) -> None:
    """the project rules rules 2 and 4: only codes that exist in the closed catalogs and the INE."""
    if cls.get("tipo_origen") not in set(TipoOrigen) or cls.get("alcance") not in set(Alcance):
        raise CargaError("La clasificación está incompleta: corrija tipo de origen y alcance.")
    for campo, model in (("sector", Sector), ("fase", Fase), ("municipio_ine", Municipio)):
        valor = cls.get(campo)
        if valor is not None and (
            not isinstance(valor, str) or await session.get(model, valor) is None
        ):
            raise CargaError(f"{campo}: {valor!r} no existe en el catálogo.")
    if cls["alcance"] == Alcance.municipal and not cls.get("municipio_ine"):
        raise CargaError("Un caso de alcance municipal necesita su municipio del INE.")


async def institucion_simat(session: AsyncSession) -> uuid.UUID | None:
    """The SIGC institution that owns the SIMAT cases (created by `make seed`; (project rule)."""
    return await session.scalar(
        select(Entidad.id).where(Entidad.nombre == settings.admin_institucion)
    )


def del_ministerio_simat(institucion: str | None) -> bool:
    """The SIMAT's own-institution rule (B5-26): a case is the ministry's when its
    `principal.institucion` carries the ministry's name, as the SIMAT itself matches it
    ("… - VDAYA" is the ministry's too). The one place that decides it."""
    propia = canon(settings.simat_institucion_propia)
    # An empty own name is in every string: with it nobody is own, instead of everybody.
    return bool(propia) and propia in canon(institucion or "")


def en_historico_simat(institucion: str | None) -> bool:
    """What the ministry sees in the SIMAT: its own cases plus the ones marked for every
    institution ("TODAS"). Those enter the history; only the ministry's own are migrated."""
    return del_ministerio_simat(institucion) or canon(institucion or "") == "TODAS"


async def casos_historico(session: AsyncSession) -> list[StagingSimatCaso]:
    """The staging cases of the Histórico SIMAT (the whole staging fits in memory: ~200 rows).
    Calidad de datos counts these, so both screens give the same number."""
    filas = await session.scalars(select(StagingSimatCaso))
    return [f for f in filas if en_historico_simat(f.payload.get("institucion"))]


async def casos_de_simat(session: AsyncSession, simat_ids: list[int]) -> dict[int, uuid.UUID]:
    """SIMAT `principal` id -> its SIGC case (B5-18): migrated (`caso.simat_id`) or written by
    the SIGC, which sends one `principal` per type and keeps the rest in `simat_vinculo`."""
    if not simat_ids:
        return {}
    casos = await session.execute(
        select(Caso.simat_id, Caso.id).where(Caso.simat_id.in_(simat_ids))
    )
    vinculos = await session.execute(
        select(SimatVinculo.simat_id, SimatVinculo.caso_id).where(
            SimatVinculo.tabla == "principal", SimatVinculo.simat_id.in_(simat_ids)
        )
    )
    return {sid: cid for sid, cid in [*vinculos, *casos]}


async def cargar_caso(
    session: AsyncSession, clasificacion: Propuesta, usuario: Usuario, correccion: dict | None
) -> Caso:
    staging = await session.get(StagingSimatCaso, clasificacion.objeto_id)
    if staging is None:
        raise CargaError("El registro del SIMAT ya no existe en staging.")
    if staging.ausente_desde:  # B5-17: deleted there; it stays in the history only
        raise CargaError("Este caso ya no está en el SIMAT.")
    simat_id = int(staging.payload["id"])
    if await casos_de_simat(session, [simat_id]):  # migrated, or written there by the SIGC
        raise CargaError("Este caso del SIMAT ya fue cargado.")
    caso_norm = await normalizadas(session, StagingSimatCaso, id=simat_id)
    if not caso_norm:
        raise CargaError("El caso no tiene la normalización vigente o fue excluido.")
    _, prop_caso = caso_norm[0]
    datos = _limpio(prop_caso)
    if not del_ministerio_simat(datos.get("institucion")):
        raise CargaError("El caso pertenece a otra institución del SIMAT.")
    duena = await institucion_simat(session)
    if duena is None or usuario.institucion_id != duena:
        # The owner comes from configuration, never from whoever happens to approve.
        raise CargaError(
            f"Solo usuarios de {settings.admin_institucion} pueden cargar casos del SIMAT."
        )

    cls = {**clasificacion.contenido.get("clasificacion", {}), **(correccion or {})}
    cls.setdefault("municipio_ine", clasificacion.contenido.get("municipio_ine"))
    await _validar(session, cls)

    segs = _vigentes(await normalizadas(session, StagingSimatSeguimiento, idprincipal=simat_id))
    limpios = sorted((_limpio(p) for _, p in segs), key=lambda s: s.get("fechaseg") or "")
    # Back-filled follow-ups can predate the SIMAT record: the case starts at the earliest one.
    fechas = [_fecha(datos.get("fechatipo")), *(_fecha(s.get("fechaseg")) for s in limpios)]
    fechas = [d for d in fechas if d]
    # A human approved or corrected it: validado. corregido_ia is only for rows the normalizer
    # changed and nobody reviewed one by one (_calidad).
    calidad = Calidad.validado
    inicio = min(fechas) if fechas else None
    numero = await session.scalar(select(CASO_CODIGO_SEQ.next_value()))
    descripcion = datos.get("descripcion") or ""
    caso = Caso(
        id=uuid.uuid4(),
        codigo=f"SIGC-{(inicio or dates.hoy_la_paz()).year}-{numero:05d}",
        tipo_origen=TipoOrigen(cls["tipo_origen"]),
        titulo=_titulo(descripcion),
        descripcion=descripcion or None,
        detalle=datos.get("detallecda"),
        fase=cls.get("fase"),
        tendencia=next(
            (s["tendencia_codigo"] for s in reversed(limpios) if s.get("tendencia_codigo")), None
        ),
        estado=ESTADO_CASO.get(
            ((datos.get("tipo") or "").upper(), (datos.get("activo") or "").upper()), "en_atencion"
        ),
        sector_id=cls.get("sector"),
        municipio_ine=cls.get("municipio_ine"),
        alcance=Alcance(cls["alcance"]),
        institucion_propietaria_id=duena,
        fecha_inicio=inicio,
        simat_id=simat_id,
        origen=Origen.simat,
        calidad=calidad,
    )
    session.add(caso)

    for _, prop in segs:
        s = _limpio(prop)
        session.add(
            Seguimiento(
                caso_id=caso.id,
                fecha=_fecha(s.get("fechaseg")),
                situacion=s.get("situacionactual"),
                fase=s.get("fase_codigo"),
                tendencia=s.get("tendencia_codigo"),
                medida_presion_id=s.get("medida_presion_id"),
                fuente=s.get("fuente"),  # contacto_fuente never reaches the clean record
                fecha_dudosa=bool(s.get("fecha_dudosa")),
                origen=Origen.simat,
                calidad=_calidad(prop),
            )
        )

    puntos = _vigentes(await normalizadas(session, StagingSimatPunto, idprincipal=simat_id))
    seg_puntos = _vigentes(
        await normalizadas(session, StagingSimatPuntoSeguimiento, idprincipal=simat_id)
    )
    demandas = [(f, p) for f, p in puntos if f.archivo == "simat:demandapunto"]
    derivacion = {int(p["numero"]): p for p in cls.get("puntos") or []}
    destinos = await cargar_destinos(session, duena)
    seg_dem = [(f, p) for f, p in seg_puntos if f.archivo == "simat:demandaseguimiento"]
    for orden, (fila, prop) in enumerate(demandas, start=1):
        d = _limpio(prop)
        estado, fecha_estado = _ultimo_estado(seg_dem, fila.id_fuente)
        numero_punto = re.match(r"\d+", d.get("puntonro") or "")
        demanda = Demanda(
            caso_id=caso.id,
            numero=int(numero_punto.group()) if numero_punto else orden,
            texto=d.get("descripcionpto") or "(sin texto)",
            sector_id=caso.sector_id,
            plazo=_fecha(d.get("fechaplazo")),
            estado=ESTADO_DEMANDA.get(estado, EstadoDemanda.pendiente),
            fecha_atencion=fecha_estado if estado == "CONCLUIDO" else None,
            simat_punto_id=int(fila.id_fuente),
            origen=Origen.simat,
            calidad=_calidad(prop),
        )
        if (punto := derivacion.get(demanda.simat_punto_id)) is not None:
            try:
                destinos.aplicar(demanda, punto)
            except ValueError as e:
                raise CargaError(str(e), 422) from None
        session.add(demanda)

    compromisos = [(f, p) for f, p in puntos if f.archivo == "simat:conveniopunto"]
    if datos.get("fechafirma") or datos.get("tipoconvenio") or compromisos:
        acuerdo = Acuerdo(
            id=uuid.uuid4(),
            caso_id=caso.id,
            fecha_firma=_fecha(datos.get("fechafirma")),
            lugar=datos.get("lugarfirma"),
            origen=Origen.simat,
            calidad=calidad,
        )
        session.add(acuerdo)
        seg_conv = [(f, p) for f, p in seg_puntos if f.archivo == "simat:convenioseguimiento"]
        for fila, prop in compromisos:
            c = _limpio(prop)
            estado, _ = _ultimo_estado(seg_conv, fila.id_fuente)
            session.add(
                Compromiso(
                    acuerdo_id=acuerdo.id,
                    texto=c.get("descripcionpunto") or "(sin texto)",
                    fecha_limite=_fecha(c.get("plazoatencion")),
                    estado=ESTADO_COMPROMISO.get(estado, EstadoCompromiso.pendiente),
                    origen=Origen.simat,
                    calidad=_calidad(prop),
                )
            )

    await vincular_organizaciones(session, caso, datos.get("actores", []))
    await session.flush()
    await aplicar_actores(session, caso.id, cls, clasificacion.contenido.get("telefonos") or [])
    await recalcular_riesgo(session, caso)  # new case: no one else holds its row
    riesgo_cola.marcar(session, caso.id)
    await asignar_demandas_nuevas(session, caso)  # closed SIMAT demands stay unassigned
    _marcar([p for _, p in (*caso_norm, *segs, *puntos, *seg_puntos)], usuario)
    return caso


async def vincular_organizaciones(session: AsyncSession, caso: Caso, actores: list[dict]) -> None:
    """caso_actor rows for actors that match an organization already approved by a human.

    A name that looks like a person is the actor itself unless an analyst turned it into an
    organization: it is registered as a Persona (project rule)."""
    for actor in actores:
        org = await session.scalar(
            select(Organizacion).where(
                (Organizacion.nombre_normalizado == actor["nombre"])
                | Organizacion.alias.any(actor["nombre"])
            )
        )
        if org is not None:
            columna, valor = CasoActor.organizacion_id, org.id
        elif actor.get("posible_persona"):
            persona = await buscar_o_crear_persona(session, actor["nombre"], origen=Origen.simat)
            columna, valor = CasoActor.persona_id, persona.id
        else:
            continue
        existe = await session.scalar(
            select(CasoActor.id).where(
                CasoActor.caso_id == caso.id, columna == valor,
                CasoActor.rol == RolActor(actor["rol"]),
            )
        )  # fmt: skip
        if not existe:
            session.add(
                CasoActor(caso_id=caso.id, rol=RolActor(actor["rol"]), **{columna.key: valor})
            )


async def buscar_organizacion(session: AsyncSession, nombre: str) -> Organizacion | None:
    """The organization whose normalized name or alias is `nombre`."""
    return await session.scalar(
        select(Organizacion).where(
            (Organizacion.nombre_normalizado == nombre) | Organizacion.alias.any(nombre)
        )
    )


async def cargar_organizacion(
    session: AsyncSession, propuesta: Propuesta, correccion: dict | None
) -> Organizacion:
    c = {**propuesta.contenido, **(correccion or {})}
    nombre = (c.get("nombre_normalizado") or "").strip()
    if not nombre:
        raise CargaError("Falta el nombre de la organización.")
    # A corrected "possible person" keeps its original name as an alias.
    originales = [*propuesta.contenido.get("alias", []), propuesta.contenido.get("nombre")]
    variantes = {nombre, *c.get("alias", []), *(o for o in originales if o)}
    # One organization per name: an approval that names an existing one merges into it.
    org = await buscar_organizacion(session, nombre)
    if org is None:
        org = Organizacion(
            id=uuid.uuid4(),
            nombre_normalizado=nombre,
            sigla=c.get("sigla"),
            origen=Origen.simat,
            calidad=Calidad.validado,
        )
        session.add(org)
    else:
        variantes |= {org.nombre_normalizado, *org.alias}
        org.sigla = org.sigla or c.get("sigla")
    org.alias = sorted(v for v in variantes if v != org.nombre_normalizado)
    await session.flush()
    # Link it to cases already loaded whose SIMAT actors use one of its names.
    for staging_id in propuesta.contenido.get("casos", []):
        staging = await session.get(StagingSimatCaso, uuid.UUID(staging_id))
        caso = staging and await session.scalar(
            select(Caso).where(Caso.simat_id == int(staging.payload["id"]))
        )
        if caso is None:
            continue
        norm = await normalizadas(session, StagingSimatCaso, id=staging.payload["id"])
        if norm:
            await vincular_organizaciones(session, caso, _limpio(norm[0][1]).get("actores", []))
    return org
