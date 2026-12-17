from sqlalchemy import func, select

from app.core.db import SessionLocal
from app.integrations.staging import upsert_staging
from app.models import StagingCodiceDocumento


def _records(n, **extra):
    return [{"id": i, "asunto": f"doc {i}", **extra} for i in range(n)]


async def test_upsert_inserts_updates_and_skips_unchanged():
    async with SessionLocal() as s:
        assert (await upsert_staging(s, StagingCodiceDocumento, "t_upsert", _records(3)))[
            "nuevos"
        ] == 3
        again = await upsert_staging(s, StagingCodiceDocumento, "t_upsert", _records(3))
        assert again["actualizados"] == 0 and again["nuevos"] == 0
        edited = _records(3)
        edited[1]["asunto"] = "cambiado"
        res = await upsert_staging(s, StagingCodiceDocumento, "t_upsert", edited)
        assert res["actualizados"] == 1 and res["nuevos"] == 0
        await s.rollback()


async def test_edit_clears_evaluation():
    async with SessionLocal() as s:
        await upsert_staging(s, StagingCodiceDocumento, "t_eval", _records(2))
        await s.execute(
            StagingCodiceDocumento.__table__.update()
            .where(StagingCodiceDocumento.archivo == "t_eval")
            .values(evaluacion={"relevante": True})
        )
        edited = _records(2)
        edited[0]["asunto"] = "cambiado"
        await upsert_staging(s, StagingCodiceDocumento, "t_eval", edited)
        rows = {
            r.id_fuente: r.evaluacion
            for r in (
                await s.execute(
                    select(StagingCodiceDocumento).where(StagingCodiceDocumento.archivo == "t_eval")
                )
            ).scalars()
        }
        assert rows["0"] is None
        # SQL NULL, not the JSON value null: the detector filters on `evaluacion IS NULL`.
        n = await s.scalar(
            select(func.count()).where(
                StagingCodiceDocumento.archivo == "t_eval",
                StagingCodiceDocumento.evaluacion.is_(None),
            )
        )
        assert n == 1
        assert rows["1"] == {"relevante": True}
        await s.rollback()
