"""Role matrix from docs/SPEC.md §3."""

from app.models.base import Rol

PERMISOS: dict[str, frozenset[Rol]] = {
    "registrar": frozenset({Rol.admin, Rol.analista}),
    "validar": frozenset({Rol.admin, Rol.analista}),
    "prioridad_manual": frozenset({Rol.admin, Rol.analista, Rol.autoridad}),
    "responder_compromisos": frozenset({Rol.entidad}),
    "atender_escalamiento": frozenset({Rol.admin, Rol.analista, Rol.autoridad}),
    "administrar": frozenset({Rol.admin}),
    "ver_actores": frozenset({Rol.admin, Rol.analista, Rol.autoridad}),
    # the project rules rule 3: source contacts are visible only to analysts.
    "ver_contactos": frozenset({Rol.analista, Rol.admin}),  # admin too: Álvaro, 04/11/2026
    # Sampled auto-approvals and manual reverts are the analyst's call (admin too: decision 8).
    "revisar_muestra": frozenset({Rol.analista, Rol.admin}),
    "controlar_sala": frozenset({Rol.admin, Rol.analista}),
    "ver_salud": frozenset({Rol.admin, Rol.analista}),  # integrations health screen
    # Raw SIMAT follow-ups carry source contacts, so the history screen follows ver_contactos.
    "ver_historico_simat": frozenset({Rol.admin, Rol.analista}),
    "ver_urgente": frozenset({Rol.admin, Rol.analista, Rol.autoridad}),
}


def puede(rol: Rol, permiso: str) -> bool:
    return rol in PERMISOS[permiso]
