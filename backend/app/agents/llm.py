"""The one LLM client every agent uses (SPEC: LiteLLM gateway). Agents never call a provider.

It asks for a JSON object, validates it with Pydantic and, if it does not validate, asks once more
showing the errors (project rule).
"""

import logging
import re
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ValidationError

from app.core.config import settings
from app.core.permissions import puede
from app.services.salud import medir

log = logging.getLogger("sigc.agents.llm")
# Basic web search variant: no code-execution dependency (verified live with sonnet-5-5).
BUSQUEDA_WEB = "web_search_20250305"

# Bolivian phones with optional +591 / (591) prefix and loose separators: mobiles (6x/7x, e.g.
# "7 123 4567"), landlines (area digit 2-5, e.g. "2-2123456"), and e-mail addresses. Dates such as
# 2026-03-01 do not match: a landline needs 6-7 contiguous digits after its area digit.
# A grouped number is kept as an amount only after a currency marker ("Bs 7.500.000") or with 3+
# groups after the first ("1.250.000.000"): "71.234.567" or "2 245 678" are phones.
_CONTACTO = re.compile(
    r"(?P<monto>(?i:bs\.?|\$us|\$|usd)\s?\d{1,3}(?:[ .,]\d{3}){2,}(?!\d)"
    r"|(?<!\d)\d{1,3}(?:[ .,]\d{3}){3,}(?!\d))"
    r"|(?<!\d)(?:\(?\+?(?:00)?591\)?[\s.-]?)?(?:[67](?:[\s.-]?\d){6,7}|[2-5][\s.-]?\d{6,7}"
    r"|[2-5][ .]\d{3}[ .]\d{3})(?!\d)"
    r"|[\w.+-]+@[\w-]+\.[\w.]+"
)


def extraer_telefonos(texto: str) -> list[str]:
    """Phones in `texto`, in order and once each, for the case contact (analyst-only, rule 3)."""
    vistos: list[str] = []
    for m in _CONTACTO.finditer(texto):
        t = m.group(0)
        if not m["monto"] and "@" not in t and t not in vistos:
            vistos.append(t)
    return vistos


# For texts read by people without `ver_contactos` (B2-01), one pass, first match wins:
# - amounts survive: a currency before ("Bs 2500000", "Bs. 3.500.000") or after ("1500000 Bs.",
#   "2500000 bolivianos", "2.500.000 de bolivianos", "7500000 USD"), even when phone-shaped;
# - a CI is blanked only when labelled ("CI", "C.I.:", "cédula", "carnet", optional "Nº") or with a
#   complement/department ("4567890-1B", "4567890 LP"), the suffix with it; bare numbers (HR, NUR,
#   INE codes, people, hectares) stay (Álvaro's ruling via the coordinator, 11/11/2026);
# - then _CONTACTO's phones and e-mails.
_DEPTO = r"(?:LP|CB|SC|OR|PT|CH|TJ|BE|PD)\b"
_CONTACTO_CI = re.compile(
    r"(?P<importe>(?i:bs\.?|\$us|\$|usd)\s?(?:\d{1,3}(?:[ .,]\d{3})+|\d{4,})(?!\d)"
    r"|(?<![\w-])(?:\d{1,3}(?:[ .,]\d{3})+|\d{4,})"
    r"\s?(?i:(?:de\s+)?(?:bolivianos|d[oó]lares)\b|bs\b\.?|usd\b|\$us))"
    r"|(?P<rotulo>(?i:\b(?:c\.?\s?i\.?|c[eé]dula(?:\s+de\s+identidad)?|carnet(?:\s+de\s+identidad)?)"
    r"\s*(?:n[°º.o]*\s*)?[:#]?\s*))\d{5,10}(?:-\d[A-Z])?(?:\s?" + _DEPTO + r")?(?!\d)"
    r"|(?<![\w-])\d{5,10}(?:-\d[A-Z](?:\s?" + _DEPTO + r")?|\s?" + _DEPTO + r")"
    r"|" + _CONTACTO.pattern
)


def _tapar(m: re.Match, marca: str) -> str:
    if m["importe"] or m["monto"]:
        return m.group(0)
    return (m["rotulo"] or "") + marca


