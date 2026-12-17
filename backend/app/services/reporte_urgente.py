"""Daily report to the authority (e-mail + WhatsApp group): the /hoy screen as a short text."""

import asyncio
import logging
import re
import uuid
from datetime import date, datetime, time, timedelta
from pathlib import Path

from redis.asyncio import Redis
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.recomendador.agent import lector
from app.core.audit import audit_bulk
from app.core.config import settings
from app.core.dates import LA_PAZ, ahora, hoy_la_paz
from app.integrations import whatsapp
from app.models import Alerta, Auditoria, Usuario
from app.models.alerta import NivelAlerta, TipoAlerta
from app.models.base import Rol
from app.services import reporte_grupo, salud, urgencias

log = logging.getLogger("sigc.reporte_urgente")
_DIAS = ("lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo")
_MESES = ("enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto",
          "septiembre", "octubre", "noviembre", "diciembre")  # fmt: skip


def _enlace() -> str:
    return f"{settings.sigc_url}/hoy"


def _titulo(it: dict) -> str:
    return (it.get("textos") or {}).get("titulo") or (it.get("caso") or {}).get("titulo") or ""


def _por_caso(items: list[dict]) -> list[list[dict]]:
    """One group per case, in the order of its most urgent row (items arrive sorted)."""
    grupos: dict[str, list[dict]] = {}
    for it in items:
        clave = (it.get("caso") or {}).get("id") or it["id"]
        grupos.setdefault(str(clave), []).append(it)
    return list(grupos.values())


def _telefono(q: dict) -> str:
    # only the ministry cargo's own numbers: the group is not analyst-only (rule 3)
    partes = [f"{et} {q[k]}" for k, et in (("celular", "cel."), ("interno", "int.")) if q.get(k)]
    return f", {' / '.join(partes)}" if partes else ""


# tipo -> (label without date, label with {f} = the deadline)
_OTRA_FILA = {
    "bloqueo_activo": ("un bloqueo activo", None),
    "medida_anunciada": ("una medida anunciada", None),
    "punto_vencido": ("un punto sin responder", "un punto sin responder que venció el {f}"),
    "punto_por_vencer": ("un punto por vencer", "un punto que vence el {f}"),
    "compromiso_vencido": ("una promesa sin cumplir", "una promesa sin cumplir que venció el {f}"),
    "compromiso_por_vencer": ("una promesa por vencer", "una promesa que vence el {f}"),
    "escalado_en_gabinete": ("un caso escalado a Jefatura de Gabinete", None),
    "riesgo_subio": ("el riesgo subió", None),
}


def _otra_fila(it: dict) -> str:
    sin, con = _OTRA_FILA.get(it["tipo"], (it["tipo"].replace("_", " "), None))
    fecha = (it.get("plazo") or {}).get("fecha")
    return con.format(f=f"{date.fromisoformat(fecha[:10]):%d/%m}") if con and fecha else sin


def _donde(it: dict) -> str:
    d = it.get("donde") or {}
    return (d.get("municipio") or re.sub(r"\s*\([^)]*\)", "", d.get("texto") or "")).strip()


_LEYENDA_IA = "IA: texto escrito por el sistema; nadie lo revisó todavía."


def _de_ia(it: dict) -> bool:
    """Unreviewed AI (ruling 6): the recommender wrote the texts, or the AI took the blockade
    from the press and nobody validated it."""
    return bool((it.get("textos") or {}).get("ia") or it.get("ia"))


def _titulo_marcado(it: dict) -> str:
    """The fallback format marks once, on the title."""
    return _titulo(it) + (" (IA)" if _de_ia(it) else "")


def _que_piden(it: dict) -> str | None:
    t = (it.get("textos") or {}).get("que_piden")
    puntos = (it.get("que_piden") or {}).get("puntos") or []
    if t and len(puntos) > 1 and t == "; ".join(puntos):  # no AI text: do not dump every point
        mas = len(puntos) - 1
        return f"{puntos[0]} y {mas} {'punto más' if mas == 1 else 'puntos más'}"
    return t


