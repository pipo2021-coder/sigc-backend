"""Human review of agent proposals: approve, correct (reason required) or reject (project rule).

Approving or correcting applies the change to the business tables in the same transaction, so
either everything is saved and audited or nothing is.
"""

import logging
import uuid
from datetime import date
from typing import Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)
from sqlalchemy import and_, exists, func, literal, or_, select
from sqlalchemy import case as sql_case
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.respuestas import Cumplimiento
from app.core.context import con_propuesta
from app.core.dates import ahora, hoy_la_paz
from app.models import (
    Acuerdo,
    Auditoria,
    Caso,
    CasoDocumento,
    CasoHdr,
    Compromiso,
    Demanda,
    Escalamiento,
    Fase,
    MuestraRevision,
    Municipio,
    Propuesta,
    Respuesta,
    Sector,
    Seguimiento,
    Usuario,
)
from app.models.base import Alcance, Calidad, Origen
from app.models.cargo import NivelCargo
from app.models.caso import TipoOrigen
from app.models.propuesta import EstadoPropuesta
from app.schemas.seguimiento import Incumplido
from app.services import (
    abc,
    arbol_causas,
    asignacion,
    bloqueos,
    carga_codice,
    carga_simat,
    filtro_detector,
    medios,
    riesgo_caso,
)
from app.services.asignacion import (
    asignar_demandas_nuevas,
    asignar_por_competencia,
    unidad_de_cargo,
)
from app.services.consultas import sin_tildes
from app.services.derivacion import Derivacion, cargar_destinos, clave_sigla
from app.services.edicion import _no_cerrado, siguiente_numero
from app.services.estados import ESCALABLE_DESDE, TransicionInvalida, cambiar_estado
from app.services.hdr import mensaje_ocupada
from app.services.parecidos import casos_parecidos
from app.services.riesgo import nivel_agente, recalcular_riesgo, riesgo_vigente

log = logging.getLogger("sigc.propuestas")

# Owned by one institution (rule 8)
CASOS_DEL_MINISTERIO = (
    "clasificacion_caso", "caso_codice", "asociacion_hdr", "clasificacion_caso_existente",
    "pliego_caso", "acta_caso", "reactivacion_caso", "filtro_detector",
)  # fmt: skip
# No case: the SIMAT owner's too (rule 8), as the system user applies them
ACTORES = ("organizacion", "actor_posible_persona")
# About a case named in `contenido["caso_id"]` (their objeto_id is a response, demand, seguimiento)
POR_CONTENIDO = ("evaluacion_respuesta", "competencia_demanda", "evaluacion_seguimiento")
REVISABLES = (EstadoPropuesta.pendiente, EstadoPropuesta.requiere_revision)
Codigo = Field(default=None, min_length=1, max_length=64)


# What an analyst may correct, per proposal type. Unknown keys and wrong types are refused here,
# at the trust boundary; catalog membership is checked in carga_simat against the database.
class _Correccion(BaseModel):
    model_config = ConfigDict(extra="forbid")


ORIGENES = {
    "codice": "CÓDICE",
    "manual": "Carga manual",
    "prensa": "Prensa",
    "abc": "ABC",
    "sistema": "Sistema",
}
_AGENTES = {
    "riesgo": "Riesgo",
    "evaluador": "Evaluador",
    "arbol_causas": "Árbol de causas",
    "lectura_proyectos": "Lectura de proyectos",
    "classifier": "Clasificador",
    "normalizer": "Normalizador",
    "asociador": "Asociador",
}
_TIPOS_CODICE = ("caso_codice", "asociacion_hdr")


def origen_de(p: Propuesta) -> dict:
    """Where a proposal came from (inbox badge); keep in step with filtro_origen."""
    c = p.contenido or {}
    nur = c.get("nur")
    if p.agente == "medios":
        # newest first: the agent appends notes as they arrive
        notas = sorted(
            c.get("notas") or [], key=lambda n: n.get("publicada_at") or "", reverse=True
        )
        ref = notas[0].get("fuente") if notas else None
        if ref and len(notas) > 1:
            ref += f" · {len(notas)} medios"
        codigo = "prensa"
    elif p.agente == "abc":
        codigo, ref = "abc", c.get("tramo")
    elif c.get("fuente") == "manual":
        codigo, ref = "manual", f"HR {nur}" if nur else "Documento subido"
    elif p.objeto_tipo in _TIPOS_CODICE or nur:
        codigo, ref = "codice", f"HR {nur}" if nur else c.get("codigo")
    else:
        codigo = "sistema"
        ref = _AGENTES.get(p.agente) or p.agente.replace("_", " ").capitalize()
    return {"codigo": codigo, "etiqueta": ORIGENES[codigo], "referencia": ref}


def filtro_origen(codigo: str):
    """SQL twin of origen_de's rules, in the same order."""
    c = Propuesta.contenido
    manual = c["fuente"].astext == "manual"
    con_nur = and_(c["nur"].astext.isnot(None), c["nur"].astext != "")  # same truthiness as Python
    es_codice = or_(Propuesta.objeto_tipo.in_(_TIPOS_CODICE), con_nur)
    return (
        sql_case(
            (Propuesta.agente == "medios", literal("prensa")),
            (Propuesta.agente == "abc", literal("abc")),
            (manual, literal("manual")),
            (es_codice, literal("codice")),
            else_=literal("sistema"),
        )
        == codigo
    )


class CorreccionClasificacion(_Correccion):
    sector: str | None = Codigo  # null clears it
    tipo_origen: TipoOrigen | None = None
    fase: str | None = Codigo
    alcance: Alcance | None = None
    municipio_ine: str | None = Field(default=None, pattern=r"^\d{6}$")

    @field_validator("tipo_origen", "alcance")
    @classmethod
    def _no_nulo(cls, valor):
        if valor is None:
            raise ValueError("no puede quedar vacío")  # NOT NULL columns
        return valor


class CorreccionPunto(Derivacion):
    """Destination of one SIMAT point, replacing the agent's for that point."""

    model_config = ConfigDict(extra="forbid")
    numero: int


class CorreccionClasificacionSimat(CorreccionClasificacion):
    # Catalog membership is checked in carga_simat against the institution's own lists.
    puntos: list[CorreccionPunto] | None = Field(default=None, max_length=200)


class CorreccionOrganizacion(_Correccion):
    nombre_normalizado: str = Field(min_length=2, max_length=300)
    sigla: str | None = Field(default=None, max_length=30)
    alias: list[str] = Field(default_factory=list, max_length=50)


