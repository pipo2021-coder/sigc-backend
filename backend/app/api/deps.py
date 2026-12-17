import uuid

from fastapi import Cookie, Depends, HTTPException, Request, Response, status
from sqlalchemy import Select, exists, false, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.context import user_id_var
from app.core.db import get_session
from app.core.permissions import puede
from app.core.security import get_session_user_id, renew_session_if_half_spent, set_session_cookie
from app.models import Acuerdo, Caso, CasoActor, Compromiso, Contacto, Demanda, Entidad, Usuario
from app.models.base import Rol

# B2-02: the pantalla role (crisis-room TVs) is denied everything but what /sala/1..3 call.
PANTALLA_RUTAS = frozenset(
    ("GET", f"/api{p}")
    for p in (
        "/auth/me",
        "/sala",
        "/sala/bloqueos",
        "/sala/cifras",
        "/sala/noticias",
        "/sala/noticias/{noticia_id}",
        "/sala/caso/{caso_id}",
        "/sala/plazos",
        "/sala/tablero",
        "/mapa",
        "/mapa/semaforo",
        "/mapa/proyectos",
        "/mapa/limites",
        "/mapa/capas",
        "/mapa/capas/{capa_id}",
        "/mapa/capas/{capa_id}/rasgo/{indice}",
        "/bloqueos",  # the map's lifted-blockades layer
        "/catalogos",
    )
)


async def get_current_user(
    request: Request,
    response: Response,
    session: AsyncSession = Depends(get_session),
    token: str | None = Cookie(default=None, alias=settings.session_cookie),
) -> Usuario:
    user_id: uuid.UUID | None = await get_session_user_id(token) if token else None
    user = await session.get(Usuario, user_id) if user_id else None
    if user is None or not user.activo:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Sesión no válida o expirada.")
    ruta = getattr(request.scope.get("route"), "path", None)  # matched template, set before deps
    if user.rol == Rol.pantalla and (request.method, ruta) not in PANTALLA_RUTAS:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "No tiene permiso para esta acción.")
    # Crisis-room TVs poll all day: their session slides so a box that stays on never logs out.
    ttl = settings.session_ttl_pantalla_minutes
    if user.rol == Rol.pantalla and await renew_session_if_half_spent(token, ttl):
        set_session_cookie(response, token, ttl)
    user_id_var.set(user.id)
    return user


def require_permission(permiso: str):
    async def dependency(user: Usuario = Depends(get_current_user)) -> Usuario:
        if not puede(user.rol, permiso):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "No tiene permiso para esta acción.")
        return user

    return dependency


async def validador_o_enlace(user: Usuario = Depends(get_current_user)) -> Usuario:
    """Analysts/admins validate; unit liaisons answer and confirm their own items."""
    if not (puede(user.rol, "validar") or puede(user.rol, "responder_compromisos")):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "No tiene permiso para esta acción.")
    return user


def unidades_bajo(entidad_id: uuid.UUID) -> Select:
    """Ids of the unit and all its descendants, active or not (assigned work stays visible)."""
    arbol = select(Entidad.id).where(Entidad.id == entidad_id).cte(recursive=True)
    arbol = arbol.union(select(Entidad.id).join(arbol, Entidad.padre_id == arbol.c.id))
    return select(arbol.c.id)


def filtrar_casos(stmt: Select, user: Usuario) -> Select:
    """the project rules rule 8: every case query is scoped to the user's institution."""
    if user.institucion_id is None:
        return stmt.where(false())
    stmt = stmt.where(Caso.institucion_propietaria_id == user.institucion_id)
    if user.rol == Rol.entidad:
        # Entities only see cases with a demand or a commitment assigned to their unit or below.
        propias = unidades_bajo(user.entidad_id)
        # correlate(Caso) only: the outer query may itself select Demanda/Compromiso.
        demanda = (
            select(Demanda.id)
            .where(Demanda.caso_id == Caso.id, Demanda.entidad_responsable_id.in_(propias))
            .correlate(Caso)
        )
        compromiso = (
            select(Compromiso.id)
            .join(Acuerdo, Acuerdo.id == Compromiso.acuerdo_id)
            .where(Acuerdo.caso_id == Caso.id, Compromiso.entidad_responsable_id.in_(propias))
            .correlate(Caso)
        )
        stmt = stmt.where(exists(demanda) | exists(compromiso))
    return stmt


def persona_visible(persona_id, user: Usuario):
    """Rule 8 for persons, who have no institution: an actor or a contact of a visible case;
    as a contact only for who may see contacts (rule 3).
    `persona_id` is a value or a column (correlated, e.g. Persona.id)."""
    actor = select(Caso.id).join(CasoActor, CasoActor.caso_id == Caso.id)
    visible = exists(filtrar_casos(actor.where(CasoActor.persona_id == persona_id), user))
    if not puede(user.rol, "ver_contactos"):
        return visible
    contacto = select(Caso.id).join(Contacto, Contacto.caso_id == Caso.id)
    return visible | exists(filtrar_casos(contacto.where(Contacto.persona_id == persona_id), user))