def _parrafo(n: int, grupo: list[dict]) -> str:
    it = grupo[0]
    t = it.get("textos") or {}
    frases = [_titulo_marcado(it)]
    donde = _donde(it)
    if donde and donde.lower() not in frases[0].lower():
        frases[0] += f" ({donde})"
    if it.get("desde"):
        d = datetime.fromisoformat(it["desde"]).astimezone(LA_PAZ).date()
        frases[0] += f", desde el {d:%d/%m}"
    frases[0] += "."
    qp = it.get("quien_pide") or {}
    piden = _que_piden(it)
    if piden:
        quien = qp.get("organizacion") or qp.get("sigla")
        frases.append(f"{quien} pide: {piden}." if quien else f"Piden: {piden}.")
    if (it.get("plazo") or {}).get("texto"):
        frases.append(f"Plazo: {it['plazo']['texto']}.")
    if t.get("que_viene"):
        frases.append(
            t["que_viene"] if t["que_viene"].endswith((".", "?")) else t["que_viene"] + "."
        )
    if t.get("que_hacemos"):
        h = t["que_hacemos"]
        frases.append(h if h.endswith(("?", ".")) else h + ".")
    if len(grupo) > 1:
        frases.append(f"También: {'; '.join(dict.fromkeys(_otra_fila(o) for o in grupo[1:]))}.")
    q = it.get("quien_lo_tiene")
    if q:
        quien = ", ".join(x for x in (q.get("titular") or q.get("cargo"), q.get("unidad")) if x)
        frases.append(f"Lo lleva {quien}{_telefono(q)}.")
    return f"{n}. " + " ".join(frases)


def texto(lista: dict, hoy: date) -> str:
    """The minister's version: situation, one numbered paragraph per case, week, yesterday."""
    fecha = f"{_DIAS[hoy.weekday()]} {hoy.day} de {_MESES[hoy.month - 1]}"
    partes = [f"SIGC · {fecha}", lista["frase"]]
    partes += [_parrafo(n, g) for n, g in enumerate(_por_caso(lista["items"]), 1)]
    sin_fecha = dict.fromkeys(
        x for x in ((o.get("caso") or {}).get("titulo") for o in lista["observacion"]) if x
    )
    if sin_fecha:
        partes.append(f"Esta semana: {', '.join(sin_fecha)}.")  # they do have a date (B4-15)
    if lista["ayer"]:
        partes.append(f"Ayer: {'; '.join(dict.fromkeys(lista['ayer']))}.")
    if any(_de_ia(i) for i in lista["items"]):
        partes.append(_LEYENDA_IA)
    partes.append(f"Ver más: {_enlace()}")  # nobody decides from Hoy
    return "\n\n".join(partes)


def texto_corto(lista: dict, hoy: date) -> str:
    """WhatsApp: the situation sentence, one line per case, the link."""
    lineas = [f"SIGC · {lista['frase']}"]
    grupos = _por_caso(lista["items"])
    lineas += [f"{n}. {_titulo_marcado(g[0])}" for n, g in enumerate(grupos, 1)]
    if any(_de_ia(g[0]) for g in grupos):
        lineas.append(_LEYENDA_IA)
    lineas.append(_enlace())
    return "\n".join(lineas)


def _n(n: int, uno: str, varios: str) -> str:
    return f"{n} {uno if n == 1 else varios}"


def _texto_tablero(tablero: dict, hoy: date, adjunto: bool = True) -> str:
    """Format `tablero`: the six figures of the one-page board (the PDF has the rest)."""
    c = tablero["cifras"]
    return "\n".join(
        [
            f"SIGC · {_DIAS[hoy.weekday()]} {hoy.day} de {_MESES[hoy.month - 1]}",
            f"- {_n(c['bloqueos_activos'], 'bloqueo activo', 'bloqueos activos')}",
            f"- {_n(c['casos_crisis'], 'caso en crisis', 'casos en crisis')}",
            f"- {_n(c['compromisos_vencidos'], 'compromiso vencido', 'compromisos vencidos')}",
            f"- {_n(c['casos_abiertos'], 'caso abierto', 'casos abiertos')}",
            f"- {_n(c['plazos_hoy'], 'plazo hoy', 'plazos hoy')}",
            f"- {_n(c['notas_24h'], 'nota de prensa', 'notas de prensa')} en 24 h",
            f"{'Tablero completo en el PDF adjunto. ' if adjunto else ''}Ver más: {_enlace()}",
        ]
    )