class CorreccionPersona(_Correccion):
    """Correcting a possible person means "it is an organization after all"."""

    nombre_normalizado: str = Field(min_length=2, max_length=300)
    sigla: str | None = Field(default=None, max_length=30)


class CorreccionCasoCodice(_Correccion):
    titulo: str | None = Field(default=None, min_length=3, max_length=200)
    tipo_origen: Literal["pliego", "acuerdo"] | None = None
    municipio_ine: str | None = Field(default=None, pattern=r"^\d{6}$")  # null clears it
    organizacion: str | None = Field(default=None, max_length=300)
    # Destination per point; `numero` is its 1-based position in the detection.
    puntos: list[CorreccionPunto] | None = Field(default=None, max_length=200)


# The analyst overrules the detected document type (final review I1, rule 1).
TipoDocumento = Literal["pliego", "acta", "respuesta"]


class CorreccionActa(_Correccion):
    fecha_firma: date
    lugar: str | None = Field(default=None, max_length=500)
    incumplidos: list[Incumplido] = Field(default_factory=list, max_length=200)
    tipo: TipoDocumento | None = None


class CorreccionPliego(_Correccion):
    """On a case in vigilancia: the items that were not fulfilled (plan ruling 8); or the
    document's type, when the detector got it wrong."""

    incumplidos: list[Incumplido] = Field(default_factory=list, max_length=200)
    tipo: TipoDocumento | None = None
    # E20: points the reiteracion agent marked as claims that the analyst keeps as new
    nuevos: list[int] = Field(default_factory=list, max_length=50)

    @model_validator(mode="after")
    def _algo(self):
        if not self.incumplidos and self.tipo is None and not self.nuevos:
            raise ValueError(
                "Indique los ítems incumplidos, el tipo del documento o los puntos nuevos"
            )
        return self


class CorreccionReactivacion(_Correccion):
    """Another case to join (one of the candidates or not), or a new case after all."""

    caso_destino: uuid.UUID | None = None
    crear_nuevo: bool = False
    caso: CorreccionCasoCodice | None = None  # only with crear_nuevo: the new case's fields
    incumplidos: list[Incumplido] = Field(default_factory=list, max_length=200)
    fecha_firma: date | None = None  # joining an acta that has no date
    tipo: TipoDocumento | None = None
    nuevos: list[int] = Field(default_factory=list, max_length=50)  # E20, as in CorreccionPliego

    @model_validator(mode="after")
    def _caso_con_nuevo(self):
        if self.caso is not None and not self.crear_nuevo:
            raise ValueError("caso solo va con crear_nuevo")
        return self


class CorreccionEvaluacion(_Correccion):
    resultado: Literal["satisface", "parcial", "no_satisface"]
    cumplimiento: Cumplimiento | None = None  # same rules as POST /respuestas/{id}/evaluar


class PuntoConvertido(_Correccion):
    """One item of the case the seguimiento's document answers."""

    demanda_id: uuid.UUID | None = None
    compromiso_id: uuid.UUID | None = None
    # required when the agent gave no reading of that point (output did not validate)
    resultado: Literal["satisface", "parcial", "no_satisface"] | None = None
    cumplimiento: Cumplimiento | None = None  # `satisface` on a demand needs it, as always

    @model_validator(mode="after")
    def _una_sola(self):
        if (self.demanda_id is None) == (self.compromiso_id is None):
            raise ValueError("Indique uno solo: demanda_id o compromiso_id")
        return self


class CorreccionSeguimiento(PuntoConvertido):
    """ "Convertir en respuesta": one item (the single fields) or several (`puntos`, one
    document answering several points — Álvaro, 01/11), never both."""

    puntos: list[PuntoConvertido] | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def _una_sola(self):
        solo = (self.demanda_id is None) == (self.compromiso_id is None)
        if self.puntos is None:
            return super()._una_sola()
        if not solo or self.resultado is not None or self.cumplimiento is not None:
            raise ValueError("Indique los puntos en `puntos` o uno solo, no ambos")
        claves = [(x.demanda_id, x.compromiso_id) for x in self.puntos]
        if len(set(claves)) != len(claves):
            raise ValueError("Un punto se convierte una sola vez")
        return self


class CorreccionRiesgo(_Correccion):
    nivel: Literal["bajo", "medio", "alto", "critico"]


class CausaCorregida(_Correccion):
    indice: int = Field(ge=0)  # position of the cause in the proposal
    texto: str | None = Field(default=None, min_length=1, max_length=300)
    tipo: Literal["inmediata", "estructural"] | None = None


class CorreccionArbol(_Correccion):
    """Edits the problem and/or causes; a cause left out of `causas` is removed. No new causes."""

    problema: str | None = Field(default=None, min_length=1, max_length=300)
    causas: list[CausaCorregida] | None = Field(default=None, min_length=1, max_length=8)

    @model_validator(mode="after")
    def _valida(self):
        if self.problema is None and self.causas is None:
            raise ValueError("Indique problema o causas")
        if self.causas and len({x.indice for x in self.causas}) != len(self.causas):
            raise ValueError("Una causa se corrige una sola vez")
        return self


class CorreccionCompetencia(_Correccion):
    cargo_id: uuid.UUID | None = None
    entidad_sigla: str | None = Field(default=None, min_length=1, max_length=100)
    fuera_de_competencia: bool = False
    plazo_interno: date | None = None  # optional override of the suggested internal deadline

    @model_validator(mode="after")
    def _una_sola(self):
        marcados = (self.cargo_id is not None) + (self.entidad_sigla is not None)
        if marcados + self.fuera_de_competencia != 1:
            raise ValueError("Indique uno solo: cargo_id, entidad_sigla o fuera_de_competencia")
        return self


class CorreccionEventoMedios(_Correccion):
    """`caso_id` null = no case (loose event); `crear_caso` opens a conflict case for it;
    `hecho_distinto` registers a new event even when the fact looked already registered."""

    tipo_evento: str | None = Field(default=None, min_length=1, max_length=64)
    estado: Literal["anunciado", "activo", "intermitente", "levantado"] | None = None
    municipio_ine: str | None = Field(default=None, min_length=6, max_length=6)
    inicio: date | None = None
    caso_id: uuid.UUID | None = None
    crear_caso: bool = False
    hecho_distinto: bool = False

    @model_validator(mode="after")
    def _un_caso(self):
        for k in ("tipo_evento", "estado"):
            if k in self.model_fields_set and getattr(self, k) is None:
                raise ValueError(f"{k} no puede ser nulo")
        if self.crear_caso and self.caso_id is not None:
            raise ValueError("Indique caso_id o crear_caso, no ambos")
        return self


