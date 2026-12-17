import csv
from pathlib import Path

from sqlalchemy import select

from app.core.config import settings
from app.core.db import SessionLocal
from app.models.grupo_whatsapp import GrupoWhatsapp, leer_catalogo_grupos

VICES = ["VPISyA", "VMACCDFyB", "VDAyA", "VSHASByR", "VCLIyDUC"]


def test_catalogo_tiene_20_grupos_y_claves_unicas():
    filas = leer_catalogo_grupos()
    claves = [f["clave"] for f in filas]
    assert len(filas) == 21
    assert len(set(claves)) == 21
    assert {"admin", "analistas", "autoridades", "ent:EMAPA"} <= set(claves)
    assert {f"vm:{v}" for v in VICES} <= set(claves)
    with (Path(settings.catalogs_dir) / "tuicion.csv").open(encoding="utf-8") as f:
        desc = {f"ent:{r['sigla']}" for r in csv.DictReader(f) if r["tipo"] == "desconcentrada"}
    assert len(desc) == 12
    assert desc <= set(claves)


async def test_migracion_crea_tabla_y_siembra_catalogo():
    async with SessionLocal() as s:
        grupos = (await s.scalars(select(GrupoWhatsapp))).all()
    assert len(grupos) == 21
    # autoridades puede traer el JID del env; el resto nace sin JID
    assert all(g.jid is None for g in grupos if g.clave != "autoridades")
    assert all(g.activo for g in grupos)
