import uuid

from sqlalchemy import select

from app.core.db import SessionLocal
from app.models import Propuesta
from app.models.propuesta import EstadoPropuesta
from app.services.reproponer import no_retirada, retirar


def _p(estado, version="prompt_v2", motivo=None):
    return Propuesta(
        agente="classifier", objeto_tipo="clasificacion_caso", version_prompt=version,
        objeto_id=uuid.uuid4(), contenido={}, estado=estado, motivo=motivo,
    )  # fmt: skip


async def test_retirar_v2_solo_toca_lo_no_revisado():
    async with SessionLocal() as s:
        pend, rev = _p(EstadoPropuesta.pendiente), _p(EstadoPropuesta.requiere_revision)
        apro = _p(EstadoPropuesta.aprobada)
        s.add_all([pend, rev, apro])
        await s.commit()
        assert await retirar(s, "prompt_v2") >= 2
        for p, esperado in ((pend, "rechazada"), (rev, "rechazada"), (apro, "aprobada")):
            await s.refresh(p)
            assert p.estado.value == esperado
        assert pend.motivo == "Reemplazada por prompt_v3"


async def test_retiradas_de_cualquier_version_no_son_respuestas_humanas():
    async with SessionLocal() as s:
        vieja = _p(EstadoPropuesta.rechazada, motivo="Reemplazada por prompt_v2")
        nueva = _p(EstadoPropuesta.rechazada, motivo="Reemplazada por prompt_v3")
        humana = _p(EstadoPropuesta.rechazada, motivo="No es un pliego")
        sin = _p(EstadoPropuesta.pendiente)
        s.add_all([vieja, nueva, humana, sin])
        await s.commit()
        ids = {p.id for p in (vieja, nueva, humana, sin)}
        quedan = set(
            await s.scalars(select(Propuesta.id).where(Propuesta.id.in_(ids), no_retirada()))
        )
        assert quedan == {humana.id, sin.id}