class CorreccionBloqueoAbc(_Correccion):
    """`caso_id` null = no case (loose event); `crear_caso` opens a conflict case for it."""

    estado: Literal["anunciado", "activo", "intermitente", "levantado"] | None = None
    municipio_ine: str | None = Field(default=None, min_length=6, max_length=6)
    caso_id: uuid.UUID | None = None
    crear_caso: bool = False

    @model_validator(mode="after")
    def _un_caso(self):
        if "estado" in self.model_fields_set and self.estado is None:
            raise ValueError("estado no puede ser nulo")
        if self.crear_caso and self.caso_id is not None:
            raise ValueError("Indique caso_id o crear_caso, no ambos")
        return self


CORRECCIONES: dict[str, type[_Correccion]] = {
    "evento_medios": CorreccionEventoMedios,
    "bloqueo_abc": CorreccionBloqueoAbc,
    "caso_codice": CorreccionCasoCodice,
    "acta_caso": CorreccionActa,
    "pliego_caso": CorreccionPliego,
    "reactivacion_caso": CorreccionReactivacion,
    "clasificacion_caso": CorreccionClasificacionSimat,
    "clasificacion_caso_existente": CorreccionClasificacion,
    "evaluacion_respuesta": CorreccionEvaluacion,
    "evaluacion_seguimiento": CorreccionSeguimiento,
    "competencia_demanda": CorreccionCompetencia,
    "riesgo_caso": CorreccionRiesgo,
    "arbol_causas_caso": CorreccionArbol,
    "organizacion": CorreccionOrganizacion,
    "actor_posible_persona": CorreccionPersona,
}


class RevisionError(Exception):
    def __init__(self, status_code: int, detail: str):
        self.status_code, self.detail = status_code, detail


def validar_correccion(objeto_tipo: str, correccion: dict) -> dict:
    esquema = CORRECCIONES.get(objeto_tipo)
    if esquema is None:
        raise RevisionError(422, "Este tipo de propuesta no admite correcciones.")
    try:
        datos = esquema.model_validate(correccion)
    except ValidationError as e:
        campos = ", ".join(sorted({str(err["loc"][0]) for err in e.errors() if err["loc"]}))
        raise RevisionError(422, f"Corrección no válida en: {campos or 'el cuerpo'}.") from None
    # Only what the analyst sent (an explicit null clears a field).
    return datos.model_dump(mode="json", exclude_unset=True)


async def _asociar_hdr(session: AsyncSession, p: Propuesta) -> None:
    """Ties the proposed HDR to the case, like adding it by hand (api/hdr.py)."""
    c = p.contenido
    caso = await session.get(Caso, p.objeto_id, with_for_update=True)
    if caso is None:
        raise carga_simat.CargaError("El caso ya no existe; rechace la propuesta.")
    mensaje = await mensaje_ocupada(session, caso.id, c["fuente"], c["nur"])
    if mensaje:
        raise carga_simat.CargaError(mensaje)
    session.add(CasoHdr(caso_id=caso.id, fuente=c["fuente"], nur=c["nur"], origen="propuesta"))
    if not caso.codice_expediente:
        caso.codice_expediente = f"{c['fuente']}:{c['nur']}"


async def _fase_sube(session: AsyncSession, actual: str, nueva: str | None, p: Propuesta) -> bool:
    """Only an escalation-driven proposal may replace a filled phase, and only by a higher one."""
    if p.contenido.get("motivo") != "escalamiento" or not nueva:
        return False
    orden = dict(
        (
            await session.execute(
                select(Fase.codigo, Fase.orden).where(Fase.codigo.in_((actual, nueva)))
            )
        ).all()
    )
    return (orden.get(nueva) or 0) > (orden.get(actual) or 0)


async def _completar_caso(session: AsyncSession, p: Propuesta, correccion: dict | None) -> None:
    """Fills the case's empty fields from the proposal; a correction overwrites what it names."""
    caso = await session.get(
        Caso, p.objeto_id, with_for_update={"key_share": True}, populate_existing=True
    )
    if caso is None:
        raise carga_simat.CargaError("El caso ya no existe; rechace la propuesta.")
    if "clasificacion" not in p.contenido and not correccion:
        raise carga_simat.CargaError(
            "La propuesta no tiene una clasificación válida: corríjala o rechácela."
        )
    cls = {
        **p.contenido.get("clasificacion", {}),
        "municipio_ine": p.contenido.get("municipio_ine"),
    }
    correccion = correccion or {}
    cambio = False
    for campo, atributo in (
        ("sector", "sector_id"), ("fase", "fase"), ("tipo_origen", "tipo_origen"),
        ("alcance", "alcance"), ("municipio_ine", "municipio_ine"),
    ):  # fmt: skip
        if campo in correccion:
            valor = correccion[campo]
        elif getattr(caso, atributo) is None:
            valor = cls.get(campo)
        elif campo == "fase" and await _fase_sube(session, caso.fase, cls.get("fase"), p):
            valor = cls["fase"]
        else:
            continue
        modelo = {"sector": Sector, "fase": Fase, "municipio_ine": Municipio}.get(campo)
        if valor is not None and modelo and await session.get(modelo, valor) is None:
            raise carga_simat.CargaError(f"{campo}: {valor!r} no existe en el catálogo.")
        if valor is not None or campo in correccion:
            setattr(caso, atributo, valor)
            cambio = True
    if caso.alcance == Alcance.municipal and not caso.municipio_ine:
        raise carga_simat.CargaError("Un caso de alcance municipal necesita su municipio del INE.")
    await carga_simat.vincular_organizaciones(
        session,
        caso,
        # shortcut: the model gives no role, so every known organization links as demandante.
        [{"nombre": n, "rol": "demandante"} for n in cls.get("organizaciones", [])],
    )
    # An acta case holds its points as commitments: the same text must not come back as demands.
    if caso.estado != "vigilancia" and not await session.scalar(
        select(
            exists().where(Demanda.caso_id == caso.id)
            | exists().where(Acuerdo.caso_id == caso.id, Compromiso.acuerdo_id == Acuerdo.id)
        )
    ):
        # The case row is already locked above, as manual adds lock it.
        for n, texto in enumerate(
            cls.get("demandas", []), start=await siguiente_numero(session, caso)
        ):
            session.add(
                Demanda(
                    caso_id=caso.id,
                    numero=n,
                    texto=texto,
                    origen=Origen.ia,
                    calidad=Calidad.validado,
                )
            )
            cambio = True
    if cambio:
        caso.calidad = Calidad.validado
    await recalcular_riesgo(session, caso)  # the case row is locked above
    await asignar_demandas_nuevas(session, caso)