def _cuerpos(
    lista: dict,
    hoy: date,
    parte: dict | None = None,
    tablero: dict | None = None,
    adjunto: bool = True,
) -> tuple[str, dict]:
    """Mail body per REPORTE_URGENTE_FORMATO: (plain text, extra recipient fields).

    `parte` is the loaded "parte de situación" (format `parte` only); without it that format
    falls back to `html`, so the report always goes out."""
    formato = settings.reporte_urgente_formato
    if formato == "actual":
        return texto(lista, hoy), {}
    if formato == "tablero" and tablero is not None:
        return _texto_tablero(tablero, hoy, adjunto), {}
    from app.services import reporte_parte, reporte_partes  # noqa: PLC0415  (they import this)

    anexo = reporte_partes.texto(lista, hoy)
    anexo_html = reporte_partes.html(lista, hoy)
    if formato == "parte" and parte is not None:
        cuerpo = re.search(r"<body[^>]*>(.*)</body>", anexo_html, re.S).group(1)
        portada = reporte_parte.html(parte, hoy)
        html_ = portada[: -len("</body></html>")] + f"{cuerpo}</body></html>"
        asunto = reporte_parte.asunto(parte, hoy)
        return f"{reporte_parte.texto(parte, hoy)}\n\n{anexo}", {"html": html_, "asunto": asunto}
    return anexo, {"html": anexo_html} if formato != "texto" else {}


def _whatsapp(
    lista: dict, hoy: date, parte: dict | None = None, tablero: dict | None = None
) -> str:
    if settings.reporte_urgente_formato == "actual":
        return texto_corto(lista, hoy)
    if settings.reporte_urgente_formato == "tablero" and tablero is not None:
        return _texto_tablero(tablero, hoy, adjunto=False)
    from app.services import reporte_parte, reporte_partes  # noqa: PLC0415

    if settings.reporte_urgente_formato == "parte" and parte is not None:
        return reporte_parte.whatsapp(parte, hoy)
    return reporte_partes.whatsapp(lista, hoy)


async def _parte(
    session: AsyncSession, institucion_id: uuid.UUID, lista: dict, hoy: date
) -> dict | None:
    """The parte for format `parte`; None otherwise or when loading fails (html fallback)."""
    if settings.reporte_urgente_formato != "parte":
        return None
    from app.services import reporte_parte  # noqa: PLC0415

    try:
        return await reporte_parte.cargar(session, institucion_id, lista, hoy, ahora())
    except Exception as e:
        await session.rollback()
        log.error("reporte urgente: sin parte para %s (%s: %s); sale el formato html",
                  institucion_id, type(e).__name__, e)  # fmt: skip
        return None


async def _tablero(
    session: AsyncSession, institucion_id: uuid.UUID, hoy: date
) -> dict | None:
    """The board for format `tablero`; None otherwise or when it fails (html fallback)."""
    if settings.reporte_urgente_formato != "tablero":
        return None
    from app.services import tablero_diario  # noqa: PLC0415

    try:
        return await tablero_diario.armar(session, lector(institucion_id), ahora())
    except Exception as e:
        await session.rollback()
        log.error("reporte urgente: sin tablero para %s (%s: %s); sale el formato html",
                  institucion_id, type(e).__name__, e)  # fmt: skip
        return None


async def _lista(session: AsyncSession, institucion_id: uuid.UUID) -> dict:
    # Rule 3 (B2-01): the authority and the WhatsApp group never get the source's contacts; the
    # ministry cargo's own cel./int. are not free text and stay (see _telefono).
    from app.agents.llm import quitar_contactos_de  # noqa: PLC0415  (agents import services)

    return quitar_contactos_de(await urgencias.armar(session, lector(institucion_id), ahora()))


