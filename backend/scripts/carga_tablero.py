"""Load test for the dashboard (SPRINTS: sprint 4): 10,000 synthetic cases in a separate database.

Uso: make carga-tablero. Drops and recreates `<db>_carga`; never touches the development data.
"""

import asyncio
import os
import random
import statistics
import time
import uuid
from datetime import date, datetime, timedelta
from pathlib import Path

# Point at the throwaway database before the app reads its settings.
_base = os.environ.get("DATABASE_URL", "postgresql+asyncpg://sigc:sigc@db:5432/sigc").rsplit("/", 1)
os.environ["DATABASE_URL"] = f"{_base[0]}/{_base[1].removesuffix('_carga')}_carga"
os.environ["LOG_FILE"] = "/var/log/sigc/carga.log"

import asyncpg  # noqa: E402
from httpx import ASGITransport, AsyncClient  # noqa: E402
from sqlalchemy import insert, select, text  # noqa: E402

from alembic import command  # noqa: E402
from alembic.config import Config  # noqa: E402
from app.core.config import settings  # noqa: E402
from app.core.dates import LA_PAZ  # noqa: E402
from app.core.db import SessionLocal, engine  # noqa: E402
from app.core.security import hash_password  # noqa: E402
from app.main import app  # noqa: E402
from app.models import (  # noqa: E402
    Acuerdo,
    Alerta,
    Cargo,
    Caso,
    Compromiso,
    Demanda,
    Entidad,
    Escalamiento,
    Municipio,
    Palanca,
    Proyecto,
    Usuario,
)
from app.models.base import Alcance, Origen, Rol  # noqa: E402
from scripts.seed import seed_catalogos, seed_municipios  # noqa: E402

CASOS, DEMANDAS_POR_CASO, ACUERDOS, ENTIDADES = 10_000, 3, 3_000, 40
PROYECTOS, PALANCAS, ESCALAMIENTOS, DIAS_HISTORIAL = 6_000, 5_000, 200, 365
CLAVE = "carga-" + uuid.uuid4().hex
FASES = ["latente", "manifiesta", "confrontacion", "violencia", "crisis", None]
ESTADOS = ["en_atencion", "conflicto", "acuerdo", "vigilancia", "cerrado", "respondido"]


async def recrear() -> None:
    url = os.environ["DATABASE_URL"]
    nombre = url.rsplit("/", 1)[1]
    conn = await asyncpg.connect(url.replace("+asyncpg", "").rsplit("/", 1)[0] + "/postgres")
    await conn.execute(f'DROP DATABASE IF EXISTS "{nombre}" WITH (FORCE)')
    await conn.execute(f'CREATE DATABASE "{nombre}"')
    await conn.close()


async def poblar() -> str:
    rnd = random.Random(42)  # noqa: S311 (synthetic test data, not security)
    hoy = date.today()
    async with SessionLocal() as s:
        await seed_catalogos(s, Path(settings.catalogs_dir))
        await seed_municipios(s, Path(settings.catalogs_dir))
        institucion = Entidad(
            nombre="Institución de carga", nivel=Alcance.nacional, origen=Origen.manual
        )
        s.add(institucion)
        entidades = [
            Entidad(nombre=f"Entidad {i:02d}", nivel=Alcance.nacional, origen=Origen.manual)
            for i in range(ENTIDADES)
        ]
        s.add_all(entidades)
        await s.flush()
        municipios = list(await s.scalars(select(Municipio.codigo_ine)))
        analista = Usuario(
            email="analista@carga.test",
            nombre="Analista de carga",
            password_hash=hash_password(CLAVE),
            rol=Rol.analista,
            institucion_id=institucion.id,
        )
        s.add(analista)
        await s.flush()

        casos = [
            {
                "id": uuid.uuid4(),
                "codigo": f"SIGC-2026-{i:05d}",
                "tipo_origen": rnd.choice(["pliego", "acuerdo", "conflicto"]),
                "titulo": f"Caso sintético {i}",
                "estado": rnd.choice(ESTADOS),
                "fase": rnd.choice(FASES),
                "alcance": "municipal",
                "municipio_ine": rnd.choice(municipios),
                "institucion_propietaria_id": institucion.id,
                "origen": "manual",
                "calidad": "original",
            }
            for i in range(CASOS)
        ]
        await s.execute(insert(Caso), casos)
        demandas = [
            {
                "id": uuid.uuid4(),
                "caso_id": c["id"],
                "numero": n,
                "texto": "Demanda sintética",
                "plazo": hoy + timedelta(days=rnd.randint(-120, 120)),
                "estado": rnd.choice(["pendiente", "en_atencion", "atendida"]),
                "entidad_responsable_id": rnd.choice(entidades).id,
                "origen": "manual",
                "calidad": "original",
            }
            for c in casos
            for n in range(1, DEMANDAS_POR_CASO + 1)
        ]
        await s.execute(insert(Demanda), demandas)
        acuerdos = [
            {"id": uuid.uuid4(), "caso_id": c["id"], "origen": "manual", "calidad": "original"}
            for c in rnd.sample(casos, ACUERDOS)
        ]
        await s.execute(insert(Acuerdo), acuerdos)
        compromisos = [
            {
                "acuerdo_id": a["id"],
                "texto": "Compromiso sintético",
                "fecha_limite": hoy + timedelta(days=rnd.randint(-90, 90)),
                "estado": rnd.choice(["pendiente", "en_cumplimiento", "cumplido"]),
                "entidad_responsable_id": rnd.choice(entidades).id,
                "origen": "manual",
                "calidad": "original",
            }
            for a in acuerdos
            for _ in range(2)
        ]
        await s.execute(insert(Compromiso), compromisos)
        destinatario = [{"usuario_id": str(analista.id), "email": analista.email, "nombre": "A"}]
        await s.execute(
            insert(Alerta),
            [
                {
                    "tipo": "vencido",
                    "nivel": "critica",
                    "objeto_tipo": "demanda",
                    "objeto_id": d["id"],
                    "destinatarios": destinatario,
                }
                for d in demandas[:5_000]
            ],
        )
        await poblar_8b(s, rnd, institucion, casos, demandas, municipios, hoy)
        await s.commit()
        await s.execute(
            text("ANALYZE")
        )  # fresh bulk data: give the planner the stats autovacuum would
        await s.commit()
    return analista.email