async def _escalar_caso(session: AsyncSession, p: Propuesta) -> None:
    caso = await session.get(
        Caso, p.objeto_id, with_for_update={"key_share": True}, populate_existing=True
    )
    if caso is None:
        raise carga_simat.CargaError("El caso ya no existe; rechace la propuesta.")
    if caso.estado not in ESCALABLE_DESDE:
        raise RevisionError(409, f"El caso no puede pasar a escalado desde {caso.estado}.")
    if not await session.scalar(
        select(exists().where(Escalamiento.caso_id == caso.id, Escalamiento.resuelto_at.is_(None)))
    ):
        raise RevisionError(
            409, "El caso ya no tiene escalamientos abiertos; rechace la propuesta."
        )
    try:
        cambiar_estado(caso, "escalado")  # the ORM audit hook records it
    except TransicionInvalida as e:
        raise RevisionError(409, f"El caso no puede pasar a escalado desde {e.desde}.") from e


async def _evaluar_respuesta(
    session: AsyncSession, p: Propuesta, usuario: Usuario, correccion: dict | None
) -> None:
    resultado = (correccion or {}).get("resultado") or p.contenido.get("resultado")
    if resultado is None:
        raise carga_simat.CargaError("La salida no validó: corrija indicando el resultado.", 422)
    promesa = p.contenido.get("promesa")
    if resultado == "parcial" and "cumplimiento" not in (correccion or {}) and promesa:
        # The agent read a dated promise: approving it watches the promise as a commitment.
        # A past or malformed date, or no text, is no promise (never an error).
        try:
            vigente = date.fromisoformat(promesa["fecha"]) >= hoy_la_paz() and bool(
                promesa["texto"].strip()
            )
        except (KeyError, TypeError, ValueError, AttributeError):
            vigente = False
        if vigente:
            cumplimiento = {"tipo": "pendiente", "texto": promesa["texto"]}
            cumplimiento["fecha_limite"] = promesa["fecha"]
            correccion = {**(correccion or {}), "cumplimiento": cumplimiento}
    await _evaluar(session, usuario, p.objeto_id, resultado, correccion)


async def _evaluar(session, usuario, respuesta_id, resultado, correccion: dict | None) -> None:
    """`respuestas.evaluar` with the correction's `cumplimiento` (JSON -> dates)."""
    from app.services import respuestas  # noqa: PLC0415  (it imports this module's world)

    try:
        cump = (correccion or {}).get("cumplimiento")
        try:
            cump = Cumplimiento.model_validate(cump).model_dump() if cump else None
        except ValidationError:  # e.g. a deadline that passed since the correction was saved
            raise carga_simat.CargaError("Corrección no válida en: cumplimiento.", 422) from None
        await respuestas.evaluar(session, usuario, respuesta_id, resultado, cump, commit=False)
    except respuestas.EvaluacionError as e:
        raise carga_simat.CargaError(str(e.detail), e.status_code) from None


RESULTADO_PUNTO = {"atendido": "satisface", "parcial": "parcial"}  # else no_satisface


async def _evaluar_seguimiento(
    session: AsyncSession, p: Propuesta, usuario: Usuario, correccion: dict | None
) -> None:
    """Approving annotates the evaluation on the seguimiento; the correction {demanda_id |
    compromiso_id} also turns its document into that item's response ("Convertir en respuesta")."""
    from app.services import avances_hdr  # noqa: PLC0415

    caso_id = uuid.UUID(p.contenido["caso_id"])
    seg = await session.get(Seguimiento, p.objeto_id, with_for_update=True, populate_existing=True)
    if seg is None or seg.caso_id != caso_id:
        raise carga_simat.CargaError("El seguimiento ya no existe; rechace la propuesta.")
    fecha = ahora().isoformat()
    previa = seg.evaluacion or {}
    # Points the system already converted for this proposal stay listed (aprobacion_automatica).
    ids = previa.get("respuesta_ids", []) if previa.get("propuesta_id") == str(p.id) else []
    seg.evaluacion = {
        **{k: p.contenido.get(k) for k in ("puntos", "resultado", "justificacion", "confianza")},
        "propuesta_id": str(p.id), "usuario_id": str(usuario.id), "fecha": fecha,
    } | ({"respuesta_id": ids[0], "respuesta_ids": ids} if ids else {})  # fmt: skip
    if not correccion:
        return
    if seg.documento_id is None:
        raise carga_simat.CargaError("El seguimiento ya no tiene documento.", 409)
    abiertos = await avances_hdr.puntos_abiertos(session, caso_id)
    for c in correccion.get("puntos") or [correccion]:
        i = await _convertir_punto(session, p, usuario, seg, abiertos, c)
        ids = ids if i in ids else [*ids, i]
    seg.evaluacion = seg.evaluacion | {"respuesta_id": ids[0], "respuesta_ids": ids}


