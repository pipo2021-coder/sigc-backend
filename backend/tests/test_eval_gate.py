import importlib.util
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

# /evals is mounted at the container root; locally it sits next to backend/
_EVALS = next(p for p in (Path("/evals"), Path(__file__).parents[2] / "evals") if p.exists())
_spec = importlib.util.spec_from_file_location("gate", _EVALS / "gate.py")
gate = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gate)

PROMPT = "backend/app/agents/classifier"
CON_GIT = pytest.mark.skipif(shutil.which("git") is None, reason="git no disponible")


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)  # noqa: S603, S607


def _registro(version: str, precision: float, set_: str = "privado") -> dict:
    return {
        "prompt_version": version,
        "modelo": "m",
        "fecha": "2026-10-30",
        "set": set_,
        "n": 10,
        "precision": precision,
        "por_campo": {},
    }


def _escribir(repo: Path, registros: list[dict]) -> None:
    f = repo / "evals/resultados/classifier.json"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps({"agente": "classifier", "registros": registros}))


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "config", "user.email", "t@t")
    _git(tmp_path, "config", "user.name", "t")
    (tmp_path / PROMPT).mkdir(parents=True)
    (tmp_path / PROMPT / "prompt_v1.md").write_text("uno")
    _escribir(tmp_path, [_registro("prompt_v1", 0.9)])
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-qm", "base")
    _git(tmp_path, "checkout", "-qb", "feature")
    return tmp_path


def _cambiar_prompt(repo: Path) -> None:
    (repo / PROMPT / "prompt_v2.md").write_text("dos")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "prompt v2")


@CON_GIT
def test_gate_passes_without_prompt_changes(repo: Path):
    (repo / "otro.txt").write_text("x")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "otro")
    assert gate.verificar("main", repo) == []


@CON_GIT
def test_gate_fails_when_prompt_changes_without_record(repo: Path):
    _cambiar_prompt(repo)
    errores = gate.verificar("main", repo)
    assert len(errores) == 1
    assert "prompt_v2" in errores[0]
    assert (
        'make eval-classifier ARGS="--set /evals/classifier/privado/set.jsonl --registrar"'
        in errores[0]
    )


@CON_GIT
def test_gate_fails_when_precision_drops(repo: Path):
    _cambiar_prompt(repo)
    _escribir(repo, [_registro("prompt_v1", 0.9), _registro("prompt_v2", 0.8)])
    errores = gate.verificar("main", repo)
    assert len(errores) == 1
    assert "0.80" in errores[0] and "0.90" in errores[0]


@CON_GIT
def test_gate_ignores_sample_records(repo: Path):
    _cambiar_prompt(repo)
    _escribir(repo, [_registro("prompt_v1", 0.9), _registro("prompt_v2", 1.0, "muestra")])
    assert len(gate.verificar("main", repo)) == 1


@CON_GIT
def test_gate_passes_when_precision_holds(repo: Path):
    _cambiar_prompt(repo)
    _escribir(repo, [_registro("prompt_v1", 0.9), _registro("prompt_v2", 0.9)])
    assert gate.verificar("main", repo) == []


@CON_GIT
def test_gate_passes_first_record_for_agent(repo: Path):
    _escribir(repo, [])
    _cambiar_prompt(repo)
    _escribir(repo, [_registro("prompt_v2", 0.5)])
    assert gate.verificar("main", repo) == []


def test_registrar_writes_metrics_only(tmp_path: Path):
    resultado = {
        "agente": "classifier",
        "prompt": "prompt_v3",
        "modelo": "m",
        "n": 4,
        "accuracy": 0.75,
        "precision": {"tipo": 1.0, "sector": 0.5},
        "detalle": [{"id": "x", "obtenido": {"texto": "Juan Pérez de La Paz"}}],
    }
    destino = tmp_path / "classifier.json"
    destino.write_text(json.dumps({"agente": "classifier", "registros": []}))
    gate.registrar(destino, resultado, tmp_path / "privado" / "set.jsonl")
    crudo = destino.read_text()
    assert "Juan" not in crudo and "detalle" not in crudo
    reg = json.loads(crudo)["registros"][0]
    assert set(reg) == {"prompt_version", "modelo", "fecha", "set", "n", "precision", "por_campo"}
    assert (reg["set"], reg["precision"], reg["por_campo"]) == (
        "privado",
        0.75,
        {"tipo": 1.0, "sector": 0.5},
    )
    gate.registrar(destino, resultado, tmp_path / "ejemplos_muestra.jsonl")
    assert json.loads(destino.read_text())["registros"][1]["set"] == "muestra"


@CON_GIT
def test_gate_covers_puntos_family(repo: Path):
    (repo / PROMPT / "prompt_puntos_v1.md").write_text("p")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "puntos")
    errores = gate.verificar("main", repo)
    assert len(errores) == 1 and "prompt_puntos_v1" in errores[0]