async def poblar_8b(s, rnd, institucion, casos, demandas, municipios, hoy) -> None:
    """Sprint 8b volume: a year of daily risk, PRISMA projects with levers, open escalations."""
    await s.execute(
        text(
            "INSERT INTO riesgo_historial (caso_id, fecha, riesgo) "
            "SELECT c.id, d::date, random() FROM caso c, "
            "generate_series(CAST(:ini AS date), CAST(:fin AS date), interval '1 day') d"
        ),
        {"ini": hoy - timedelta(days=DIAS_HISTORIAL - 1), "fin": hoy},
    )
    proyectos = [
        {
            "id": uuid.uuid4(),
            "prisma_id": i,
            "nombre": f"Obra sintética {i}",
            "municipio_ine": rnd.choice(municipios),
            "estado": rnd.choice(["ejecucion", "paralizado", "licitacion", "conclusion", None]),
            "avance_fisico": rnd.randint(0, 100),
            "inversion_total": rnd.randint(10_000, 5_000_000),
            "origen": "prisma",
            "calidad": "original",
        }
        for i in range(1, PROYECTOS + 1)
    ]
    await s.execute(insert(Proyecto), proyectos)
    pares = {(rnd.choice(casos)["id"], rnd.choice(proyectos)["id"]) for _ in range(PALANCAS)}
    await s.execute(
        insert(Palanca),
        [
            {
                "caso_id": c,
                "proyecto_id": p,
                "distancia_km": rnd.uniform(0, 80),
                "trabas": [rnd.choice(["paralizado", "desembolso", "licitacion"])],
            }
            for c, p in pares
        ],
    )
    # ministro <- vice (default) <- dirección: the ladder every escalation climbs
    ministro = Cargo(
        nombre="Ministro", nivel="ministro", institucion_id=institucion.id, activo=True
    )
    s.add(ministro)
    await s.flush()
    vice = Cargo(
        nombre="Vice", nivel="viceministerio", institucion_id=institucion.id, activo=True,
        superior_id=ministro.id, por_defecto=True,
    )  # fmt: skip
    s.add(vice)
    await s.flush()
    direccion = Cargo(
        nombre="Dirección", nivel="direccion", institucion_id=institucion.id, activo=True,
        superior_id=vice.id,
    )  # fmt: skip
    s.add(direccion)
    await s.flush()
    ahora = datetime.now(LA_PAZ)
    await s.execute(
        insert(Escalamiento),
        [
            {
                "caso_id": d["caso_id"],
                "objeto_tipo": "demanda",
                "objeto_id": d["id"],
                "motivo": "plazo_vencido",
                "escalon": 0,
                "cargo_id": direccion.id,
                "iniciado_at": ahora - timedelta(days=rnd.randint(0, 6)),
                "ultimo_aviso_at": ahora - timedelta(days=rnd.randint(0, 6)),
                "avisados": [str(direccion.id)],
            }
            for d in rnd.sample(demandas, ESCALAMIENTOS)
        ],
    )


async def medir(email: str, veces: int = 7, semanas: int = 13) -> list[float]:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://carga") as c:
        r = await c.post("/api/auth/login", json={"email": email, "password": CLAVE})
        r.raise_for_status()
        tiempos = []
        for _ in range(veces):
            t0 = time.perf_counter()
            r = await c.get("/api/tablero", params={"semanas": semanas})
            r.raise_for_status()
            tiempos.append(time.perf_counter() - t0)
        return tiempos


async def main() -> None:
    await recrear()
    await asyncio.to_thread(command.upgrade, Config("alembic.ini"), "head")
    email = await poblar()
    peor = 0.0
    for semanas in (13, 52):
        tiempos = await medir(email, semanas=semanas)
        p50, peor_s = statistics.median(tiempos), max(tiempos)
        peor = max(peor, peor_s)
        print(
            f"tablero con {CASOS} casos, semanas={semanas}: "
            f"mediana {p50 * 1000:.0f} ms, peor {peor_s * 1000:.0f} ms"
        )
    await engine.dispose()
    raise SystemExit(0 if peor < 2 else 1)


if __name__ == "__main__":
    asyncio.run(main())