async def _convertir_punto(
    session, p: Propuesta, usuario: Usuario, seg, abiertos, correccion: dict
) -> str:
    """The document of `seg` as the converted, evaluated response of one point; its id."""
    tipo = "demanda" if correccion.get("demanda_id") else "compromiso"
    item_id = str(correccion[f"{tipo}_id"])
    hecha = await session.scalar(
        select(Respuesta).where(
            Respuesta.documento_id == seg.documento_id,
            getattr(Respuesta, f"{tipo}_id") == uuid.UUID(item_id),
            Respuesta.evaluacion["propuesta_id"].astext == str(p.id),
        )
    )
    if hecha is not None:  # converted already (by the system): never a second response
        from app.services import aprobacion_automatica as aa  # noqa: PLC0415  (import cycle)

        sistema = await aa.id_sistema(session)
        if usuario.id == sistema and aa.evaluada_por_persona(hecha.evaluacion, sistema):
            return str(hecha.id)  # the system never overrides a person
        nuevo = correccion.get("resultado")
        if nuevo and nuevo != (hecha.evaluacion or {}).get("resultado"):
            await _evaluar(session, usuario, hecha.id, nuevo, correccion)
        return str(hecha.id)
    if item_id not in {x.get(f"{tipo}_id") for x in abiertos}:
        raise carga_simat.CargaError(f"Corrección no válida en: {tipo}_id (no es un punto "
                                     "abierto del caso).", 422)  # fmt: skip
    punto = next((x for x in p.contenido.get("puntos") or () if x.get(f"{tipo}_id") == item_id), {})
    resultado = correccion.get("resultado") or RESULTADO_PUNTO.get(punto.get("estado"))
    if resultado is None and punto:
        resultado = "no_satisface"  # no_atendido / no_trata
    if resultado is None:  # the agent gave no reading of this point: the analyst must
        raise carga_simat.CargaError("La salida no validó: corrija indicando el resultado.", 422)
    if (
        resultado == "satisface"
        and punto.get("compromiso_acta_id")
        and ("cumplimiento" not in correccion)
    ):  # E12: unless the analyst chose otherwise, the acta's commitment fulfils it
        correccion = {
            **correccion,
            "cumplimiento": {"tipo": "acta", "compromiso_id": punto["compromiso_acta_id"]},
        }
    de_codice = await session.scalar(
        select(CasoDocumento.origen).where(
            CasoDocumento.caso_id == seg.caso_id, CasoDocumento.documento_id == seg.documento_id
        )
    )
    # The conversion is the analyst's decision: `convertida` makes the reply count under R5
    # whatever its unit (Álvaro, 01/11), and it is evaluated like any other reply below.
    r = Respuesta(
        entidad_id=seg.entidad_id, fecha=seg.fecha, cite=seg.codice_cite,
        documento_id=seg.documento_id,
        origen=Origen.codice if de_codice == Origen.codice else Origen.manual,
        calidad=Calidad.validado, **{f"{tipo}_id": uuid.UUID(item_id)},
        codice_fuente=seg.codice_fuente, codice_nur=seg.codice_nur,
        codice_documento_id=seg.codice_documento_id,
        evaluacion={"propuesta_id": str(p.id), "convertida": True},
    )  # fmt: skip
    session.add(r)
    await session.flush()
    await _evaluar(session, usuario, r.id, resultado, correccion)
    return str(r.id)


async def _competencia_demanda(
    session: AsyncSession, p: Propuesta, correccion: dict | None
) -> None:
    from app.services import escalamiento  # noqa: PLC0415

    c = {
        "cargo_id": None,
        "entidad_sigla": None,
        "fuera_de_competencia": False,
        "plazo_interno": None,
    } | (correccion or {k: p.contenido.get(k) for k in CorreccionCompetencia.model_fields})
    marcados = (c["cargo_id"] is not None) + (c["entidad_sigla"] is not None)
    if marcados + bool(c["fuera_de_competencia"]) != 1:
        raise carga_simat.CargaError("La salida no validó: corrija indicando la competencia.", 422)
    caso_id = uuid.UUID(p.contenido["caso_id"])
    caso = await session.get(
        Caso, caso_id, with_for_update={"key_share": True}, populate_existing=True
    )
    d = await session.get(Demanda, p.objeto_id, with_for_update=True, populate_existing=True)
    if d is None:
        raise carga_simat.CargaError("La demanda ya no existe; rechace la propuesta.")
    if d.caso_id != caso_id:
        raise carga_simat.CargaError("La demanda no pertenece al caso de la propuesta.", 422)
    hoy = hoy_la_paz()
    elegido = (correccion or {}).get("plazo_interno")  # the proposal's own date is not "chosen"
    if isinstance(elegido, str):
        elegido = date.fromisoformat(elegido)
    if elegido is not None and elegido < hoy:
        raise carga_simat.CargaError("La fecha del plazo interno no puede ser anterior a hoy.", 422)
    plazo = None
    if not c["fuera_de_competencia"]:
        # The analyst's date always wins; the suggestion only fills an empty deadline, and a
        # stale one (the proposal waited days) is recomputed now.
        sugerido = p.contenido.get("plazo_interno")
        sugerido = date.fromisoformat(sugerido) if sugerido else None
        if sugerido is not None and sugerido < hoy:
            sugerido = asignacion.plazo_sugerido(
                riesgo_vigente(caso), d.plazo, hoy, nivel=nivel_agente(caso)
            )[0]
        if elegido is not None:
            plazo = elegido
        elif d.plazo_interno is None:
            plazo = sugerido
    if c["cargo_id"] is not None:
        # exactly what the agent offered: direcciones, viceministerios (inactive allowed) and the
        # Jefatura de Gabinete; a Gabinete cargo has no unit, so it skips the vice check below.
        institucion = await caso_institucion(session, p)
        ofrecidos = await cargar_destinos(session, institucion, con_viceministerios=True)
        cargo = next((x for x in ofrecidos.cargos if str(x.id) == str(c["cargo_id"])), None)
        if cargo is None:
            raise carga_simat.CargaError("Corrección no válida en: cargo_id.", 422)
        unidad = await unidad_de_cargo(session, cargo.id)
        if unidad is None and cargo.nivel == NivelCargo.viceministerio:
            raise carga_simat.CargaError(
                f"El viceministerio {cargo.nombre} no tiene una unidad vinculada: corrija el "
                "destino a una dirección o vincule la oficina del cargo.", 409,
            )  # fmt: skip
        d.cargo_competente_id, d.fuera_de_competencia = cargo.id, False
        if plazo is not None:
            d.plazo_interno = plazo
        try:
            await asignar_por_competencia(
                session, d, cargo.institucion_id, unidad, p, corregida=correccion is not None
            )
        except asignacion.AsignacionError as e:
            raise carga_simat.CargaError(e.detail, e.status_code) from None
    elif c["entidad_sigla"] is not None:
        institucion = await caso_institucion(session, p)
        destinos = await cargar_destinos(session, institucion)
        clave = clave_sigla(c["entidad_sigla"])
        entidad = next((e for e in destinos.entidades if clave_sigla(e.sigla) == clave), None)
        if entidad is None:
            raise carga_simat.CargaError("Corrección no válida en: entidad_sigla.", 422)
        d.cargo_competente_id, d.fuera_de_competencia = None, False
        if plazo is not None:
            d.plazo_interno = plazo
        try:
            await asignar_por_competencia(
                session, d, institucion, entidad.id, p, corregida=correccion is not None
            )
        except asignacion.AsignacionError as e:
            raise carga_simat.CargaError(e.detail, e.status_code) from None
    else:
        d.cargo_competente_id, d.fuera_de_competencia = None, True
        await escalamiento.cerrar_fuera_de_competencia(session, d.id, caso_id, ahora())


