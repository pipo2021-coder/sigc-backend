"""Single place for the state sets that readers treat as closed / not awaiting a response."""

from app.models.caso import Caso
from app.models.demanda import EstadoCompromiso, EstadoDemanda

DEMANDA_CERRADA = (EstadoDemanda.cumplida, EstadoDemanda.rechazada)
# atendida: valid response received, still to be fulfilled (no longer awaiting a response).
DEMANDA_ATENDIDA = (EstadoDemanda.atendida,)
DEMANDA_SIN_RESPUESTA_PENDIENTE = DEMANDA_CERRADA + DEMANDA_ATENDIDA
COMPROMISO_CERRADO = (EstadoCompromiso.cumplido,)
# Not yet answered nor marked unfulfilled (consultor, dashboard's upcoming deadlines).
DEMANDA_ABIERTA = (EstadoDemanda.pendiente, EstadoDemanda.en_atencion)
# Still awaiting a valid response (unlike DEMANDA_ABIERTA, includes incumplida).
DEMANDA_ABIERTA_O_INCUMPLIDA = (*DEMANDA_ABIERTA, EstadoDemanda.incumplida)
COMPROMISO_ABIERTO = (
    EstadoCompromiso.pendiente,
    EstadoCompromiso.en_cumplimiento,
    EstadoCompromiso.incumplido,
)
# Items that can be overdue: the same sets as compromisos.situacion and the deadlines agent
# (case list "con vencidos", the dashboard's overdue KPIs).
DEMANDA_VENCIBLE = DEMANDA_ABIERTA_O_INCUMPLIDA
COMPROMISO_VENCIBLE = COMPROMISO_ABIERTO
# The only state whose pendings stop being urgent (consultas.caso_no_cerrado_sql, B4-01).
CASO_CERRADO = "cerrado"
# Cases that no longer count as active (list chip, dashboard, actor ranking).
CASO_INACTIVO = (CASO_CERRADO, "vigilancia")


_ATENCION = frozenset({"derivado", "en_atencion", "respondido"})
TRANSICIONES: dict[str, frozenset[str]] = {
    "recibido": frozenset({"derivado", "conflicto"}),
    "derivado": _ATENCION | {"vigilancia", "escalado", "conflicto"},
    "en_atencion": _ATENCION | {"vigilancia", "escalado", "conflicto"},
    "respondido": _ATENCION | {"vigilancia", "escalado", "conflicto"},
    "escalado": _ATENCION | {"vigilancia", "conflicto"},
    "conflicto": frozenset({"acuerdo", "en_atencion", "escalado", "vigilancia"}),
    "acuerdo": _ATENCION | {"vigilancia", "escalado", "conflicto"},
    "vigilancia": frozenset({"en_atencion", "conflicto", "cerrado"}),
    "cerrado": frozenset(),
}


# Overdue cases sit in derivado and unfulfilled commitments in acuerdo, beyond the SPEC's two;
# conflicto already outranks escalado, so it is not here.
ESCALABLE_DESDE = ("derivado", "en_atencion", "respondido", "acuerdo")


class TransicionInvalida(Exception):
    def __init__(self, desde: str, hacia: str):
        super().__init__(f"Transición de estado no permitida: {desde} -> {hacia}.")
        self.desde, self.hacia = desde, hacia


def cambiar_estado(caso: Caso, nuevo: str) -> bool:
    """The only way to move a case's estado. False if already there; raises if not allowed."""
    if caso.estado == nuevo:
        return False
    if nuevo not in TRANSICIONES.get(caso.estado, frozenset()):
        raise TransicionInvalida(caso.estado, nuevo)
    caso.estado = nuevo
    return True


def acuerdo_registrado(caso: Caso) -> None:
    """An agreement joined the case (by hand or by acta): a conflict stops being one."""
    if caso.estado == "conflicto":
        cambiar_estado(caso, "acuerdo")


def estado_por_respuestas(respondidos: list[bool]) -> str:
    """derivado: nothing answered; en_atencion: some; respondido: all."""
    if not any(respondidos):
        return "derivado"
    return "respondido" if all(respondidos) else "en_atencion"
