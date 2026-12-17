"""Case actors and contacts, shared by the SIMAT and CÓDICE loaders.

`registrar_actores` registers the actor the Detector researched (an organization or a person,
(project rule) and its referents; `aplicar_actores` fills the organization's
type and scope (only where still empty) and saves the representative as a case contact."""

import logging
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.normalizer.agent import load_context
from app.models import CasoActor, Conocimiento, Contacto, Organizacion, Persona, TipoOrganizacion
from app.models.base import Alcance, Calidad, Origen
from app.models.caso import RolActor
from app.services.conocimiento import clave
from app.services.parecidos import organizacion_parecida

log = logging.getLogger("sigc.services.actores")
DUDA = 0.6  # an actor card below this confidence is linked `por_confirmar`


async def aplicar_actores(
    session: AsyncSession,
    caso_id: uuid.UUID,
    datos: dict,
    telefonos: list[str],
    documento_id: uuid.UUID | None = None,
) -> None:
    tipo, alcance = datos.get("organizacion_tipo"), datos.get("organizacion_alcance")
    orgs = list(
        await session.scalars(
            select(Organizacion)
            .join(CasoActor, CasoActor.organizacion_id == Organizacion.id)
            .where(CasoActor.caso_id == caso_id, CasoActor.rol == RolActor.demandante)
        )
    )
    if tipo or alcance:
        for org in orgs:  # a human-set value is never overwritten
            if tipo and org.tipo is None:
                org.tipo = tipo
            if alcance and org.alcance is None:
                org.alcance = Alcance(alcance)
    rep = datos.get("representante") or {}
    if not rep.get("nombre"):
        return
    # the same signer already saved for this case (as a referent, or from an earlier document
    # such as the pliego when the acta arrives): complete that contact instead of repeating it
    mismos = await session.scalars(select(Contacto).where(Contacto.caso_id == caso_id))
    previo = next((c for c in mismos if clave(c.nombre) == clave(rep["nombre"])), None)
    # the signer speaks for the demanding organization when there is only one
    org_id = orgs[0].id if len(orgs) == 1 else None
    if previo is not None:
        previo.cargo = previo.cargo or rep.get("cargo")
        previo.organizacion_id = previo.organizacion_id or org_id
        previo.telefonos = list(dict.fromkeys([*previo.telefonos, *telefonos]))
        return
    session.add(
        Contacto(
            caso_id=caso_id,
            documento_id=documento_id,
            nombre=rep["nombre"],
            cargo=rep.get("cargo"),
            organizacion_id=org_id,
            telefonos=list(telefonos),
            origen=Origen.ia,
            calidad=Calidad.original,
        )
    )


async def registrar_actores(
    session: AsyncSession,
    caso,
    investigacion: dict,
    telefonos: list[str],
    documento_id: uuid.UUID | None,
) -> None:
    """The researched actor becomes the demanding actor (found or created); each referent becomes
    a Persona tied to whom they represent and a case contact. The caller flushed the case."""
    inv = investigacion or {}
    actor, org_actor = inv.get("actor") or {}, None
    if actor.get("nombre") and actor.get("tipo") in ("organizacion", "persona"):
        ficha = await _ficha(session, actor)
        dudoso = ficha is None or ficha.confianza is None or ficha.confianza < DUDA
        if actor["tipo"] == "persona":
            rep = await organizacion_parecida(session, actor.get("representa"))
            p = await buscar_o_crear_persona(
                session, actor["nombre"], actor.get("cargo"), rep.id if rep else None
            )
            fila = {"persona_id": p.id}
            if ficha is not None and ficha.persona_id is None:
                ficha.persona_id = p.id
        else:
            org_actor = await buscar_o_crear_organizacion(session, actor["nombre"], ficha)
            fila = {"organizacion_id": org_actor.id}
            if ficha is not None and ficha.organizacion_id is None:
                ficha.organizacion_id = org_actor.id
        session.add(
            CasoActor(caso_id=caso.id, rol=RolActor.demandante, por_confirmar=dudoso, **fila)
        )
    referentes = [
        r for r in inv.get("referentes") or [] if r.get("nombre") and r.get("tipo") == "persona"
    ]
    vistos = set()
    for r in referentes:
        if clave(r["nombre"]) in vistos:
            continue
        vistos.add(clave(r["nombre"]))
        org = (
            await organizacion_parecida(session, r["representa"])
            if r.get("representa")
            else org_actor
        )
        org_id = org.id if org else None
        p = await buscar_o_crear_persona(session, r["nombre"], r.get("cargo"), org_id)
        ficha = await _ficha(session, r)
        if ficha is not None and ficha.persona_id is None:
            ficha.persona_id = p.id
        session.add(
            Contacto(
                caso_id=caso.id, documento_id=documento_id, nombre=r["nombre"],
                cargo=r.get("cargo"), organizacion_id=org_id, persona_id=p.id,
                # the document's phones belong to its signer only when there is just one
                telefonos=list(telefonos) if len(referentes) == 1 else [],
                origen=Origen.ia, calidad=Calidad.original,
            )
        )  # fmt: skip
    await session.flush()


