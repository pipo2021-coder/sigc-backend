"""Classifier agent: case text -> sector, origin, phase, scope, organizations, demands (SPEC §4).

Works on the normalizer's cleaned output, so it never sees mojibake or actors flagged as people.
Free text and the SIMAT contact fields reach it whole (Álvaro, 2026-10-30). The contact fields
are read from staging, not the clean record: the clean record is returned by the API and must
not carry them (project rule).
Like every agent it only writes `propuesta` rows. The municipality is resolved
deterministically against the INE catalog, never taken from the LLM (project rule).
"""

import asyncio
import hashlib
import json
import logging
import uuid
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents import llm
from app.agents.classifier.schema import ClasificacionV3
from app.agents.normalizer import config as normalizer_config
from app.agents.normalizer.agent import AGENTE as NORMALIZER
from app.agents.normalizer.agent import load_context
from app.core.config import settings
from app.models import (
    Fase,
    Propuesta,
    Sector,
    StagingSimatCaso,
    StagingSimatPunto,
    StagingSimatPuntoSeguimiento,
    StagingSimatSeguimiento,
    TipoOrganizacion,
)
from app.models.propuesta import EstadoPropuesta
from app.services.carga_simat import casos_de_simat, del_ministerio_simat, institucion_simat
from app.services.derivacion import Destinos, cargar_destinos
from app.services.ejemplos import cargar, con_ejemplos, elegir, tokens_aprox
from app.services.reproponer import no_retirada

log = logging.getLogger("sigc.agents.classifier")
AGENTE = "classifier"
PROMPT_VERSION = "prompt_v3"
PROMPT = (Path(__file__).parent / f"{PROMPT_VERSION}.md").read_text(encoding="utf-8")
CONFIANZA_MINIMA = 0.6  # below this a human must look at it before approving
_SIN_REVISAR = (EstadoPropuesta.pendiente, EstadoPropuesta.requiere_revision)
_CAMPOS = (
    ("Tipo en el SIMAT", "tipo"),
    ("Descripción", "descripcion"),
    ("Detalle", "detallecda"),
    ("Motivo de alarma", "porquealarm"),
    ("Lugar de presentación", "ubicacionpresentacion"),
)


def texto_del_caso(caso: dict, seguimientos: list[dict], contactos: list[str] = ()) -> str:
    return texto_y_telefonos(caso, seguimientos, contactos)[0]


def texto_y_telefonos(
    caso: dict, seguimientos: list[dict], contactos: list[str] = ()
) -> tuple[str, list[str]]:
    """The text sent to the LLM (cleaned fields only, organizations without possible people) and
    the phones it carried, kept on the server for the case contact."""
    partes = [f"{titulo}: {caso[campo]}" for titulo, campo in _CAMPOS if caso.get(campo)]
    orgs = [a["nombre"] for a in caso.get("actores", []) if not a["posible_persona"]]
    if orgs:
        partes.append("Actores: " + "; ".join(orgs))
    for s in sorted(seguimientos, key=lambda s: s.get("fechaseg") or "")[-5:]:
        lugar = " / ".join(x for x in (s.get("departamento"), s.get("municipio")) if x)
        fecha = s.get("fechaseg") or "s/f"
        partes.append(f"Seguimiento {fecha} ({lugar}): {s.get('situacionactual')}")
    partes += [f"Contacto de la fuente: {c}" for c in contactos]
    # Full text, contacts included (Álvaro, 2026-10-30); the phones also feed the contact.
    crudo = "\n".join(partes)
    return crudo, llm.extraer_telefonos(crudo)


async def _limpios(session: AsyncSession, tabla: str) -> dict[uuid.UUID, dict]:
    rows = await session.scalars(
        select(Propuesta)
        .where(
            Propuesta.agente == NORMALIZER,
            Propuesta.version_prompt == normalizer_config.VERSION,
            Propuesta.objeto_tipo == tabla,
        )
        .order_by(Propuesta.created_at)
    )
    return {p.objeto_id: p.contenido for p in rows}


async def _contactos_por_caso(session: AsyncSession) -> dict[str, list[str]]:
    """Raw SIMAT contact fields per case (contacto_fuente, datoscontacto), straight from staging."""
    out: dict[str, list[str]] = {}
    for modelo in (StagingSimatSeguimiento, StagingSimatPuntoSeguimiento):
        for fila in await session.scalars(select(modelo)):
            for campo in sorted(normalizer_config.CONTACT_FIELDS):
                # the extractor renames contactofuente; datoscontacto keeps its name
                valor = fila.payload.get(campo) or fila.payload.get(campo.replace("_", ""))
                if valor and str(valor).strip():
                    lista = out.setdefault(str(fila.payload.get("idprincipal")), [])
                    if str(valor).strip() not in lista:
                        lista.append(str(valor).strip())
    return out


