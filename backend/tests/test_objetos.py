import errno

import pytest
import urllib3
from minio.error import S3Error

from app.core.config import settings
from app.integrations.codice import FUENTE_V2
from app.integrations.escaneos import LectorEscaneos, lector_para
from app.integrations.objetos import LectorObjetos


def _s3(code):  # installed minio signature: response comes first
    return S3Error(None, code, "x", "r", "i", "h")


class _Resp:
    def __init__(self, data):
        self.data, self.cerrado, self.liberado = data, False, False

    def read(self, n=None):
        if isinstance(self.data, Exception):
            raise self.data
        return self.data if n is None else self.data[:n]

    def close(self):
        self.cerrado = True

    def release_conn(self):
        self.liberado = True


class _Cliente:
    def __init__(self, objetos, error=None):
        self.objetos, self.error, self.pedidos, self.resp = objetos, error, [], None

    def get_object(self, bucket, key):
        self.pedidos.append((bucket, key))
        if self.error:
            raise self.error
        if key not in self.objetos:
            raise _s3("NoSuchKey")
        self.resp = _Resp(self.objetos[key])
        return self.resp


def test_reads_key_from_bucket(monkeypatch):
    monkeypatch.setattr(settings, "minio_bucket", "codice-v2")
    c = _Cliente({"ventanilla_unica/1/a.pdf": b"%PDF"})
    with LectorObjetos(cliente=c) as lector:
        assert lector.leer_adjunto({"clave": "ventanilla_unica/1/a.pdf"}) == b"%PDF"
    assert c.pedidos == [("codice-v2", "ventanilla_unica/1/a.pdf")]
    assert c.resp.cerrado and c.resp.liberado


def test_missing_key_is_permanent():
    with LectorObjetos(cliente=_Cliente({})) as lector, pytest.raises(FileNotFoundError) as e:
        lector.leer_adjunto({"clave": "no.pdf"})
    assert e.value.errno == errno.ENOENT


def test_access_denied_is_permanent():
    err = _s3("AccessDenied")
    with LectorObjetos(cliente=_Cliente({}, err)) as lector, pytest.raises(PermissionError) as e:
        lector.leer_adjunto({"clave": "a.pdf"})
    assert e.value.errno == errno.EACCES


def test_other_s3_error_is_outage():
    err = _s3("InternalError")
    with LectorObjetos(cliente=_Cliente({}, err)) as lector, pytest.raises(OSError) as e:
        lector.leer_adjunto({"clave": "a.pdf"})
    assert e.value.errno is None


def test_endpoint_down_is_outage():
    err = urllib3.exceptions.MaxRetryError(None, "/codice-v2/a.pdf")
    with LectorObjetos(cliente=_Cliente({}, err)) as lector, pytest.raises(OSError) as e:
        lector.leer_adjunto({"clave": "a.pdf"})
    assert e.value.errno is None


@pytest.mark.parametrize("clave", ["../x.pdf", "/abs.pdf", "a\x00b", ""])
def test_rejects_bad_keys(clave):
    c = _Cliente({})
    with LectorObjetos(cliente=c) as lector, pytest.raises(ValueError):
        lector.leer_adjunto({"clave": clave})
    assert c.pedidos == []


def test_missing_access_key(monkeypatch):
    monkeypatch.setattr(settings, "minio_access_key", None)
    with pytest.raises(RuntimeError, match="MINIO_ACCESS_KEY"), LectorObjetos():
        pass


def test_lector_para_by_source():
    assert isinstance(lector_para(FUENTE_V2), LectorObjetos)
    assert isinstance(lector_para("codice"), LectorEscaneos)


def test_missing_bucket_is_permanent():
    with LectorObjetos(cliente=_Cliente({}, _s3("NoSuchBucket"))) as lector:
        with pytest.raises(FileNotFoundError) as e:
            lector.leer_adjunto({"clave": "a.pdf"})
    assert e.value.errno == errno.ENOENT


def test_oversized_object_rejected_and_released(monkeypatch):
    monkeypatch.setattr(settings, "documento_max_bytes", 8)
    c = _Cliente({"a.pdf": b"x" * 9})
    with LectorObjetos(cliente=c) as lector, pytest.raises(ValueError, match="tamaño máximo"):
        lector.leer_adjunto({"clave": "a.pdf"})
    assert c.resp.cerrado and c.resp.liberado


def test_object_at_limit_is_read(monkeypatch):
    monkeypatch.setattr(settings, "documento_max_bytes", 8)
    with LectorObjetos(cliente=_Cliente({"a.pdf": b"x" * 8})) as lector:
        assert lector.leer_adjunto({"clave": "a.pdf"}) == b"x" * 8


def test_read_failure_is_outage_and_releases():
    c = _Cliente({"a.pdf": urllib3.exceptions.ProtocolError("cut")})
    with LectorObjetos(cliente=c) as lector, pytest.raises(OSError) as e:
        lector.leer_adjunto({"clave": "a.pdf"})
    assert e.value.errno is None
    assert c.resp.cerrado and c.resp.liberado
