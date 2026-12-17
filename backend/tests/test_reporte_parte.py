from app.services.reporte_parte import CasoParte, armar, regla_de


def caso(**kw) -> CasoParte:
    base = dict(
        id="c1", titulo="Caso", fase=None, estado="activo", riesgo=0.3, nivel="bajo",
        riesgo_ayer=0.3, dias_sin_avance=0, bloqueo_activo=False,
        escalado_sin_respuesta=False, vence_en_horas=None, pide=None,
        encargado=None, donde=None, recomienda=None,
    )  # fmt: skip
    base.update(kw)
    return CasoParte(**base)


def test_regla_crisis_por_fase():
    assert regla_de(caso(fase="crisis"))[0] == "crisis"
    assert regla_de(caso(fase="violencia"))[0] == "crisis"


def test_regla_crisis_por_bloqueo_activo():
    assert regla_de(caso(bloqueo_activo=True))[0] == "crisis"


def test_regla_subio_hoy():
    assert regla_de(caso(riesgo=0.6, riesgo_ayer=0.3))[0] == "subio"


def test_ayer_sin_fila_no_cuenta_como_subio():
    assert regla_de(caso(riesgo=0.6, riesgo_ayer=None)) is None


def test_regla_se_vence_escalado():
    assert regla_de(caso(escalado_sin_respuesta=True))[0] == "vence"


def test_regla_se_vence_plazo_48h():
    assert regla_de(caso(vence_en_horas=48))[0] == "vence"
    assert regla_de(caso(vence_en_horas=49)) is None


def test_plazo_ya_vencido_no_dice_por_vencer():
    assert regla_de(caso(vence_en_horas=-72)) == ("vence", "plazo vencido")


def test_regla_sostenido_8_dias_no_7():
    kw = dict(riesgo=0.6, nivel="alto", riesgo_ayer=0.6)
    assert regla_de(caso(**kw, dias_sin_avance=7)) is None
    assert regla_de(caso(**kw, dias_sin_avance=8))[0] == "sostenido"


def test_precedencia_crisis_gana_a_subio():
    assert regla_de(caso(fase="crisis", riesgo=0.6, riesgo_ayer=0.3))[0] == "crisis"


def test_caso_sin_riesgo_es_sin_novedad():
    assert regla_de(caso(riesgo=None, riesgo_ayer=None, dias_sin_avance=None)) is None


def test_tope_5_y_y_n_mas():
    casos = [caso(id=f"c{i}", fase="crisis", riesgo=i / 10) for i in range(8)]
    r = armar(casos, {}, [])
    assert len(r["acciones"]) == 5
    assert r["mas"] == 3
    assert [e.caso.riesgo for e in r["acciones"]] == [0.7, 0.6, 0.5, 0.4, 0.3]


def test_estado_rojo():
    r = armar([caso(fase="crisis"), caso(vence_en_horas=1)], {}, [])
    assert r["estado"] == "rojo"
    assert r["titular"] == "1 caso en crisis"


def test_estado_amarillo():
    r = armar([caso(vence_en_horas=1), caso()], {}, [])
    assert r["estado"] == "amarillo"
    assert r["sin_novedad"] == 1


def test_estado_verde():
    r = armar([caso()], {}, ["x"] * 7)
    assert r["estado"] == "verde"
    assert r["acciones"] == [] and r["viene"] == ["x"] * 5


def test_sin_casos_titular_sin_novedad():
    r = armar([], {}, [])
    assert r["estado"] == "verde" and "Sin novedad" in r["titular"]