async def _pdf(
    session: AsyncSession,
    institucion_id: uuid.UUID,
    lista: dict,
    hoy: date,
    parte: dict | None = None,
    tablero: dict | None = None,
) -> str:
    """Writes the attachment (dashboard + the same three parts) and returns its relative path."""
    from app.services import reporte_pdf  # noqa: PLC0415  (it imports this module's siblings)

    if tablero is not None:  # format `tablero`: the one-page board
        contenido = await reporte_pdf.generar_tablero(
            session, lector(institucion_id), hoy, tablero
        )
    else:
        contenido = await reporte_pdf.generar(session, lector(institucion_id), lista, hoy, parte)
    relativa = f"reportes/{hoy.isoformat()}/{institucion_id}.pdf"
    destino = Path(settings.documentos_dir) / relativa
    destino.parent.mkdir(parents=True, exist_ok=True)
    destino.write_bytes(contenido)
    return relativa


async def generar(session: AsyncSession) -> int:
    """One alert per active authority and analyst per day (also when nothing is urgent)."""
    hoy = hoy_la_paz()
    # plain rows, not ORM objects: a rollback below would expire them
    autoridades = (
        await session.execute(
            select(Usuario.id, Usuario.email, Usuario.nombre, Usuario.institucion_id).where(
                Usuario.activo,
                Usuario.rol.in_([Rol.autoridad, Rol.analista]),
                Usuario.institucion_id.is_not(None),
            )
        )
    ).all()
    por_inst: dict[uuid.UUID, list] = {}
    for u in autoridades:
        por_inst.setdefault(u.institucion_id, []).append(u)
    emails: list[str] = []
    totales: dict[str, dict] = {}
    for inst, usuarios in por_inst.items():
        try:  # one institution failing never costs the others their report
            nuevos = []
            for u in usuarios:
                # one alert per (objeto_id, tipo): a per-day id makes a same-day re-run a no-op
                objeto_id = uuid.uuid5(u.id, hoy.isoformat())
                if not await session.scalar(
                    select(Alerta.id).where(
                        Alerta.objeto_id == objeto_id, Alerta.tipo == TipoAlerta.reporte_urgente
                    )
                ):
                    nuevos.append((u, objeto_id))
            if not nuevos:
                continue
            lista = await _lista(session, inst)
            parte = await _parte(session, inst, lista, hoy)
            tablero = await _tablero(session, inst, hoy)
            cuerpo, extra = _cuerpos(lista, hoy, parte, tablero)
            if settings.reporte_urgente_pdf and ("html" in extra or tablero is not None):
                try:  # without its attachment the report still goes out
                    extra["pdf"] = await _pdf(session, inst, lista, hoy, parte, tablero)
                except Exception:
                    log.exception("reporte urgente: la institución %s quedó sin PDF", inst)
            if "pdf" not in extra:  # the text must not promise an attachment that is not there
                cuerpo, extra = _cuerpos(lista, hoy, parte, tablero, adjunto=False)
            for u, objeto_id in nuevos:
                session.add(
                    Alerta(
                        tipo=TipoAlerta.reporte_urgente,
                        nivel=NivelAlerta.info,
                        objeto_tipo="usuario",
                        objeto_id=objeto_id,
                        destinatarios=[
                            {
                                "usuario_id": str(u.id),
                                "email": u.email,
                                "nombre": u.nombre,
                                "texto": cuerpo,
                                **extra,
                            }
                        ],
                    )  # fmt: skip
                )
            await session.commit()
            emails += [u.email for u, _ in nuevos]
            totales[str(inst)] = {
                "items": len(lista["items"]),
                "observacion": len(lista["observacion"]),
            }
        except Exception:
            await session.rollback()
            log.exception("reporte urgente: la institución %s quedó sin reporte", inst)
    if emails:
        audit_bulk(
            session, "reporte_urgente",
            {"fecha": hoy.isoformat(), "destinatarios": emails, "totales": totales,
             "whatsapp": False},
            accion="reporte_urgente",
        )  # fmt: skip
        await session.commit()
    return len(emails)


async def _instituciones_con_autoridad(session: AsyncSession) -> list[uuid.UUID]:
    return list(
        await session.scalars(
            select(Usuario.institucion_id)
            .where(
                Usuario.activo, Usuario.rol == Rol.autoridad, Usuario.institucion_id.is_not(None)
            )
            .distinct()
        )
    )


