import json
import logging
import uuid

import pytest

from app.agents.normalizer import config as normalizer_config
from app.core.context import con_propuesta, propuesta_id_var
from app.core.db import SessionLocal
from app.core.logging import JsonFormatter
from app.models import Propuesta
from app.models.base import Rol
from tests.conftest import login
from tests.test_carga_codice import duena  # noqa: F401 (fixture)
from tests.test_competencia import _proponer, _salida, llm_falso  # noqa: F401
from tests.test_escalamiento import _escenario


@pytest.fixture
def lineas():
    """Every log line, rendered by the real JsonFormatter at emit time."""
    out: list[dict] = []

    class H(logging.Handler):
        def emit(self, record):
            out.append(json.loads(JsonFormatter().format(record)))

    h = H(level=logging.DEBUG)
    root = logging.getLogger()
    prev = root.level
    root.addHandler(h)
    root.setLevel(logging.DEBUG)
    yield out
    root.removeHandler(h)
    root.setLevel(prev)


def test_logs_inside_con_propuesta_carry_the_id(lineas):
    pid = uuid.uuid4()
    with con_propuesta(pid):
        logging.getLogger("t").info("dentro")
    logging.getLogger("t").info("fuera")
    assert lineas[0]["propuesta_id"] == str(pid)
    assert "propuesta_id" not in lineas[1]


def test_id_is_reset_after_the_block():
    with con_propuesta(uuid.uuid4()):
        assert propuesta_id_var.get() is not None
    assert propuesta_id_var.get() is None
    with pytest.raises(RuntimeError), con_propuesta(uuid.uuid4()):
        raise RuntimeError
    assert propuesta_id_var.get() is None


@pytest.mark.usefixtures("duena")  # an organization is the SIMAT owner's (rule 8)
async def test_approving_a_proposal_logs_its_id(client, make_user, lineas):
    async with SessionLocal() as s:  # no staging rows: other modules count them
        p = Propuesta(
            agente="normalizer",  # a live rules version (B1-04)
            version_prompt=normalizer_config.VERSION,
            objeto_tipo="organizacion",
            contenido={"nombre_normalizado": "ORG DE LOG PRUEBA", "alias": [], "casos": []},
            confianza=0.95,
        )
        s.add(p)
        await s.commit()
        organizacion_id = p.id
    await login(client, (await make_user(Rol.analista)).email)
    assert (await client.post(f"/api/propuestas/{organizacion_id}/aprobar")).status_code == 200
    assert any(
        ln.get("propuesta_id") == str(organizacion_id) and ln["logger"].endswith("propuestas")
        for ln in lineas
    )


async def test_agent_run_logs_the_new_proposal_id(institucion, llm_falso, lineas):  # noqa: F811
    _, d, dire, *_ = await _escenario(institucion, competente=False)
    llm_falso(_salida(dire.id))
    p = await _proponer(d.id)
    mine = [ln for ln in lineas if ln["logger"] == "sigc.agents.competencia"]
    assert mine and all(ln.get("propuesta_id") == str(p.id) for ln in mine)
