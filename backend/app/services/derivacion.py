"""Derivation of a case's points to a dirección, an entity under tuición or another ministry.

The agents (classifier, detector) only propose; `Destinos.aplicar` sets the demand's fields when a
human approves. Closed catalogs (project rule): the cargo must be a dirección of the owning
institution (inactive ones too, as in the competence agent) and the sigla an entity under tuición.
"""

import uuid
from dataclasses import dataclass, field

from pydantic import BaseModel, Field, ValidationInfo, model_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Cargo, Compromiso, Demanda, Entidad, Ministerio
from app.models.cargo import NivelCargo
from app.services.tuicion import clave_sigla

NOTA_GABINETE = (
    "(Jefatura de Gabinete: solo diálogo o reunión con el Ministro/MAE sin otra dirección "
    "o viceministerio)"
)


def lista_direcciones(cargos) -> str:
    """`cargos`: anything with id, nombre, unidad, funciones (nivel optional)."""
    return "\n".join(
        f'- id: {c.id} | {c.nombre} | unidad: {c.unidad or "-"} | funciones: {c.funciones or "-"}'
        + (f" | {NOTA_GABINETE}" if getattr(c, "nivel", None) == NivelCargo.gabinete else "")
        for c in cargos
    )


class Derivacion(BaseModel):
    """At most one of cargo_id / entidad_sigla / fuera_de_competencia; none = not known yet."""

    que_piden: str | None = Field(default=None, min_length=1, max_length=200)
    cargo_id: uuid.UUID | None = None
    entidad_sigla: str | None = Field(default=None, min_length=1, max_length=100)
    fuera_de_competencia: bool = False
    # Which one, when it is another ministry's (prompt_v3); None = "otro ministerio" not said.
    ministerio: str | None = Field(default=None, min_length=1, max_length=50)

    @model_validator(mode="after")
    def _destino(self, info: ValidationInfo):
        marcados = (self.cargo_id is not None) + (self.entidad_sigla is not None)
        if marcados + self.fuera_de_competencia > 1:
            raise ValueError("Indique solo uno: cargo_id, entidad_sigla o fuera_de_competencia")
        if self.ministerio is not None and not self.fuera_de_competencia:
            raise ValueError("ministerio solo va con fuera_de_competencia")
        if info.context is None:  # a correction: checked when applied, against the database
            return self
        ctx = info.context
        if self.ministerio is not None and self.ministerio not in ctx.get("ministerios", set()):
            raise ValueError(f"ministerio {self.ministerio!r} no está en el catálogo")
        if self.cargo_id is not None and self.cargo_id not in ctx.get("cargos", set()):
            raise ValueError("cargo_id no está entre las direcciones disponibles")
        if self.entidad_sigla is not None and clave_sigla(self.entidad_sigla) not in ctx.get(
            "siglas", set()
        ):
            raise ValueError("entidad_sigla no está entre las entidades bajo tuición")
        return self


class PuntoDerivado(Derivacion):
    """SIMAT point: `numero` is its id_fuente, echoed from the PUNTOS list of the prompt."""

    numero: int
    que_piden: str = Field(min_length=1, max_length=200)


def validar_numeros(puntos: list[PuntoDerivado], info: ValidationInfo) -> list[PuntoDerivado]:
    permitidos = (info.context or {}).get("numeros") or set()
    if not permitidos:  # the case was sent with no PUNTOS list: anything returned is ignored
        return []
    numeros = [p.numero for p in puntos]
    if len(set(numeros)) != len(numeros) or not set(numeros) <= permitidos:
        raise ValueError(f"numero debe ser uno de {sorted(permitidos)}, sin repetir")
    return puntos