async def enviar_whatsapp(session: AsyncSession) -> bool:
    """To the group only when a single institution has authorities (rule 8: no mixing)."""
    instituciones = await _instituciones_con_autoridad(session)
    if len(instituciones) != 1:
        return False
    hoy = hoy_la_paz()
    # At most once a day, also when the outcome is unknown (review of 12/11): an authority added
    # later, a late answer of Evolution or a worker that died mid-send never cause a second post.
    if await _ya(session, "reporte_whatsapp", hoy) or await _ya(session, _WA_INCIERTO, hoy):
        return False
    if await _cuantas(session, _WA_INTENTO, hoy) > await _cuantas(session, _WA_FALLO, hoy):
        # an attempt nobody closed: the run died between sending and writing the outcome down
        log.error("reporte urgente: un envío al grupo quedó sin confirmar; no se reintenta")
        await _traza(session, _WA_INCIERTO, hoy, False)
        return False
    if not whatsapp.configurado():
        # A group id without Evolution: nothing to try. Written down once a day, not an attempt
        # and a failure on every tick (second review pass).
        if not await _ya(session, _WA_SIN_CONFIG, hoy):
            log.warning("reporte urgente: hay grupo de WhatsApp pero Evolution no está configurado")
            await _traza(session, _WA_SIN_CONFIG, hoy, False)
        return False
    lista = await _lista(session, instituciones[0])
    texto_ = _whatsapp(
        lista,
        hoy,
        await _parte(session, instituciones[0], lista, hoy),
        await _tablero(session, instituciones[0], hoy),
    )
    await _traza(session, _WA_INTENTO, hoy, False)  # on record BEFORE the message leaves
    estado = await reporte_grupo.enviar_estado(session, texto_)
    if estado == "incierto":
        log.error("reporte urgente: el envío al grupo quedó sin confirmar; no se reintenta")
    await _traza(session, _WA_ESTADO[estado], hoy, estado == "enviado")
    return estado == "enviado"  # a clear failure ("fallo") is retried by the next tick


# auditoria.accion holds 20 characters
_WA_INTENTO, _WA_FALLO, _WA_INCIERTO = (
    "reporte_wa_intento",
    "reporte_wa_fallo",
    "reporte_wa_incierto",
)
_WA_ESTADO = {"enviado": "reporte_whatsapp", "fallo": _WA_FALLO, "incierto": _WA_INCIERTO}
_WA_SIN_CONFIG = "reporte_wa_sinconfig"


async def _traza(session: AsyncSession, accion: str, hoy: date, enviado: bool) -> None:
    audit_bulk(
        session, "reporte_urgente", {"fecha": hoy.isoformat(), "whatsapp": enviado}, accion=accion
    )
    await session.commit()


async def _cuantas(session: AsyncSession, accion: str, hoy: date) -> int:
    inicio = datetime.combine(hoy, time.min, LA_PAZ)
    return await session.scalar(
        select(func.count())
        .select_from(Auditoria)
        .where(Auditoria.accion == accion, Auditoria.fecha >= inicio)
    )


def _redis() -> Redis:
    return Redis.from_url(settings.redis_url, socket_connect_timeout=2)


def _clave_recomendador() -> str:
    return f"sigc:recomendador:corrida:{hoy_la_paz().isoformat()}"


async def marcar_recomendador(estado: str) -> None:
    """The recommender's daily run says "running" / "done" so the report can wait for it (B4-25).
    Never raises: the marker must not break the run it describes."""
    r = _redis()
    try:
        await r.set(_clave_recomendador(), estado, ex=6 * 3600)
    except Exception:
        log.warning("recomendador: no se pudo marcar la corrida como %s", estado)
    finally:
        await r.aclose()


