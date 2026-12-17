import logging
import time
import uuid

from fastapi import FastAPI, Request

from app.api import (
    actores,
    alertas,
    aprendizaje,
    asignaciones,
    auth,
    bloqueos,
    borradores,
    calidad,
    cargos,
    casos,
    catalogos,
    compromisos,
    conocimiento,
    consultor,
    documentos,
    escalamientos,
    feriados,
    hdr,
    health,
    items,
    mapa,
    medios,
    organizaciones,
    palancas,
    propuestas,
    proyectos,
    respuestas,
    sala,
    salud,
    seguimientos,
    simat_historico,
    tablero,
    unidades,
    urgente,
    urgente_resumen,
    usuarios,
)
from app.core.context import request_id_var
from app.core.logging import setup_logging

setup_logging()
log = logging.getLogger("sigc.http")

app = FastAPI(title="SIGC", docs_url="/api/docs", openapi_url="/api/openapi.json")
app.include_router(health.router, prefix="/api")
app.include_router(auth.router, prefix="/api")
app.include_router(calidad.router, prefix="/api")
app.include_router(propuestas.router, prefix="/api")
app.include_router(casos.router, prefix="/api")
app.include_router(catalogos.router, prefix="/api")
app.include_router(alertas.router, prefix="/api")
app.include_router(tablero.router, prefix="/api")
app.include_router(compromisos.router, prefix="/api")
app.include_router(items.router, prefix="/api")
app.include_router(seguimientos.router, prefix="/api")
app.include_router(unidades.router, prefix="/api")
app.include_router(asignaciones.router, prefix="/api")
app.include_router(documentos.router, prefix="/api")
app.include_router(borradores.router, prefix="/api")
app.include_router(hdr.router, prefix="/api")
app.include_router(respuestas.router, prefix="/api")
app.include_router(usuarios.router, prefix="/api")
app.include_router(organizaciones.router, prefix="/api")
app.include_router(proyectos.router, prefix="/api")
app.include_router(cargos.router, prefix="/api")
app.include_router(escalamientos.router, prefix="/api")
app.include_router(feriados.router, prefix="/api")
app.include_router(mapa.router, prefix="/api")
app.include_router(bloqueos.router, prefix="/api")
app.include_router(palancas.router, prefix="/api")
app.include_router(actores.router, prefix="/api")
app.include_router(conocimiento.router, prefix="/api")
app.include_router(aprendizaje.router, prefix="/api")
app.include_router(medios.router, prefix="/api")
app.include_router(sala.router, prefix="/api")
app.include_router(salud.router, prefix="/api")
app.include_router(urgente.router, prefix="/api")
app.include_router(urgente_resumen.router, prefix="/api")
app.include_router(consultor.router, prefix="/api")
app.include_router(simat_historico.router, prefix="/api")


@app.middleware("http")
async def request_context(request: Request, call_next):
    request_id = request.headers.get("X-Request-ID") or uuid.uuid4().hex
    token = request_id_var.set(request_id)
    start = time.perf_counter()
    try:
        response = await call_next(request)
        response.headers["X-Request-ID"] = request_id
        if request.url.path == "/api/health":  # polled every 10 s by the Docker healthcheck
            return response
        # B4-62: every TV and control page reads the room state once a second; logging each good
        # read buried the rest of the log. Its failures and every other room route are logged.
        sondeo = request.method == "GET" and request.url.path == "/api/sala"
        if sondeo and response.status_code < 400:
            return response
        log.info(
            "request",
            extra={
                "method": request.method,
                "path": request.url.path,
                "status": response.status_code,
                "duration_ms": round((time.perf_counter() - start) * 1000, 1),
            },
        )
        return response
    finally:
        request_id_var.reset(token)