async def _puntos_por_caso(session: AsyncSession) -> dict[str, list[tuple[int, str]]]:
    """Clean demand points per SIMAT case: (id_fuente, text), the id being the point's number."""
    limpios = await _limpios(session, "staging_simat_punto")
    filas = await session.scalars(
        select(StagingSimatPunto).where(StagingSimatPunto.archivo == "simat:demandapunto")
    )
    out: dict[str, list[tuple[int, str]]] = {}
    for fila in filas:
        c = limpios.get(fila.id)
        if c is None or c["excluir"]:
            continue
        texto = c["limpio"].get("descripcionpto") or "(sin texto)"
        out.setdefault(str(fila.payload.get("idprincipal")), []).append(
            (int(fila.id_fuente), texto)
        )
    return {k: sorted(v) for k, v in out.items()}


def mensaje_derivacion(puntos: list[tuple[int, str]], destinos: Destinos) -> str:
    """Closed lists appended to the case text, with the numbered points."""
    lista = "\n".join(f"- numero: {n} | {t[:1000]}" for n, t in puntos)
    return f"{destinos.texto()}\n\nPUNTOS:\n{lista or '(ninguno)'}"


def instrucciones(catalogos: dict[str, set[str]]) -> str:
    """The system prompt with the closed catalogs filled in (shared with evals/classifier)."""
    return PROMPT.format(
        sectores=", ".join(sorted(catalogos["sector"])),
        fases=", ".join(sorted(catalogos["fase"])),
        tipos_organizacion=", ".join(sorted(catalogos.get("organizacion_tipo", ()))),
    )


async def cargar_catalogos(session: AsyncSession) -> dict[str, set[str]]:
    return {
        "sector": set(await session.scalars(select(Sector.codigo))),
        "fase": set(await session.scalars(select(Fase.codigo))),
        "organizacion_tipo": set(await session.scalars(select(TipoOrganizacion.codigo))),
    }


def armar_contenido(res, ctx) -> tuple[dict, list[str]]:
    """The LLM result as proposal content plus the reasons a human must look at it first.

    Shared with the existing-cases mode (casos.py)."""
    contenido: dict = {"intentos": res.intentos, "tokens": res.tokens}
    revisar = []
    if res.datos is None:
        revisar.append("salida_invalida")
        contenido["error"] = res.error
    else:
        contenido["clasificacion"] = res.datos.model_dump(mode="json")
        lugar = res.datos.lugar_mencionado
        geo = ctx.geo.resolve(lugar.departamento, lugar.municipio)
        contenido["municipio_ine"] = geo.municipio_ine
        if geo.problema and (lugar.departamento or lugar.municipio):
            revisar.append(geo.problema)
        if res.datos.confianza < CONFIANZA_MINIMA:
            revisar.append("confianza_baja")
    contenido["revision"] = revisar
    return contenido, revisar


