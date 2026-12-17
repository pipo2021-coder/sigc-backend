from tests.conftest import login


async def test_catalogo_ministerios_en_endpoint(client, make_user):
    await login(client, (await make_user()).email)
    ministerios = (await client.get("/api/catalogos")).json()["ministerios"]
    assert {"codigo": "salud_deportes", "nombre": "Ministerio de Salud y Deportes"} in ministerios
    # The ministry that owns SIGC is never "another ministry".
    assert not any("Producción Sostenible" in m["nombre"] for m in ministerios)