async def caso_institucion(session: AsyncSession, p: Propuesta):
    """Owning institution of the case a proposal about a case is about (rule 8)."""
    por_contenido = p.objeto_tipo in POR_CONTENIDO
    caso_id = p.contenido.get("caso_id") if por_contenido else p.objeto_id
    return await session.scalar(select(Caso.institucion_propietaria_id).where(Caso.id == caso_id))


async def _aplicar(session: AsyncSession, p: Propuesta, usuario: Usuario, correccion: dict | None):
    if p.objeto_tipo == "clasificacion_caso":
        await carga_simat.cargar_caso(session, p, usuario, correccion)
    elif p.objeto_tipo == "caso_codice":
        await carga_codice.cargar_caso_codice(session, p, usuario, correccion)
    elif p.objeto_tipo == "asociacion_hdr":
        await _asociar_hdr(session, p)
    elif p.objeto_tipo == "clasificacion_caso_existente":
        await _completar_caso(session, p, correccion)
    elif p.objeto_tipo in ("pliego_caso", "acta_caso"):
        await carga_codice.agregar_a_caso(session, p, usuario, correccion)
    elif p.objeto_tipo == "reactivacion_caso":
        await carga_codice.unir_a_caso(session, p, usuario, correccion)
    elif p.objeto_tipo == "escalado_caso":
        await _escalar_caso(session, p)
    elif p.objeto_tipo == "evaluacion_respuesta":
        await _evaluar_respuesta(session, p, usuario, correccion)
    elif p.objeto_tipo == "evaluacion_seguimiento":
        await _evaluar_seguimiento(session, p, usuario, correccion)
    elif p.objeto_tipo == "competencia_demanda":
        await _competencia_demanda(session, p, correccion)
    elif p.objeto_tipo == "riesgo_caso":
        await riesgo_caso.aplicar(session, p, correccion, usuario)
    elif p.objeto_tipo == "arbol_causas_caso":
        await arbol_causas.aplicar(session, p, usuario, correccion)
    elif p.objeto_tipo == "organizacion":
        await carga_simat.cargar_organizacion(session, p, correccion)
    elif p.objeto_tipo == "filtro_detector":
        await filtro_detector.aplicar(session, p, usuario)
    elif p.objeto_tipo == "fusion_bloqueo":
        try:
            await bloqueos.aplicar_fusion(session, p)
        except bloqueos.FusionInvalida as e:
            raise RevisionError(409, str(e)) from e
    elif p.objeto_tipo == "evento_medios":
        try:
            await medios.aplicar(session, p, usuario, correccion)
        except medios.AplicarError as e:
            raise RevisionError(e.status, e.detail) from e
    elif p.objeto_tipo in ("bloqueo_abc", "levantamiento_abc"):
        try:
            await abc.aplicar(session, p, usuario, correccion)
        except medios.AplicarError as e:
            raise RevisionError(e.status, e.detail) from e
    elif p.objeto_tipo == "actor_posible_persona" and correccion:
        await carga_simat.cargar_organizacion(session, p, correccion)
    # Record-level normalizer proposals are applied with their case (carga_simat.cargar_caso).


async def _otro_de_la_organizacion(session: AsyncSession, p: Propuesta) -> bool:
    """A batch never opens a case beside another of the same organization (anti-meta: no
    duplicate cases without the analyst deciding). Single approval leaves it to the analyst."""
    c = p.contenido
    nombre = ((c.get("deteccion") or {}).get("organizacion") or "").strip()
    if not nombre:
        return False
    duena = await carga_simat.institucion_simat(session)
    if await casos_parecidos(session, duena, nombre, c.get("municipio_ine"), estados=None):
        return True
    # Same comparison as parecidos._coincide: trim, case and accents.
    org = Propuesta.contenido["deteccion"]["organizacion"].astext
    # Another pliego of it still waiting. This also covers one approved earlier in the same
    # batch: it would have seen this one waiting and been refused too.
    return bool(
        await session.scalar(
            select(Propuesta.id)
            .where(
                Propuesta.objeto_tipo == "caso_codice",
                Propuesta.id != p.id,
                Propuesta.historica.is_(False),
                Propuesta.estado.in_(REVISABLES),
                sin_tildes(func.trim(org)) == func.unaccent(nombre.lower()),
            )
            .limit(1)
        )
    )


async def _decidir(
    session: AsyncSession,
    p: Propuesta,
    usuario: Usuario,
    accion: EstadoPropuesta,
    correccion: dict | None = None,
    motivo: str | None = None,
) -> None:
    """Applies (or rejects) a proposal; no commit, errors propagate. Shared by the analyst's review
    and the system's auto-approval (services/aprobacion_automatica.py).

    It has no guards of its own. Callers must first: hold the proposal row (locked, or inserted
    in their own uncommitted transaction), check its estado is reviewable, check the user may act
    on it (institution, rule 8) and validate any correction (`validar_correccion`)."""
    if accion in (EstadoPropuesta.aprobada, EstadoPropuesta.corregida):
        await _aplicar(session, p, usuario, correccion)
        await session.flush()
    if accion == EstadoPropuesta.rechazada and p.objeto_tipo == "evaluacion_respuesta":
        from app.services import escalamiento  # noqa: PLC0415

        await escalamiento.cerrar_incompleta(session, p.objeto_id, p.contenido["caso_id"], ahora())
    if accion == EstadoPropuesta.rechazada and p.objeto_tipo == "riesgo_caso":
        await riesgo_caso.revertir(session, p)
    p.estado = accion
    p.revisor_id = usuario.id
    p.revisado_at = ahora()
    p.correccion = correccion
    p.motivo = motivo.strip() if motivo else None