async def run(session: AsyncSession, completar=llm.completar_json) -> dict[str, int]:
    ctx = await load_context(session)
    catalogos = await cargar_catalogos(session)
    sistema = instrucciones(catalogos)
    # A catalog change (e.g. new sectors) re-proposes unreviewed cases, like a SIMAT edit does.
    firma = hashlib.sha256(json.dumps(sorted(map(sorted, catalogos.values()))).encode()).hexdigest()
    casos = await _limpios(session, "staging_simat_caso")
    segs: dict[str, list[dict]] = {}
    for c in (await _limpios(session, "staging_simat_seguimiento")).values():
        if not c["excluir"]:
            segs.setdefault(str(c["limpio"].get("idprincipal")), []).append(c["limpio"])

    staging = {r.id: r for r in await session.scalars(select(StagingSimatCaso))}
    previas = {
        p.objeto_id: p
        for p in await session.scalars(
            select(Propuesta)
            .where(
                Propuesta.agente == AGENTE,
                Propuesta.objeto_tipo == "clasificacion_caso",
                no_retirada(),  # not a human answer
            )
            .order_by(Propuesta.created_at)
        )
    }
    puntos = await _puntos_por_caso(session)
    contactos = await _contactos_por_caso(session)
    destinos = await cargar_destinos(session, await institucion_simat(session))
    # B5-18: a `principal` the SIGC wrote comes back with the next extraction; it has its case.
    ya_en_sigc = await casos_de_simat(session, [int(f.payload["id"]) for f in staging.values()])
    pendientes = []
    for staging_id, contenido in casos.items():
        caso, fila = contenido["limpio"], staging.get(staging_id)
        if (
            contenido["excluir"]
            or fila is None
            or not del_ministerio_simat(caso.get("institucion"))
        ):
            continue
        if int(fila.payload["id"]) in ya_en_sigc or fila.ausente_desde:  # B5-17: deleted there
            continue
        previa = previas.get(staging_id)
        if previa and (
            previa.estado not in _SIN_REVISAR  # a human already decided; re-sync is sprint 5
            or (
                previa.version_prompt == PROMPT_VERSION  # an older prompt is proposed again
                and previa.contenido.get("hash_registro") == fila.hash_registro
                and previa.contenido.get("catalogos") == firma
            )
        ):
            continue
        pendientes.append((fila, caso, previa))

    # One owner: no institution filter. Built once; each case drops itself from the pool.
    pool = await cargar(session, AGENTE, "clasificacion_caso", cache={})
    limite = asyncio.Semaphore(settings.llm_concurrency)
    telefonos = {
        str(caso.get("id")): texto_y_telefonos(
            caso, segs.get(str(caso.get("id")), []), contactos.get(str(caso.get("id")), [])
        )
        for _, caso, _ in pendientes
    }

    async def clasificar(fila, caso: dict):
        async with limite:
            pts = puntos.get(str(caso.get("id")), [])
            texto = telefonos[str(caso.get("id"))][0]
            texto += "\n\n" + mensaje_derivacion(pts, destinos)
            texto = con_ejemplos(texto, elegir(pool, excluir_objeto_id=fila.id))
            contexto = catalogos | destinos.contexto | {"numeros": {n for n, _ in pts}}
            return await completar(sistema, texto, ClasificacionV3, contexto=contexto)

    resultados = await asyncio.gather(
        *(clasificar(fila, caso) for fila, caso, _ in pendientes), return_exceptions=True
    )

    conteo = {"clasificados": 0, "requiere_revision": 0, "tokens": 0, "fallidos": 0}
    for (fila, caso, previa), res in zip(pendientes, resultados, strict=True):
        if isinstance(res, Exception):
            # Provider down or rejecting: nothing is saved for this case, the next run retries it.
            causa = type(res).__name__
            log.warning("classifier: caso %s sin clasificar (%s)", fila.id_fuente, causa)
            conteo["fallidos"] += 1
            continue
        if previa:
            # Re-read under lock: an analyst may have reviewed it while the LLM was answering.
            previa = await session.get(
                Propuesta, previa.id, with_for_update=True, populate_existing=True
            )
            if previa is not None and previa.estado not in _SIN_REVISAR:
                continue
            if previa is not None:
                await session.delete(previa)  # source or catalogs changed before any review
        contenido, revisar = armar_contenido(res, ctx)
        justificacion = None
        if res.datos is not None:
            justificacion = destinos.justificacion(
                contenido["clasificacion"]["puntos"], res.datos.justificacion, res.datos.demandas
            )
        contenido |= {"hash_registro": fila.hash_registro, "catalogos": firma}
        contenido["telefonos"] = telefonos[str(caso.get("id"))][1]  # analysts only (rule 3)
        contenido["ejemplos"] = [
            str(e.propuesta_id) for e in elegir(pool, excluir_objeto_id=fila.id)
        ]
        p = Propuesta(
            agente=AGENTE,
            version_prompt=PROMPT_VERSION,
            objeto_tipo="clasificacion_caso",
            objeto_id=fila.id,
            contenido=contenido,
            confianza=res.datos.confianza if res.datos else None,
            justificacion=justificacion or "La salida no validó.",
            estado=EstadoPropuesta.requiere_revision if revisar else EstadoPropuesta.pendiente,
        )
        session.add(p)
        await session.flush()
        from app.services import aprobacion_automatica  # noqa: PLC0415

        await aprobacion_automatica.intentar(session, p)
        conteo["clasificados"] += 1
        conteo["requiere_revision"] += bool(revisar)
        conteo["tokens"] += res.tokens
    await session.commit()
    log.info(
        "classifier: %s ejemplos=%d (~%d tokens/llamada)",
        conteo,
        len(elegir(pool)),
        tokens_aprox(elegir(pool)),
    )
    return conteo
