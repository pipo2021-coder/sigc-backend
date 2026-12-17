from datetime import timedelta

from sqlalchemy import select

from app.core.context import user_id_var
from app.core.dates import ahora
from app.core.db import SessionLocal
from app.models import Auditoria
from app.services import conocimiento as svc


async def _guardar(session, tipo, nombre, **kw):
    kw.setdefault("resumen", "r")
    kw.setdefault("datos", {"a": 1})
    kw.setdefault("fuentes", [])
    kw.setdefault("confianza", 0.8)
    kw.setdefault("pais", "BO")
    kw.setdefault("departamento", None)
    kw.setdefault("alias", [])
    return await svc.guardar_investigacion(session, tipo, nombre, **kw)


async def test_lookup_by_alias_and_accents():
    async with SessionLocal() as s:
        c = await _guardar(s, "organizacion", "Central Obrera Boliviana", alias=["COB"])
        await s.commit()
        assert svc.clave("  Central   OBRERA Bolívar ") == "central obrera bolivar"
        assert (await svc.buscar(s, "organizacion", "CENTRAL obrera bolíviana")).id == c.id
        assert (await svc.buscar(s, "organizacion", "cob")).id == c.id
        assert await svc.buscar(s, "norma", "cob") is None


async def test_expiry_depends_on_type():
    async with SessionLocal() as s:
        for tipo, dias in [("organizacion", 180), ("persona", 90), ("norma", 365)]:
            c = await _guardar(s, tipo, "Exp " + tipo)
            assert c.estado == "investigado"
            assert abs((c.vence_at - c.investigado_at) - timedelta(days=dias)) < timedelta(
                seconds=5
            )
            assert svc.vigente(c)
        c.vence_at = ahora() - timedelta(days=1)
        assert not svc.vigente(c)


async def test_reinvestigation_keeps_corrected_fields(make_user):
    user = await make_user()
    async with SessionLocal() as s:
        c = await _guardar(s, "organizacion", "Org Corr", datos={"sede": "La Paz", "x": 1})
        await s.commit()
        await svc.corregir(s, c.id, {"resumen": "humano", "sede": "El Alto"}, user)
        await s.commit()
        c2 = await _guardar(
            s, "organizacion", "Org Corr", resumen="ia", datos={"sede": "Oruro", "x": 2}
        )
        await s.commit()
        assert c2.id == c.id
        assert c2.resumen == "humano"
        assert c2.datos == {"sede": "El Alto", "x": 2}
        assert set(c2.campos_corregidos) == {"resumen", "sede"}


async def test_fully_corrected_is_vigente_even_if_expired(make_user):
    user = await make_user()
    async with SessionLocal() as s:
        c = await _guardar(s, "persona", "Pers Full", datos={"cargo": "x"})
        c.vence_at = ahora() - timedelta(days=1)
        await svc.corregir(s, c.id, {"cargo": "y"}, user)
        assert svc.vigente(c)


async def test_pending_counts_attempts():
    async with SessionLocal() as s:
        c = await svc.marcar(s, "sistema", "SIMAT X", "pendiente")
        c = await svc.marcar(s, "sistema", "SIMAT X", "sin_resultado")
        await s.commit()
        assert (c.intentos, c.estado) == (2, "sin_resultado")
        assert not svc.vigente(c)


async def test_correction_is_audited(make_user):
    user = await make_user()
    async with SessionLocal() as s:
        c = await _guardar(s, "norma", "Ley Aud", datos={"n": "1"})
        await s.commit()
        await svc.corregir(s, c.id, {"n": "2"}, user)
        await s.commit()
        cid = str(c.id)
        assert c.calidad.value == "validado"
        rows = (
            await s.scalars(
                select(Auditoria).where(
                    Auditoria.objeto_id == cid, Auditoria.accion == "actualizar"
                )
            )
        ).all()
        assert rows and rows[-1].usuario_id == user.id
        assert rows[-1].despues["campos_corregidos"] == ["n"]
        assert user_id_var.get() is None
