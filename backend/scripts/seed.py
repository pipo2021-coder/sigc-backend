"""Load closed catalogs and the development admin user. Safe to run repeatedly."""

import asyncio
import csv
import json
import logging
from pathlib import Path

from sqlalchemy import func, select, text
from sqlalchemy.dialects.postgresql import insert

from app.core.audit import audit_bulk
from app.core.config import settings
from app.core.db import SessionLocal
from app.core.logging import setup_logging
from app.core.security import hash_password
from app.models import (
    Entidad,
    EstadoCaso,
    EvaluacionRespuesta,
    Fase,
    FuenteMedio,
    FuenteSeguimiento,
    MedidaPresion,
    Ministerio,
    MotivoDevolucion,
    MotivoIncumplimiento,
    Municipio,
    Sector,
    Tendencia,
    TipoDocumento,
    TipoEvento,
    TipoOrganizacion,
    Usuario,
)
from app.models.base import Alcance, Calidad, Origen, Rol
from app.services.aprobacion_automatica import SISTEMA_EMAIL

log = logging.getLogger("sigc.seed")

CATALOGOS = {
    "fases.csv": Fase,
    "tendencias.csv": Tendencia,
    "estados_caso.csv": EstadoCaso,
    "sectores.csv": Sector,
    "tipos_evento.csv": TipoEvento,
    "medidas_presion.csv": MedidaPresion,
    "tipos_organizacion.csv": TipoOrganizacion,
    "tipos_documento.csv": TipoDocumento,
    "motivos_devolucion.csv": MotivoDevolucion,
    "evaluaciones_respuesta.csv": EvaluacionRespuesta,
    "fuentes_seguimiento.csv": FuenteSeguimiento,
    "motivos_incumplimiento.csv": MotivoIncumplimiento,
    "ministerios.csv": Ministerio,
}


def _read_csv(path: Path) -> list[dict]:
    with path.open(encoding="utf-8-sig", newline="") as f:
        return [{k: (v.strip() or None) for k, v in row.items()} for row in csv.DictReader(f)]


async def _upsert(session, model, rows: list[dict], key: str) -> None:
    if not rows:
        return
    stmt = insert(model).values(rows)
    cols = {c: stmt.excluded[c] for c in rows[0] if c != key}
    await session.execute(stmt.on_conflict_do_update(index_elements=[key], set_=cols))


async def seed_catalogos(session, base: Path) -> None:
    for archivo, model in CATALOGOS.items():
        rows = _read_csv(base / archivo)
        for row in rows:
            row["orden"] = int(row["orden"]) if row.get("orden") else None
            if "escala" in row:
                row["escala"] = row["escala"] == "true"
        await _upsert(session, model, rows, "codigo")
        audit_bulk(session, model.__tablename__, {"archivo": archivo, "filas": len(rows)})
        log.info("catalogo cargado: %s (%d filas)", archivo, len(rows))
    await seed_fuentes_medios(session, base)


async def seed_fuentes_medios(session, base: Path) -> None:
    """News sources: upsert by name; never flips `activa` of a source that already exists."""
    rows = _read_csv(base / "fuentes_medios.csv")
    for row in rows:
        row["activa"] = row["activa"] == "true"
    stmt = insert(FuenteMedio).values(rows)
    cols = {c: stmt.excluded[c] for c in rows[0] if c not in ("nombre", "activa")}
    await session.execute(stmt.on_conflict_do_update(index_elements=["nombre"], set_=cols))
    audit_bulk(session, "fuente_medio", {"archivo": "fuentes_medios.csv", "filas": len(rows)})


async def seed_municipios(session, base: Path) -> int:
    geojson = base / "municipios.geojson"
    if geojson.exists():
        features = json.loads(geojson.read_text(encoding="utf-8"))["features"]
        for feat in features:
            p = feat["properties"]
            await session.execute(
                text(
                    "INSERT INTO municipio (codigo_ine, nombre, departamento, geom) "
                    "VALUES (:c, :n, :d, ST_Multi(ST_SetSRID(ST_GeomFromGeoJSON(:g), 4326))) "
                    "ON CONFLICT (codigo_ine) DO UPDATE SET nombre = EXCLUDED.nombre, "
                    "departamento = EXCLUDED.departamento, geom = EXCLUDED.geom"
                ),
                {
                    "c": str(p["codigo_ine"]).zfill(6),
                    "n": p["nombre"],
                    "d": p["departamento"],
                    "g": json.dumps(feat["geometry"]),
                },
            )
        audit_bulk(session, "municipio", {"archivo": geojson.name, "filas": len(features)})
        return len(features)
    rows = _read_csv(base / "municipios.csv")
    for row in rows:
        row["codigo_ine"] = row["codigo_ine"].zfill(6)
    await _upsert(session, Municipio, rows, "codigo_ine")
    audit_bulk(session, "municipio", {"archivo": "municipios.csv", "filas": len(rows)})
    return len(rows)


async def seed_admin(session) -> None:
    if not (settings.admin_email and settings.admin_password):
        log.warning("ADMIN_EMAIL/ADMIN_PASSWORD no definidos: no se crea admin")
        return
    institucion = await session.scalar(
        select(Entidad).where(Entidad.nombre == settings.admin_institucion)
    )
    if institucion is None:
        institucion = Entidad(
            nombre=settings.admin_institucion,
            nivel=Alcance.nacional,
            origen=Origen.manual,
            calidad=Calidad.validado,
        )
        session.add(institucion)
        await session.flush()
    exists = await session.scalar(
        select(Usuario.id).where(func.lower(Usuario.email) == settings.admin_email.lower())
    )
    if exists is None:
        session.add(
            Usuario(
                email=settings.admin_email.lower(),
                nombre=settings.admin_nombre,
                password_hash=hash_password(settings.admin_password),
                rol=Rol.admin,
                institucion_id=institucion.id,
                entidad_id=institucion.id,
            )
        )


async def seed_sistema(session) -> None:
    """Inactive, passwordless owner of auto-approvals: it can never log in."""
    exists = await session.scalar(select(Usuario.id).where(Usuario.email == SISTEMA_EMAIL))
    if exists is None:
        session.add(
            Usuario(email=SISTEMA_EMAIL, nombre="Sistema SIGC", rol=Rol.admin, activo=False)
        )


async def main() -> None:
    setup_logging()
    base = Path(settings.catalogs_dir)
    async with SessionLocal() as session:
        await seed_catalogos(session, base)
        n = await seed_municipios(session, base)
        if n == 0:
            log.warning(
                "sin municipios: falta data/catalogs/municipios.geojson o .csv (ver README)"
            )
        await seed_admin(session)
        await seed_sistema(session)
        await session.commit()
    log.info("seed terminado: %d municipios", n)


if __name__ == "__main__":
    asyncio.run(main())