@CON_GIT
def test_gate_errors_in_spanish_on_missing_base(repo: Path):
    errores = gate.verificar("no-existe", repo)
    assert len(errores) == 1 and "base" in errores[0]


def _reg(version: str, precision: float) -> dict:
    return _registro(version, precision)


def test_decidir_baseline_is_latest_record_of_a_different_version():
    cambios = {("classifier", "prompt"): "prompt_v2"}
    malos = {"classifier": [_reg("prompt_v1", 0.9), _reg("prompt_v2", 0.5), _reg("prompt_v2", 0.5)]}
    assert len(gate.decidir(cambios, malos)) == 1
    buenos = {"classifier": [_reg("prompt_v1", 0.9), _reg("prompt_v2", 0.95)]}
    assert gate.decidir(cambios, buenos) == []


def test_decidir_families_are_independent():
    cambios = {("detector", "prompt_puntos"): "prompt_puntos_v2"}
    regs = {"detector": [_reg("prompt_v3", 0.9), _reg("prompt_puntos_v2", 0.1)]}
    # first record of its own family: becomes baseline, not compared with prompt_v3
    assert gate.decidir(cambios, regs) == []


def test_registrar_label_uses_privado_path_part(tmp_path: Path):
    destino = tmp_path / "a.json"
    destino.write_text(json.dumps({"agente": "a", "registros": []}))
    res = {"prompt": "prompt_v1", "modelo": "m", "n": 1, "accuracy": 1.0}
    gate.registrar(destino, res, Path("/evals/a/privado/otro_nombre.jsonl"))
    gate.registrar(destino, res, Path("/evals/a/set_x.jsonl"))
    assert [r["set"] for r in json.loads(destino.read_text())["registros"]] == [
        "privado",
        "muestra",
    ]


def test_registrar_rejects_empty_run(tmp_path: Path):
    destino = tmp_path / "a.json"
    destino.write_text(json.dumps({"agente": "a", "registros": []}))
    res = {"prompt": "prompt_v1", "modelo": "m", "n": 0, "accuracy": 0.0}
    with pytest.raises(SystemExit):
        gate.registrar(destino, res, Path("/evals/a/privado/set.jsonl"))


@CON_GIT
def test_gate_warns_but_passes_for_detector_main_prompt(repo: Path, capsys):
    d = repo / "backend/app/agents/detector"
    d.mkdir(parents=True)
    (d / "prompt_v1.md").write_text("x")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "detector")
    assert gate.verificar("main", repo) == []
    assert "sin eval" in capsys.readouterr().out


@CON_GIT
def test_gate_triggers_when_agent_constant_changes(repo: Path):
    agent = repo / PROMPT / "agent.py"
    _git(repo, "checkout", "-q", "main")
    agent.write_text('PROMPT_VERSION = "prompt_v1"\n')
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "agent")
    _git(repo, "checkout", "-q", "feature")
    _git(repo, "merge", "-q", "main")
    agent.write_text('PROMPT_VERSION = "prompt_v7"\n')  # no prompt_v7 record, no new file
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "constant only")
    errores = gate.verificar("main", repo)
    assert len(errores) == 1 and "prompt_v7" in errores[0]


def test_each_agent_constant_is_newest_prompt_file():
    raiz = Path(__file__).parents[1] / "app/agents"
    visto = 0
    for py in raiz.glob("*/*.py"):
        m = gate.CONSTANTE.search(py.read_text(encoding="utf-8"))
        if not m:
            continue
        familia = m.group(1).rsplit("_v", 1)[0]
        nums = [
            int(p.stem.rsplit("_v", 1)[1])
            for p in py.parent.glob(f"{familia}_v*.md")
            if re.fullmatch(rf"{familia}_v\d+", p.stem)
        ]
        assert m.group(1) == f"{familia}_v{max(nums)}", py
        visto += 1
    assert visto >= 7


@CON_GIT
def test_gate_uses_real_record_as_baseline(repo: Path):
    _cambiar_prompt(repo)
    _escribir(repo, [_registro("prompt_v1", 0.9, "real"), _registro("prompt_v2", 0.8, "real")])
    errores = gate.verificar("main", repo)
    assert len(errores) == 1 and "0.80" in errores[0]


@CON_GIT
def test_real_record_takes_agent_out_of_sin_eval(repo: Path):
    ruta = repo / "backend/app/agents/riesgo"
    ruta.mkdir(parents=True)
    (ruta / "prompt_v1.md").write_text("uno")
    (repo / "evals/resultados/riesgo.json").write_text(json.dumps({"registros": []}))
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "riesgo")
    (ruta / "prompt_v2.md").write_text("dos")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "v2")
    assert gate.verificar("main", repo) == []  # no real record: only a warning
    (repo / "evals/resultados/riesgo.json").write_text(
        json.dumps({"registros": [_registro("prompt_v1", 0.9, "real")]})
    )
    assert "riesgo" in gate.verificar("main", repo)[0]
