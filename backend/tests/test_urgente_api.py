from datetime import timedelta

from app.core.dates import ahora, hoy_la_paz
from app.models import Cargo, Demanda
from app.models.base import Origen, Rol
from tests.conftest import login
from tests.test_asignacion import _unidad
from tests.test_urgencias import _add, _caso


async def _escenario(inst):
    caso = await _caso(inst)
    cargo = Cargo(nombre="Dirección X", nivel="viceministerio", institucion_id=inst.id,
                  activo=True, por_defecto=True, unidad="Unidad X", titular_nombre="Luis",
                  interno="123", celular="700")  # fmt: skip
    dem = Demanda(caso_id=caso.id, numero=1, texto="Punto 1", origen=Origen.manual,
                  plazo=hoy_la_paz() - timedelta(days=1),
                  asignado_at=ahora() - timedelta(days=5))  # fmt: skip
    await _add(cargo, dem)
    return caso, dem


async def _get(client, user):
    await login(client, user.email)
    return await client.get("/api/urgente")


async def test_autoridad_analista_admin_see_it_entidad_and_consulta_do_not(
    client, institucion, make_user
):
    unidad = await _unidad(None)
    for rol, esperado in [(Rol.autoridad, 200), (Rol.analista, 200), (Rol.admin, 200),
                          (Rol.entidad, 403), (Rol.consulta, 403)]:  # fmt: skip
        extra = {"entidad_id": unidad.id} if rol == Rol.entidad else {}
        r = await _get(client, await make_user(rol, **extra))
        assert r.status_code == esperado, rol


async def test_payload_has_frase_items_observacion_ayer(client, institucion, make_user):
    caso, dem = await _escenario(institucion)
    r = await _get(client, await make_user(Rol.autoridad))
    body = r.json()
    assert {"hasta", "frase", "items", "observacion", "ayer"} <= body.keys()
    assert f"punto_vencido:{dem.id}" in {i["id"] for i in body["items"]}


async def test_cargo_phones_present_for_autoridad(client, institucion, make_user):
    caso, dem = await _escenario(institucion)
    body = (await _get(client, await make_user(Rol.autoridad))).json()
    item = next(i for i in body["items"] if i["id"] == f"punto_vencido:{dem.id}")
    assert item["quien_lo_tiene"]["interno"] == "123"
    assert item["quien_lo_tiene"]["celular"] == "700"


async def test_recomienda_phone_reaches_only_roles_with_ver_contactos(
    client, institucion, make_user, monkeypatch
):
    from app.core.config import settings  # noqa: PLC0415
    from app.models import RecomendacionCaso  # noqa: PLC0415

    monkeypatch.setattr(settings, "recomendador_activo", True)
    caso, dem = await _escenario(institucion)
    textos = {"titulo": "T", "que_piden": "P", "que_hacemos": "H", "boton": "Ver caso"}
    accion = "Llamar al dirigente al 71234567"
    await _add(RecomendacionCaso(caso_id=caso.id, huella="h", contenido={
        "textos": textos, "que_viene": None,
        "recomendaciones": [{"accion": accion, "por_que": "x", "plazo_sugerido": "hoy"}],
    }))  # fmt: skip
    vistos = {}
    for rol in (Rol.autoridad, Rol.analista):
        body = (await _get(client, await make_user(rol))).json()
        item = next(i for i in body["items"] if i["id"] == f"punto_vencido:{dem.id}")
        vistos[rol] = item["textos"]["recomienda"]
    assert vistos[Rol.analista] == f"{accion} (hoy)"
    autoridad = vistos[Rol.autoridad]
    assert "71234567" not in autoridad and autoridad.startswith("Llamar al dirigente")
