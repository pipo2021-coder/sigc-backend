"""WhatsApp through the Evolution API (messages and groups); errors never echo the number."""

import base64

import httpx

from app.core.config import settings
from app.services.salud import medir


class WhatsAppError(Exception):
    pass


class WhatsAppIncierto(WhatsAppError):
    """The request left and no clear answer came back (timeout, connection cut, 5xx): the
    message may have been delivered. Whoever must not send twice treats it apart."""


def configurado() -> bool:
    return bool(
        settings.evolution_api_url
        and settings.evolution_instance_name
        and settings.evolution_api_key
    )


class WhatsApp:
    def __init__(self, transport: httpx.AsyncBaseTransport | None = None):
        self._transport = transport  # tests inject httpx.MockTransport

    async def _llamar(self, metodo: str, ruta: str, **kw) -> httpx.Response:
        if not configurado():
            raise WhatsAppError("WhatsApp no configurado")
        base = settings.evolution_api_url.rstrip("/")
        url = f"{base}/{ruta}/{settings.evolution_instance_name}"
        async with medir("whatsapp"):
            try:
                async with httpx.AsyncClient(timeout=20, transport=self._transport) as client:
                    r = await client.request(
                        metodo, url, headers={"apikey": settings.evolution_api_key}, **kw
                    )
            except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as e:
                raise WhatsAppError(f"Error de red: {type(e).__name__}") from None  # never left
            except httpx.HTTPError as e:
                raise WhatsAppIncierto(f"Error de red: {type(e).__name__}") from None
            if r.status_code >= 500:  # Evolution may have queued it before failing
                raise WhatsAppIncierto(f"Evolution respondió {r.status_code}")
            if not r.is_success:
                raise WhatsAppError(f"Evolution respondió {r.status_code}")
        return r

    async def enviar(self, numero: str, texto: str) -> None:
        await self._llamar("POST", "message/sendText", json={"number": numero, "text": texto})

    async def crear_grupo(self, nombre: str, participantes: list[str]) -> str:
        """Creates the group and returns its JID (…@g.us)."""
        r = await self._llamar(
            "POST", "group/create", json={"subject": nombre, "participants": participantes}
        )
        jid = r.json().get("id") if isinstance(r.json(), dict) else None
        if not jid:
            raise WhatsAppError("Evolution no devolvió el id del grupo")
        return jid

    async def poner_foto(self, jid: str, png: bytes) -> None:
        await self._llamar(
            "POST",
            "group/updateGroupPicture",
            params={"groupJid": jid},
            json={"image": base64.b64encode(png).decode()},
        )

    async def listar_grupos(self) -> dict[str, str]:
        """JID -> group name."""
        r = await self._llamar("GET", "group/fetchAllGroups", params={"getParticipants": "false"})
        return {g["id"]: g.get("subject", "") for g in r.json()}
