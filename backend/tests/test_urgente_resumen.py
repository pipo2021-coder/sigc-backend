"""GET /api/urgente/resumen: the report's page-1 dashboard for the /hoy Resumen tab."""

from datetime import timedelta

from app.agents.recomendador.agent import lector
from app.core.db import SessionLocal
from app.models import Escalamiento
from app.models.base import Rol
from app.models.escalamiento import MotivoEscalamiento
from app.services import cifras_diarias, dashboard_hoy, reporte_partes, reporte_pdf, urgencias
from tests.conftest import login
from tests.test_asignacion import _unidad
from tests.test_cifras_diarias import _datos
from tests.test_urgencias import AHORA, HOY, _add, _caso, _dem, _ev


async def test_roles_and_shape(client, institucion, make_user):
    unidad = await _unidad(None)
    for rol, code in ((Rol.autoridad, 200), (Rol.analista, 200), (Rol.admin, 200),
                      (Rol.entidad, 403), (Rol.consulta, 403), (Rol.pantalla, 403)):  # fmt: skip
        extra = {"entidad_id": unidad.id} if rol == Rol.entidad else {}
        user = await make_user(rol, **extra)
        await login(client, user.email)
        r = await client.get("/api/urgente/resumen")
        assert r.status_code == code, rol
        if code == 200:
            assert set(r.json()) == {"fecha", "cifras", "variacion", "crecimiento", "textos"}
            assert "decisiones" not in r.json()["cifras"]["totales"]


async def test_dashboard_equals_report_summary_equals_hoy_panel(institucion, make_user):
    """Same cut, three readers: the tab/PDF dashboard, the report's summary, the /hoy panel."""
    d = await _datos(institucion)
    await _add(
        _ev(institucion, d["caso"], inicio=AHORA - timedelta(hours=3)),
        _ev(institucion, None, inicio=AHORA - timedelta(hours=5)),
    )
    user = lector(institucion.id)
    async with SessionLocal() as s:
        lista = await urgencias.armar(s, user, AHORA)
        t = await cifras_diarias.tablero(s, user, lista, HOY)
        panel = await dashboard_hoy.armar(s, user, AHORA)
    resumen = reporte_partes.armar(lista, HOY)
    tot = t["cifras"]["totales"]
    assert tot["vencidos"] == resumen["vencidos"] == panel["plazos"]["vencidos"] == 2
    assert tot["vencen_48h"] == resumen["por_vencer"] == panel["plazos"]["vencen_48h"]
    assert tot["bloqueos"] == resumen["activos"] == panel["bloqueos"]["activos"] == 2
    # the PDF's page 1 is drawn from this very dict
    assert f">{tot['vencidos']}</div>" in reporte_pdf.tablero_html(t, HOY)


async def test_escalados_a_gabinete_same_figure_everywhere(institucion):
    """«Escalados a Gabinete» = cases at the top of the ladder, one each: a case with two points
    there counts 1, a press-born escalation (event, default start at Gabinete) counts 1."""
    d = await _datos(institucion)
    caso, gab, vice, dire = d["caso"], d["gab"], d["vice"], d["dire"]
    p1 = _dem(caso, HOY + timedelta(days=10), 7, cargo_competente_id=dire.id)
    p2 = _dem(caso, HOY + timedelta(days=10), 8, cargo_competente_id=dire.id)
    prensa = await _caso(institucion)
    ev = _ev(institucion, prensa, estado="anunciado", inicio=AHORA + timedelta(days=9))
    await _add(p1, p2, ev)
    subida = [str(dire.id), str(vice.id), str(gab.id)]  # climbed: cargo_id stays at the vice
    await _add(
        *(
            Escalamiento(
                caso_id=caso.id,
                objeto_tipo="demanda",
                objeto_id=p.id,
                motivo=MotivoEscalamiento.plazo_vencido,
                escalon=1,
                cargo_id=vice.id,
                avisados=subida,
                iniciado_at=AHORA - timedelta(days=20),
                tope_desde=AHORA - timedelta(days=2),
            )
            for p in (p1, p2)
        ),
        Escalamiento(
            caso_id=prensa.id,
            objeto_tipo="evento",
            objeto_id=ev.id,
            motivo=MotivoEscalamiento.evento_medios,
            cargo_id=gab.id,
            avisados=[str(gab.id)],
            iniciado_at=AHORA - timedelta(days=1),
        ),
    )
    user = lector(institucion.id)
    async with SessionLocal() as s:
        lista = await urgencias.armar(s, user, AHORA)
        t = await cifras_diarias.tablero(s, user, lista, HOY)
        panel = await dashboard_hoy.armar(s, user, AHORA)
    assert t["cifras"]["totales"]["gabinete"] == 2
    assert panel["plazos"]["escalados_gabinete"] == 2
    assert "dos casos escalados a Jefatura de Gabinete" in lista["frase"]
    assert panel["frase"] == lista["frase"]
    celda = next(c for c in reporte_pdf.tablero_html(t, HOY).split("</td>") if "a Gabinete" in c)
    assert ">2</div>" in celda  # the PDF tile
    # Hoy lists what the figure counts: one ficha per escalation, the press one included
    escs = [i for i in lista["items"] if i["tipo"] == "escalado_en_gabinete"]
    assert len(escs) == 3 and len({i["caso"]["id"] for i in escs}) == 2
    b = next(i for i in escs if i["caso"]["id"] == str(prensa.id))  # no point: holder still shown
    assert b["quien_lo_tiene"]["cargo"] == "Jefe de Gabinete" and b["cuando"]
    assert (b["textos"] or {}).get("titulo") or b["caso"]["titulo"]


async def test_growth_only_with_four_weeks_of_photos(institucion):
    await _datos(institucion)
    user = lector(institucion.id)
    async with SessionLocal() as s:
        lista = await urgencias.armar(s, user, AHORA)
        assert (await cifras_diarias.tablero(s, user, lista, HOY))["crecimiento"] is None
        for semanas in range(5, 0, -1):
            await cifras_diarias.guardar(s, HOY - timedelta(weeks=semanas), AHORA)
        t = await cifras_diarias.tablero(s, user, lista, HOY)
    assert t["crecimiento"]["fechas"][-1] == HOY.isoformat()
    assert len(t["crecimiento"]["fechas"]) == 6