def quitar_contactos(texto: str, marca: str = "[contacto omitido]", *, ci: bool = False) -> str:
    """Blanks phones and e-mails (SIMAT sync and mapping); `ci=True`, for anything people without
    `ver_contactos` read (notices, API views, the TV room), also keeps amounts and blanks labelled
    CIs. Agents get the full text instead (Álvaro, 2026-10-30)."""
    if ci:
        return _CONTACTO_CI.sub(lambda m: _tapar(m, marca), texto)
    return _CONTACTO.sub(lambda m: m["monto"] or marca, texto)


_CARNET = re.compile(r"\d{6,}")
_CARNET_SEP = re.compile(r"(?<!\d)\d{1,3}(?:[. ]\d{3})+(?!\d)")


def sin_contactos(valor, carnet: bool = False):
    """Blanks phones and e-mails in every nested text (keys kept); ID numbers too when `carnet`.
    For stored research cards (rule 3), shared by the investigador and the API that shows them."""
    if isinstance(valor, str):
        valor = quitar_contactos(valor)
        if carnet:
            valor = _CARNET.sub("[dato omitido]", valor)
            # 6-digit threshold as the investigador's filter: "2.500" or "1 200" stay
            valor = _CARNET_SEP.sub(
                lambda m: "[dato omitido]" if sum(c.isdigit() for c in m[0]) >= 6 else m[0], valor
            )
        return valor
    if isinstance(valor, list):
        return [sin_contactos(v, carnet) for v in valor]
    if isinstance(valor, dict):
        return {k: sin_contactos(v, carnet) for k, v in valor.items()}
    return valor


# Payload keys holding a case's free text (or lists of it): what rule 3 blanks on the way out.
TEXTOS_LIBRES = frozenset({
    "titulo", "texto", "descripcion", "detalle", "situacion", "fuente", "cita", "motivo",
    "motivo_manual", "problema", "lugar", "tramo", "sinopsis", "resumen", "cuerpo", "respuesta",
    "respondido", "pedido", "justificacion", "puntos", "que_piden", "que_hacemos", "que_viene",
    "frase", "ayer", "accion", "por_que", "porque", "jugada", "opciones", "datos", "lecciones",
    "recomienda",
})  # fmt: skip


def quitar_contactos_de(valor, libre: bool = False):
    """Rule 3 on an API payload: a copy with quitar_contactos (CI included) on every string under a
    TEXTOS_LIBRES key, at any depth; ids, codes and dates elsewhere are left alone."""
    if isinstance(valor, dict):
        return {k: quitar_contactos_de(v, k in TEXTOS_LIBRES) for k, v in valor.items()}
    if isinstance(valor, list):
        return [quitar_contactos_de(v, libre) for v in valor]
    return quitar_contactos(valor, ci=True) if libre and isinstance(valor, str) else valor


def contactos_para(rol, datos):
    """The payload as `rol` may read it: whole for roles with `ver_contactos`, blanked otherwise."""
    return datos if puede(rol, "ver_contactos") else quitar_contactos_de(datos)


_CERCO = re.compile(r"^\s*```(?:json)?\s*(.*?)\s*```\s*$", re.S)


def parsear[T: BaseModel](texto: str, esquema: type[T], contexto: dict | None = None) -> T:
    """Validates a JSON answer; a whole-answer code fence is unwrapped first (live and batch).
    Raises ValidationError."""
    m = _CERCO.match(texto)
    return esquema.model_validate_json(m.group(1) if m else texto, context=contexto)


@dataclass
class Resultado[T: BaseModel]:
    datos: T | None
    intentos: int
    tokens: int
    error: str | None = None
    tokens_entrada: int = 0
    tokens_salida: int = 0
    busquedas: int = 0