async def _esperar_recomendador(ahora_: datetime) -> bool:
    """True until today's recommender run says "done", or the wait runs out. No marker yet means
    it has not started (a late queue), not that it finished (review of 12/11)."""
    if not settings.recomendador_activo:
        return False
    limite = datetime.combine(ahora_.date(), time(settings.reporte_urgente_hora), LA_PAZ)
    limite += timedelta(minutes=settings.reporte_espera_recomendador_min)
    r = _redis()
    try:
        listo = await r.get(_clave_recomendador()) in ("done", b"done")
    except Exception:  # no Redis: never hold the report back for a marker we cannot read
        return False
    finally:
        await r.aclose()
    if listo:
        return False
    if ahora_ >= limite:
        log.warning("reporte urgente: el recomendador no terminó a tiempo; sale con lo que hay")
        return False
    return True


_LOCK = "sigc:reporte:lock"


_LOCK_TTL = 300  # renewed every minute while the run lives; a dead run frees it in 5 minutes


async def _tomar_lock() -> str | None:
    """One run at a time (the 07:00 job and the catch-up ticks must not overlap): the owner's
    token, or None when another run holds it. Without Redis it runs anyway: the per-day alert
    and the group traces already make a re-run harmless."""
    ficha = uuid.uuid4().hex
    r = _redis()
    try:
        return ficha if await r.set(_LOCK, ficha, nx=True, ex=_LOCK_TTL) else None
    except Exception:
        return ficha
    finally:
        await r.aclose()


async def _es_mio(r: Redis, ficha: str) -> bool:
    return await r.get(_LOCK) in (ficha, ficha.encode())


async def _renovar_lock(ficha: str) -> None:
    r = _redis()
    try:
        if await _es_mio(r, ficha):
            await r.expire(_LOCK, _LOCK_TTL)
    except Exception:  # noqa: S110  (the lock is a courtesy, never a reason to fail the report)
        pass
    finally:
        await r.aclose()


async def _latir(ficha: str) -> None:
    """Keeps the lock alive for as long as the run takes (PDFs and mail can be slow)."""
    while True:
        await asyncio.sleep(_LOCK_TTL / 5)
        await _renovar_lock(ficha)


async def _soltar_lock(ficha: str) -> None:
    """Deletes the lock only if it is still this run's: after an expiry it may be another's."""
    r = _redis()
    try:
        # shortcut: get-then-delete is not atomic; with the heartbeat the lock only changes hands
        # after a dead run. A Lua compare-and-delete if runs ever overlap for real.
        if await _es_mio(r, ficha):
            await r.delete(_LOCK)
    except Exception:  # noqa: S110  (it expires by itself)
        pass
    finally:
        await r.aclose()


async def _autoridades_sin_reporte(session: AsyncSession, hoy: date) -> int:
    ids = list(
        await session.scalars(
            select(Usuario.id).where(
                Usuario.activo, Usuario.rol == Rol.autoridad, Usuario.institucion_id.is_not(None)
            )
        )
    )
    con = set(
        await session.scalars(
            select(Alerta.objeto_id).where(
                Alerta.tipo == TipoAlerta.reporte_urgente,
                Alerta.objeto_id.in_([uuid.uuid5(i, hoy.isoformat()) for i in ids]),
            )
        )
    )
    return sum(uuid.uuid5(i, hoy.isoformat()) not in con for i in ids)


async def resumen_envio(session: AsyncSession, hoy: date) -> dict:
    """Today's report by authority, for the Integraciones row: how many got it, when the last
    one went out and how many did not (refused, or dropped after the retry hour)."""
    ids = list(
        await session.scalars(
            select(Usuario.id).where(
                Usuario.activo, Usuario.rol == Rol.autoridad, Usuario.institucion_id.is_not(None)
            )
        )
    )
    alertas = list(
        await session.scalars(
            select(Alerta).where(
                Alerta.tipo == TipoAlerta.reporte_urgente,
                Alerta.objeto_id.in_([uuid.uuid5(i, hoy.isoformat()) for i in ids]),
            )
        )
    )
    fallidas = [a for a in alertas if a.destinatarios[0].get("no_enviado")]
    enviadas = [a.enviada_at for a in alertas if a.enviada_at and a not in fallidas]
    return {
        "total": len(ids), "enviadas": len(enviadas), "fallidas": len(fallidas),
        "ultima": max(enviadas, default=None),
    }  # fmt: skip