async def de_la_institucion(
    session: AsyncSession, p: Propuesta, usuario: Usuario, *, estricto: bool = False
) -> bool:
    """Rule 8: whether the proposal belongs to the user's institution (ministry-wide types to
    the SIMAT owner, case-bound ones to the case's owner). `estricto`: an unknown type belongs
    to nobody (default: to everybody, for the existing callers)."""
    if p.objeto_tipo in (*CASOS_DEL_MINISTERIO, *ACTORES):
        return usuario.institucion_id is not None and (
            usuario.institucion_id == await carga_simat.institucion_simat(session)
        )
    if p.objeto_tipo in ("escalado_caso", "riesgo_caso", "arbol_causas_caso", *POR_CONTENIDO):
        return usuario.institucion_id is not None and (
            usuario.institucion_id == await caso_institucion(session, p)
        )
    if p.objeto_tipo in (
        "fusion_bloqueo",
        "evento_medios",
        "bloqueo_abc",
        "levantamiento_abc",
    ):  # no case yet: they carry their owner
        return str(usuario.institucion_id) == p.contenido.get("institucion_id")
    return not estricto


def misma_evaluacion(p: Propuesta, correccion: dict) -> bool:
    """An `evaluacion_respuesta` correction that gives the proposed verdict, and for `parcial` the
    same promise approving would watch (satisface only adds how it was fulfilled)."""
    if p.objeto_tipo != "evaluacion_respuesta" or correccion["resultado"] != p.contenido.get(
        "resultado"
    ):
        return False
    if correccion["resultado"] != "parcial" or "cumplimiento" not in correccion:
        return True  # no cumplimiento key: _evaluar_respuesta derives the promise as approving
    from app.services.aprobacion_automatica import _cumplimiento  # noqa: PLC0415 (import cycle)

    esperado, dado = _cumplimiento(p.contenido.get("promesa"), False), correccion["cumplimiento"]
    if esperado is None or dado is None:
        return esperado == dado
    return (dado["tipo"], dado.get("texto"), dado.get("fecha_limite")) == (
        esperado["tipo"], esperado["texto"].strip(), esperado["fecha_limite"]
    )  # fmt: skip


async def _revisar(
    session: AsyncSession,
    propuesta_id,
    usuario: Usuario,
    accion: EstadoPropuesta,
    correccion: dict | None = None,
    motivo: str | None = None,
    tipos_permitidos: tuple[str, ...] | None = None,
) -> Propuesta:
    p = await session.get(Propuesta, propuesta_id, with_for_update=True, populate_existing=True)
    if p is None or p.historica:  # historical: only measured, never applied
        raise RevisionError(404, "Propuesta no encontrada.")
    if not await de_la_institucion(session, p, usuario, estricto=True):
        raise RevisionError(404, "Propuesta no encontrada.")  # same answer as the inbox gives
    if p.estado not in REVISABLES:
        raise RevisionError(409, f"La propuesta ya fue revisada ({p.estado.value}).")
    # B2-08: rejecting stays the way out of a closed case («rechace la propuesta»), it adds
    # nothing to it, except a risk (riesgo_caso.revertir rewrites the case's level); a
    # reactivation may still become a new case (unir_a_caso refuses a closed one itself).
    rechazo_libre = accion == EstadoPropuesta.rechazada and p.objeto_tipo != "riesgo_caso"
    if not rechazo_libre and p.objeto_tipo != "reactivacion_caso":
        from app.services import reversion  # noqa: PLC0415 (import cycle)

        await reversion.no_cerrado(session, p)
    if accion == EstadoPropuesta.rechazada and p.contenido.get("aplicados"):
        # some points are already evaluated replies: rejecting would not undo them
        raise RevisionError(409, "Corrija la evaluación desde la ficha del caso.")
    if accion != EstadoPropuesta.rechazada and p.contenido.get("falta_documento"):
        raise RevisionError(
            409,
            "Falta el documento escaneado; súbalo en el SIGC (Cargar pliego o acuerdo) "
            f"con la hoja de ruta {p.contenido.get('nur')}.",
        )
    if (
        accion != EstadoPropuesta.rechazada
        and p.objeto_tipo == "caso_codice"
        and p.contenido.get("fuente") != "manual"
        and "escaneo" not in p.contenido
    ):
        raise RevisionError(
            409,
            f"Aún no se leyó el escaneo de la hoja de ruta {p.contenido.get('nur')}; "
            "espere a que el SIGC lo lea o súbalo en el SIGC.",
        )
    if tipos_permitidos is not None:  # batch approval: checked on the locked, fresh row
        if p.objeto_tipo not in tipos_permitidos:
            raise RevisionError(422, "Este tipo de propuesta no se aprueba por lote.")
        if p.estado == EstadoPropuesta.requiere_revision:
            raise RevisionError(422, "Requiere revisión: ábrala y revísela una por una.")
        if p.objeto_tipo == "caso_codice" and await _otro_de_la_organizacion(session, p):
            raise RevisionError(
                409, "Hay otro caso o propuesta de esta organización: revísela una por una."
            )
    if accion == EstadoPropuesta.corregida:
        if not (correccion and motivo and motivo.strip()):
            raise RevisionError(422, "Para corregir hay que indicar la corrección y el motivo.")
        correccion = validar_correccion(p.objeto_tipo, correccion)
        if misma_evaluacion(p, correccion):  # agreeing with the evaluator is no error of it
            accion, motivo = EstadoPropuesta.aprobada, None
            if correccion["resultado"] != "satisface":  # satisface keeps the person's fulfilment
                correccion = None
    try:
        await _decidir(session, p, usuario, accion, correccion, motivo)
    except carga_simat.CargaError as e:
        await session.rollback()
        raise RevisionError(e.status, str(e)) from None
    except IntegrityError:
        # e.g. two analysts loading the same SIMAT case at once: the second one loses.
        await session.rollback()
        raise RevisionError(409, "Otro usuario acaba de cargar este registro.") from None
    m = await session.get(MuestraRevision, p.id, with_for_update=True)
    if m is not None and not m.revisada:  # deciding it in Validación answers its sample
        m.revisada, m.acierto = True, accion == EstadoPropuesta.aprobada
        m.revisor_id, m.revisada_at = usuario.id, ahora()
        await session.flush()
        from app.services import aprobacion_automatica  # noqa: PLC0415 (import cycle)

        await aprobacion_automatica.evaluar_apagado(session, p.agente, p.objeto_tipo)
    await session.commit()
    log.info("propuesta %s por %s", accion.value, p.agente)
    return p


async def revisar(session: AsyncSession, propuesta_id, *args, **kwargs) -> Propuesta:
    with con_propuesta(propuesta_id):  # approve / reject / correct: every line carries the id
        return await _revisar(session, propuesta_id, *args, **kwargs)