async def completar_json[T: BaseModel](
    sistema: str,
    usuario: str | list[dict],  # a list: content parts, e.g. page images (agents/transcriptor)
    esquema: type[T],
    *,
    contexto: dict[str, Any] | None = None,
    modelo: str | None = None,
    agente: str | None = None,
    busqueda_web: bool = False,
    max_busquedas: int = 8,
    timeout_seconds: int | None = None,
    cache_hasta: str | None = None,
) -> Resultado[T]:
    """`contexto` reaches the schema validators (e.g. the closed catalogs to check against).

    `modelo` overrides settings.llm_model for this call only (model-comparison evals).
    `busqueda_web` adds Anthropic's hosted web search, capped at `max_busquedas` per call. Every
    call records its cost under `agente` (see services/gasto_ia).
    `cache_hasta`: a str `usuario` containing it is sent as two parts, the first (up to the marker)
    flagged for Anthropic prompt caching; the system prompt rides along in that cached prefix.
    """
    import litellm

    from app.services import gasto_ia

    modelo = modelo or settings.llm_model

    if cache_hasta and isinstance(usuario, str) and cache_hasta in usuario:
        antes, despues = usuario.split(cache_hasta, 1)
        usuario = [
            {"type": "text", "text": antes, "cache_control": {"type": "ephemeral"}},
            {"type": "text", "text": cache_hasta.lstrip() + despues},
        ]
    mensajes = [{"role": "system", "content": sistema}, {"role": "user", "content": usuario}]
    tokens, entrada, salida, busquedas, error = 0, 0, 0, 0, None
    # Not `web_search_options`: LiteLLM maps its size to a fixed max_uses (medium = 5), so the
    # cap would not be ours. The native tool carries `max_uses` through unchanged.
    for intento in (1, 2):
        # The cap is per document: a retry only gets the searches left.
        restantes = max_busquedas - busquedas
        herramientas = (
            {"tools": [{"type": BUSQUEDA_WEB, "name": "web_search", "max_uses": restantes}]}
            if busqueda_web and restantes > 0
            else {}
        )
        async with medir(f"modelo_ia:{modelo}"):  # one row of Integraciones per model
            resp = await litellm.acompletion(
                model=modelo,
                messages=mensajes,
                response_format={"type": "json_object"},
                # Only OpenAI gets this key; other providers read their own from the environment.
                api_key=settings.openai_api_key if modelo.startswith("openai/") else None,
                timeout=timeout_seconds or settings.llm_timeout_seconds,
                num_retries=3,  # network and rate-limit errors; a bad answer is the loop's job
                **herramientas,
            )
        usados = getattr(resp, "usage", None)
        herr = getattr(usados, "server_tool_use", None)
        e_, s_ = (
            getattr(usados, "prompt_tokens", 0) or 0,
            getattr(usados, "completion_tokens", 0) or 0,
        )
        cw_ = getattr(usados, "cache_creation_input_tokens", 0) or 0
        cr_ = getattr(usados, "cache_read_input_tokens", 0) or 0
        b_ = getattr(herr, "web_search_requests", 0) or 0
        tokens += getattr(usados, "total_tokens", 0) or 0
        entrada, salida, busquedas = entrada + e_, salida + s_, busquedas + b_
        try:  # spend is recorded per request: a retry costs too, and metering never breaks a call
            await gasto_ia.registrar(agente or "desconocido", modelo, e_, s_, b_, cw_, cr_)
        except Exception as e:
            log.warning("could not record AI spend: %s", e)
        log.info(
            "llm",
            extra={"modelo": modelo, "tokens": tokens, "intento": intento},
        )
        texto = resp.choices[0].message.content or ""
        try:
            return Resultado(
                parsear(texto, esquema, contexto), intento, tokens, None, entrada, salida, busquedas
            )
        except ValidationError as e:
            error = str(e)
            mensajes += [
                {"role": "assistant", "content": texto},
                {
                    "role": "user",
                    "content": "Tu respuesta no cumple el esquema:\n"
                    f"{error}\nDevuelve solo el objeto JSON corregido.",
                },
            ]
    return Resultado(None, 2, tokens, error, entrada, salida, busquedas)


def _permanentes() -> tuple[type[BaseException], ...]:
    """Provider rejections that repeat for the same input (bad request, prompt too long)."""
    try:
        from litellm.exceptions import BadRequestError, ContextWindowExceededError
    except ImportError:
        return ()
    return (BadRequestError, ContextWindowExceededError)


PERMANENTES = _permanentes()
