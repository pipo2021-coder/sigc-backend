import types

import pytest

from app.core.config import settings
from app.integrations import escaneos
from app.integrations.codice import verificar_sql
from app.integrations.codice.documentos import SQL_ADJUNTOS, leer_adjuntos
from app.integrations.escaneos import LectorEscaneos, ruta_escaneo


class _Archivo:
    def __init__(self, datos: bytes):
        self.datos, self.pos = datos, 0

    def read(self, n):
        trozo = self.datos[self.pos : self.pos + n]
        self.pos += len(trozo)
        return trozo

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


class _SftpFalso:
    def __init__(self, datos: bytes = b"%PDF-x"):
        self.datos, self.llamadas, self.cerrado = datos, [], False

    def open(self, ruta, modo="r"):
        self.llamadas.append((ruta, modo))
        return _Archivo(self.datos)

    def close(self):
        self.cerrado = True


def test_sql_adjuntos_pasa_guard():
    verificar_sql(SQL_ADJUNTOS)


def test_leer_adjuntos():
    class Cur:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def execute(self, sql, params):
            self.args = (sql, params)

        def fetchall(self):
            return [{"id": 1}]

    class Conn:
        def cursor(self):
            return Cur()

    assert leer_adjuntos(Conn(), 7) == [{"id": 1}]


def test_ruta_valida_con_caracteres_reales():
    r = ruta_escaneo("2026_03", "Carta N° 12 (copia) año.pdf")
    assert r == f"{settings.escaneos_base}/2026_03/Carta N° 12 (copia) año.pdf"


@pytest.mark.parametrize(
    "sub,nombre",
    [
        ("2026_03", "../x.pdf"),
        ("2026_03", "a/b.pdf"),
        ("2026_03", "a\\b.pdf"),
        ("2026_03", "a\x00.pdf"),
        ("2026_03", ""),
        ("2026_13x", "a.pdf"),
        ("../2026_03", "a.pdf"),
        ("2026-03", "a.pdf"),
        ("2026_3", "a.pdf"),
    ],
)
def test_ruta_invalida_no_toca_el_sftp(sub, nombre):
    falso = _SftpFalso()
    with pytest.raises(ValueError):
        ruta_escaneo(sub, nombre)
    with LectorEscaneos(sftp_factory=lambda: falso) as lector, pytest.raises(ValueError):
        lector.leer(sub, nombre)
    assert falso.llamadas == []


def test_lectura_normal_y_una_sola_conexion():
    falso, fabricas = _SftpFalso(b"hola"), []

    def fabrica():
        fabricas.append(1)
        return falso

    with LectorEscaneos(sftp_factory=fabrica) as lector:
        assert lector.leer("2026_03", "a.pdf") == b"hola"
        assert lector.leer("2026_04", "b.pdf") == b"hola"
    assert len(fabricas) == 1
    assert [m for _, m in falso.llamadas] == ["rb", "rb"]
    assert falso.cerrado


def test_limite_de_tamano():
    ok = _SftpFalso(b"x" * settings.documento_max_bytes)
    with LectorEscaneos(sftp_factory=lambda: ok) as lector:
        assert len(lector.leer("2026_03", "a.pdf")) == settings.documento_max_bytes
    grande = _SftpFalso(b"x" * (settings.documento_max_bytes + 1))
    with LectorEscaneos(sftp_factory=lambda: grande) as lector, pytest.raises(ValueError):
        lector.leer("2026_03", "a.pdf")


def test_sin_metodos_de_escritura():
    for n in ("put", "remove", "rename", "mkdir", "write", "unlink", "rmdir"):
        assert not hasattr(LectorEscaneos, n)


def test_sin_hostkey_falla_antes_de_conectar(monkeypatch):
    monkeypatch.setattr(settings, "escaneos_ssh_hostkey", "")
    with pytest.raises(RuntimeError, match="hostkey|host key"), LectorEscaneos():
        pass


def test_timeout_de_lectura_y_cierre_aun_si_sftp_falla(monkeypatch):
    canal = types.SimpleNamespace(tiempos=[], settimeout=lambda t: canal.tiempos.append(t))

    class Sftp(_SftpFalso):
        def get_channel(self):
            return canal

        def close(self):
            raise OSError("sftp roto")

    class Cliente:
        cerrado = False

        def get_host_keys(self):
            return types.SimpleNamespace(add=lambda *a: None)

        def set_missing_host_key_policy(self, p):
            pass

        def connect(self, *a, **k):
            pass

        def open_sftp(self):
            return Sftp()

        def close(self):
            Cliente.cerrado = True

    entrada = types.SimpleNamespace(key=types.SimpleNamespace(get_name=lambda: "ssh-ed25519"))
    monkeypatch.setattr(settings, "escaneos_ssh_hostkey", "h ssh-ed25519 AAAA")
    monkeypatch.setattr(escaneos.paramiko.hostkeys.HostKeyEntry, "from_line", lambda linea: entrada)
    monkeypatch.setattr(escaneos.paramiko, "SSHClient", Cliente)
    monkeypatch.setattr(escaneos.paramiko.Ed25519Key, "from_private_key_file", lambda f: None)
    with pytest.raises(OSError), LectorEscaneos():
        pass
    assert canal.tiempos == [settings.escaneos_timeout] and Cliente.cerrado


def test_sftp_reader_accepts_adjunto_dict():
    adjunto = {"sub_directorio": "2026_10", "nombre_archivo": "a.pdf"}
    with LectorEscaneos(sftp_factory=lambda: _SftpFalso(b"hola")) as lector:
        assert lector.leer_adjunto(adjunto) == lector.leer("2026_10", "a.pdf") == b"hola"