LOTE_TIPOS = (
    "clasificacion_caso", "caso_codice", "asociacion_hdr", "clasificacion_caso_existente",
    "pliego_caso", "organizacion",
)  # fmt: skip
LOTE_MAX = 100


async def aprobar_lote(session_factory, ids: list[uuid.UUID], usuario: Usuario) -> list[dict]:
    """Approves each proposal uncorrected in its own transaction: a failure keeps the rest."""
    resultados = []
    for id_ in ids:
        async with session_factory() as session:
            try:
                await revisar(
                    session, id_, usuario, EstadoPropuesta.aprobada, tipos_permitidos=LOTE_TIPOS
                )
                resultados.append({"id": str(id_), "estado": "aprobada"})
            except Exception as e:  # one proposal never costs the others' results
                await session.rollback()
                if isinstance(e, RevisionError):
                    error = {"status": e.status_code, "detail": e.detail}
                else:
                    with con_propuesta(id_):
                        log.exception("batch approval failed")
                    error = {
                        "status": 500,
                        "detail": "Error inesperado; revise la propuesta una por una.",
                    }
                resultados.append({"id": str(id_), "error": error})
    return resultados


async def corregir_riesgo(
    session: AsyncSession, caso: Caso, usuario: Usuario, nivel: str, motivo: str
) -> None:
    """Corregir riesgo: the analyst's level for the case's current evaluation; no commit.

    The caller checks role and institution (rule 8). The system's (or a still pending)
    evaluation goes `corregida`, as an inbox correction would; one a person already decided
    keeps its decision and only the level changes. Correcting the system teaches the agent."""
    _no_cerrado(caso)
    p = caso.riesgo_propuesta_id and await session.get(
        Propuesta, caso.riesgo_propuesta_id, with_for_update=True, populate_existing=True
    )
    if not p or "calculo" not in p.contenido:
        raise RevisionError(409, "El caso no tiene un riesgo del agente para corregir.")
    previo = caso.riesgo_nivel
    if nivel == previo:
        raise RevisionError(409, "El caso ya tiene ese nivel de riesgo.")
    correccion = validar_correccion("riesgo_caso", {"nivel": nivel})
    from app.services import aprobacion_automatica as aa  # noqa: PLC0415 (import cycle)

    # Once a person confirmed it, the decision is theirs: only the level changes.
    del_sistema = (
        p.estado == EstadoPropuesta.aprobada
        and p.aprobada_por_sistema
        and not await aa.confirmada(session, p)
    )
    with con_propuesta(p.id):
        if del_sistema or p.estado in REVISABLES:
            await _decidir(session, p, usuario, EstadoPropuesta.corregida, correccion, motivo)
        else:
            await riesgo_caso.aplicar(session, p, correccion, usuario)
        if del_sistema:
            from app.services.etiquetas import etiquetar_analista  # noqa: PLC0415 (import cycle)

            await etiquetar_analista(session, p)  # corregida: wrong, by the analyst
        session.add(
            Auditoria(
                usuario_id=usuario.id, accion="corregir_riesgo", objeto_tipo="caso",
                objeto_id=str(caso.id), antes={"nivel": previo},
                despues={"nivel": nivel, "motivo": motivo, "propuesta_id": str(p.id)},
            )
        )  # fmt: skip
        await session.flush()


async def confirmar_riesgo(session: AsyncSession, caso: Caso, usuario: Usuario) -> None:
    """Confirmar riesgo: a person's go-ahead on the agent's level in force (rule 1). The caller
    checks role and institution (rule 8). The system's goes through `confirmar_aplicado` (no
    commit); a pending one is approved as the person, as Validación would (`revisar` commits)."""
    _no_cerrado(caso)
    p = caso.riesgo_propuesta_id and await session.get(Propuesta, caso.riesgo_propuesta_id)
    if not p or caso.riesgo_estado == "formula" or "calculo" not in p.contenido:
        raise RevisionError(409, "El riesgo sale de la fórmula: no hay evaluación para confirmar.")
    if p.estado in REVISABLES:
        await revisar(session, p.id, usuario, EstadoPropuesta.aprobada)
        return
    from app.services import aprobacion_automatica as aa  # noqa: PLC0415 (import cycle)

    await aa.confirmar_aplicado(session, p, usuario)


async def corregir_arbol(
    session: AsyncSession, caso: Caso, usuario: Usuario, mostrado: uuid.UUID, correccion: dict
) -> None:
    """Corregir from the ficha (B2-16): the analyst's edit of the tree the system applied, in
    the tree's correction schema (as Validación takes it). `mostrado`: the proposal of the tree
    the ficha showed; its indices mean nothing on another one. The caller checks role,
    institution and that the case is open. A tree a person already validated is not corrected
    here. No commit."""
    # Lock order propuesta -> caso, as a review takes them (_revisar, revertir, revisar_muestra):
    # the tree's id is read unlocked, both rows locked, then checked again, so «Generar de
    # nuevo» cannot swap the tree between this check and the write.
    pid = (caso.arbol_causas or {}).get("propuesta_id")
    p = pid and await session.get(
        Propuesta, uuid.UUID(pid), with_for_update=True, populate_existing=True
    )
    caso = await session.get(Caso, caso.id, with_for_update=True, populate_existing=True)
    _no_cerrado(caso)
    if not p or p.objeto_tipo != arbol_causas.OBJETO:
        raise RevisionError(409, "El caso no tiene un árbol para corregir.")
    if p.id != mostrado or (caso.arbol_causas or {}).get("propuesta_id") != str(p.id):
        raise RevisionError(409, "El árbol cambió: vuelva a abrirlo.")
    from app.services import aprobacion_automatica as aa  # noqa: PLC0415 (import cycle)

    if (
        not (p.estado == EstadoPropuesta.aprobada and p.aprobada_por_sistema)
        or (await aa.validado_por(session, p))[0]
    ):
        raise RevisionError(409, "Ya fue validado.")
    correccion = validar_correccion(p.objeto_tipo, correccion)
    with con_propuesta(p.id):
        try:
            await arbol_causas.aplicar(session, p, usuario, correccion)
        except carga_simat.CargaError as e:
            raise RevisionError(e.status, str(e)) from None
        await aa.corregir_aplicado(
            session, p, usuario, "Corregido desde la ficha del caso.", correccion
        )