@dataclass
class Destinos:
    cargos: list[Cargo]
    entidades: list[Entidad]
    ministerios: list = field(default_factory=list)  # Ministerio rows (or bare codes in tests)

    def _codigo(self, m) -> str:
        return m if isinstance(m, str) else m.codigo

    @property
    def contexto(self) -> dict:
        return {
            "cargos": {c.id for c in self.cargos},
            "siglas": {clave_sigla(e.sigla) for e in self.entidades},
            "ministerios": {self._codigo(m) for m in self.ministerios},
        }

    def texto(self) -> str:
        """The closed lists for the prompt."""
        entidades = "\n".join(f"- {e.sigla} | {e.nombre}" for e in self.entidades)
        ministerios = "\n".join(f"- {m.codigo} | {m.nombre}" for m in self.ministerios)
        return (
            f"DIRECCIONES:\n{lista_direcciones(self.cargos)}\n\n"
            f"ENTIDADES BAJO TUICION:\n{entidades}\n\n"
            f"MINISTERIOS:\n{ministerios}"
        )

    def _nombre(self, p: dict) -> str:
        if p.get("cargo_id"):
            cargo = next((c for c in self.cargos if str(c.id) == str(p["cargo_id"])), None)
            return cargo.nombre if cargo else "dirección desconocida"
        if p.get("entidad_sigla"):
            clave = clave_sigla(p["entidad_sigla"])
            e = next((e for e in self.entidades if clave_sigla(e.sigla) == clave), None)
            return f"{e.nombre} ({e.sigla})" if e else "entidad desconocida"
        if not p.get("fuera_de_competencia"):
            return "sin derivar"
        if p.get("ministerio"):  # approval drops these points (2026-11-03)
            m = next((m for m in self.ministerios if self._codigo(m) == p["ministerio"]), None)
            return f"no se registra ({getattr(m, 'nombre', p['ministerio'])})"
        return "otro ministerio"

    def justificacion(self, puntos: list[dict], porque: str, respaldo: list[str] = ()) -> str:
        """Header built from the validated fields (the model never writes cargo names), then why.

        `respaldo`: what is asked when the model gave no points (e.g. the demands list)."""
        pedido = [p.get("que_piden") or p.get("texto", "")[:200] for p in puntos] or list(respaldo)
        piden = "; ".join(x for x in pedido if x)[:400] or "no se identificó"
        lineas = [
            f"- {(p.get('que_piden') or p.get('texto', ''))[:80]}: {self._nombre(p)}"
            for p in puntos
        ]
        derivar = "\n".join(lineas) if lineas else "- sin puntos que derivar"
        return f"Qué piden: {piden}\nDerivar a:\n{derivar}\n{porque}"

    def aplicar(self, demanda: Demanda | Compromiso, punto: dict) -> None:
        """Sets the demand's (or an acta commitment's) destination from a point dict; ValueError
        if it is not in the catalogs (a correction can carry anything)."""
        cargo, sigla = punto.get("cargo_id"), punto.get("entidad_sigla")
        fuera = bool(punto.get("fuera_de_competencia"))
        if bool(cargo) + bool(sigla) + fuera > 1:
            raise ValueError("Derivación no válida: indique solo una opción por punto.")
        if cargo:
            if str(cargo) not in {str(c.id) for c in self.cargos}:
                raise ValueError("Derivación no válida en: cargo_id.")
            demanda.cargo_competente_id = uuid.UUID(str(cargo))
        elif sigla:
            entidad = next(
                (e for e in self.entidades if clave_sigla(e.sigla) == clave_sigla(sigla)), None
            )
            if entidad is None:
                raise ValueError("Derivación no válida en: entidad_sigla.")
            demanda.entidad_responsable_id = entidad.id
        elif fuera:
            ministerio = punto.get("ministerio")
            if ministerio and ministerio not in {self._codigo(m) for m in self.ministerios}:
                raise ValueError("Derivación no válida en: ministerio.")
            if isinstance(demanda, Demanda):  # a commitment has no such fields: left undecided
                demanda.fuera_de_competencia = True
                demanda.ministerio_competente = ministerio or None


async def cargar_destinos(
    session: AsyncSession, institucion_id: uuid.UUID | None, *, con_viceministerios: bool = False
) -> Destinos:
    if institucion_id is None:
        return Destinos([], [])
    niveles = (
        (NivelCargo.direccion, NivelCargo.viceministerio)
        if con_viceministerios
        else (NivelCargo.direccion,)
    )
    cargos = await session.scalars(
        select(Cargo)
        .where(Cargo.institucion_id == institucion_id, Cargo.nivel.in_(niveles))
        .order_by(Cargo.nombre)
    )
    entidades = await session.scalars(
        select(Entidad)
        .where(
            Entidad.padre_id == institucion_id,
            Entidad.bajo_tuicion.is_(True),
            Entidad.sigla.is_not(None),
        )
        .order_by(Entidad.sigla)
    )
    # The Jefatura de Gabinete owns Minister-dialogue points; listed last (2026-11-03).
    gabinete = await session.scalars(
        select(Cargo).where(
            Cargo.institucion_id == institucion_id,
            Cargo.nivel == NivelCargo.gabinete,
            Cargo.por_defecto.is_(True),
        )
    )
    ministerios = await session.scalars(select(Ministerio).order_by(Ministerio.orden))
    return Destinos([*cargos, *gabinete], list(entidades), list(ministerios))