async def buscar_persona(session: AsyncSession, nombre: str) -> Persona | None:
    """By normalized name or alias, the oldest first."""
    k = clave(nombre)
    return await session.scalar(
        select(Persona)
        .where((Persona.nombre_normalizado == k) | Persona.alias.any(k))
        .order_by(Persona.created_at, Persona.id)
        .limit(1)
    )


async def buscar_o_crear_persona(
    session: AsyncSession,
    nombre: str,
    cargo: str | None = None,
    organizacion_id: uuid.UUID | None = None,
    origen: Origen = Origen.ia,
) -> Persona:
    """By normalized name or alias; a known role or organization is never overwritten."""
    k = clave(nombre)
    p = await buscar_persona(session, nombre)
    if p is None:
        p = Persona(nombre=nombre, nombre_normalizado=k, alias=[], origen=origen)
        session.add(p)
    p.cargo = p.cargo or cargo
    p.organizacion_id = p.organizacion_id or organizacion_id
    await session.flush()
    return p


async def _ficha(session: AsyncSession, item: dict) -> Conocimiento | None:
    cid = item.get("conocimiento_id")
    if not cid:
        return None
    try:
        return await session.get(Conocimiento, uuid.UUID(str(cid)))
    except ValueError:  # the actor is still linked, without its card
        log.warning("registrar_actores: conocimiento_id inválido, ficha no vinculada")
        return None


async def buscar_o_crear_organizacion(
    session: AsyncSession, nombre: str, ficha: Conocimiento | None = None
) -> Organizacion:
    """An existing one by name, card name, sigla or alias; else a new one (origen=ia) with type,
    scope and municipality only when they are in the catalogs (rules 2 and 4)."""
    datos = (ficha.datos or {}) if ficha else {}
    nombres = [nombre, *([ficha.nombre, datos.get("sigla"), *ficha.alias] if ficha else [])]
    for n in dict.fromkeys(n for n in nombres if isinstance(n, str) and n.strip()):
        if (org := await organizacion_parecida(session, n)) is not None:
            return org
    tipo, alcance, municipio = datos.get("tipo"), datos.get("alcance"), datos.get("municipio")
    if not (isinstance(tipo, str) and await session.get(TipoOrganizacion, tipo)):
        tipo = None
    alcance = Alcance(alcance) if isinstance(alcance, str) and alcance in set(Alcance) else None
    municipio_ine = None
    if ficha is not None and isinstance(municipio, str) and municipio.strip():
        geo = (await load_context(session)).geo.resolve(ficha.departamento, municipio)
        municipio_ine = geo.municipio_ine
    org = Organizacion(
        nombre_normalizado=nombre,
        sigla=datos.get("sigla") if isinstance(datos.get("sigla"), str) else None,
        alias=[a for a in dict.fromkeys(ficha.alias if ficha else []) if a != nombre],
        tipo=tipo,
        alcance=alcance,
        municipio_ine=municipio_ine,
        origen=Origen.ia,
        calidad=Calidad.original,
    )
    session.add(org)
    await session.flush()
    return org
