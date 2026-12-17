"""Creates the WhatsApp groups of data/catalogs/grupos_whatsapp.csv through Evolution.

Usage: make grupos-whatsapp ARGS="--participante NÚMERO [--dry-run]".
Idempotent: groups that already have a JID are skipped. The number is only used as the
initial participant; it is never stored or logged.
"""

import argparse
import asyncio
import logging

from sqlalchemy import select

from app.core.db import SessionLocal, engine
from app.core.logging import setup_logging
from app.integrations.whatsapp import WhatsApp, WhatsAppError
from app.models import Entidad
from app.models.grupo_whatsapp import GrupoWhatsapp
from app.services.foto_grupo import foto_grupo

log = logging.getLogger("sigc.scripts.grupos_whatsapp")

_TIPO_FOTO = {"admin": "admin", "autoridades": "autoridades", "viceministerio": "vm"}


def _sigla(g: GrupoWhatsapp) -> str:
    return g.clave.split(":", 1)[1] if ":" in g.clave else g.tipo.upper()


async def crear_grupos(
    session, whatsapp: WhatsApp, participante: str, dry_run: bool, pausa: float = 3
) -> dict[str, int]:
    res = {"creados": 0, "omitidos": 0, "fallidos": 0}
    # a group created by an interrupted run exists in Evolution but has no JID here
    existentes = {} if dry_run else {n: j for j, n in (await whatsapp.listar_grupos()).items()}
    siglas = set((await session.scalars(select(Entidad.sigla))).all())
    grupos = (await session.scalars(select(GrupoWhatsapp).order_by(GrupoWhatsapp.clave))).all()
    for g in grupos:
        if g.jid:
            res["omitidos"] += 1
            continue
        if g.clave.startswith("ent:") and _sigla(g) not in siglas:
            log.warning("grupo %s: ninguna entidad con esa sigla, rutea al viceministerio", g.clave)
        if dry_run:
            print(f"[dry-run] {g.clave}: {g.nombre}")
            res["creados"] += 1
            continue
        if g.nombre in existentes:
            g.jid = existentes[g.nombre]
            await session.commit()
            res["omitidos"] += 1
            continue
        try:
            g.jid = await whatsapp.crear_grupo(g.nombre, [participante])
        except WhatsAppError as e:
            log.warning("grupo %s no creado: %s", g.clave, e)
            res["fallidos"] += 1
            continue
        await session.commit()  # the JID is kept even if the picture fails
        res["creados"] += 1
        try:
            await whatsapp.poner_foto(g.jid, foto_grupo(_sigla(g), _TIPO_FOTO.get(g.tipo, "ent")))
        except WhatsAppError as e:
            log.warning("grupo %s: foto no subida: %s", g.clave, e)
        await asyncio.sleep(pausa)
    return res


async def main() -> None:
    setup_logging()
    p = argparse.ArgumentParser()
    p.add_argument("--participante", required=True, help="número con código de país")
    p.add_argument("--dry-run", action="store_true")
    a = p.parse_args()
    try:
        async with SessionLocal() as session:
            print(await crear_grupos(session, WhatsApp(), a.participante, a.dry_run))
            await session.commit()
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