async def _registrar_estado(session: AsyncSession, ahora_: datetime) -> None:
    """Integraciones row «Reporte diario»: red while an authority has no report today or the
    group copy did not go out for sure. It promises a retry only while there is one left."""
    hoy = ahora_.date()
    partes = []
    if faltan := await _autoridades_sin_reporte(session, hoy):
        sigue = ahora_.hour < settings.reporte_reintento_hasta_hora
        partes.append(
            f"El reporte diario no salió hoy para {faltan} autoridad(es); "
            + ("se reintenta" if sigue else "ya no se reintenta hoy")
        )
    if fallidas := (await resumen_envio(session, hoy))["fallidas"]:
        partes.append(f"El correo del reporte no llegó a {fallidas} autoridad(es)")
    if await _ya(session, _WA_INCIERTO, hoy):
        partes.append(
            "El envío al grupo de WhatsApp quedó sin confirmar; no se reintenta para no "
            "publicarlo dos veces"
        )
    elif await _ya(session, "reporte_wa_omitido", hoy):
        partes.append(_OMITIDO)
    error = ". ".join(partes) or None
    await asyncio.to_thread(salud.registrar, "reporte_diario", not partes, 0, error)


_OMITIDO = "La copia del reporte al grupo de WhatsApp no salió; se dejó de reintentar al mediodía"


async def correr(session: AsyncSession, ahora_: datetime | None = None) -> None:
    """The daily job: arm the reports, post to the group once, then mail whatever is pending.

    Idempotent (one alert per authority per day, one group post per day), so the 07:00 job and
    the catch-up ticks share it: whatever is missing gets done, nothing is done twice."""
    from app.services import notificaciones  # noqa: PLC0415

    ahora_ = (ahora_ or ahora()).astimezone(LA_PAZ)
    if await _esperar_recomendador(ahora_):
        log.info("reporte urgente: espera la corrida del recomendador")
        return  # the catch-up tick (every 15 min) comes back for it
    if (ficha := await _tomar_lock()) is None:
        log.info("reporte urgente: otra corrida está en curso")
        return
    latido = asyncio.create_task(_latir(ficha))
    try:
        try:
            await generar(session)
            if await reporte_grupo.hay_grupo(session):  # a failed post is retried by the next tick
                await enviar_whatsapp(session)
        except Exception:
            await session.rollback()
            log.exception("reporte urgente: falló generar/WhatsApp")
        await notificaciones.enviar_pendientes(session)
        await _registrar_estado(session, ahora_)
    finally:
        latido.cancel()
        await _soltar_lock(ficha)


async def _ya(session: AsyncSession, accion: str, hoy: date) -> bool:
    ultimo = (
        await session.scalars(
            select(Auditoria.fecha)
            .where(Auditoria.accion == accion)
            .order_by(Auditoria.fecha.desc())
            .limit(1)
        )  # fmt: skip
    ).first()
    return bool(ultimo and ultimo.astimezone(LA_PAZ).date() == hoy)


async def _abandonar_grupo(session: AsyncSession, hoy: date) -> None:
    """Noon: the group copy that never went out is dropped, leaving a trace (log, auditoria and
    the Integraciones row) once."""
    if (
        not await reporte_grupo.hay_grupo(session)
        or len(await _instituciones_con_autoridad(session)) != 1
    ):
        return
    for accion in ("reporte_whatsapp", "reporte_wa_omitido", _WA_INCIERTO):
        if await _ya(session, accion, hoy):  # it went out, or its trace is already there
            return
    log.error("reporte urgente: %s", _OMITIDO)
    await _traza(session, "reporte_wa_omitido", hoy, False)


async def reintento(session: AsyncSession, ahora_: datetime | None = None) -> None:
    """Every 15 min from the report hour until noon (La Paz): the catch-up for a restart at 07:00,
    a failed build or a failed group post. After noon it only leaves the give-up trace."""
    ahora_ = (ahora_ or ahora()).astimezone(LA_PAZ)
    if ahora_.hour < settings.reporte_urgente_hora:
        return
    if ahora_.hour >= settings.reporte_reintento_hasta_hora:
        await _abandonar_grupo(session, ahora_.date())
        await _registrar_estado(session, ahora_)  # what did not go out, with no retry promised
        return
    await correr(session, ahora_)
