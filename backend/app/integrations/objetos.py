"""Read-only MinIO (S3) access to CÓDICE v2 files: only get_object is called (rule 6)."""

import errno

import urllib3
from minio import Minio
from minio.error import S3Error

from app.core.config import settings
from app.services.salud import medir


def _validar_clave(clave: str) -> str:
    if not clave or clave.startswith("/") or ".." in clave or "\x00" in clave:
        raise ValueError("clave inválida")
    return clave


def _conectar() -> Minio:
    if not settings.minio_access_key:
        raise RuntimeError("MINIO_ACCESS_KEY no está configurada")
    return Minio(
        settings.minio_endpoint,
        access_key=settings.minio_access_key,
        secret_key=settings.minio_secret_key,
        secure=True,
        http_client=urllib3.PoolManager(
            cert_reqs="CERT_REQUIRED",
            ca_certs=settings.minio_ca_bundle,
            timeout=settings.minio_timeout,
        ),
    )


class _SinBucket(OSError):
    """The configured bucket does not exist: recorded as a failure of MinIO, not as an answer."""


class LectorObjetos:
    """Same entry point as LectorEscaneos; errors map so enriquecer._leer needs no change."""

    def __init__(self, cliente=None):
        self._cliente = cliente

    def __enter__(self):
        if self._cliente is None:
            self._cliente = _conectar()
        return self

    def __exit__(self, *exc):
        pass

    def leer_adjunto(self, adjunto: dict) -> bytes:
        clave = _validar_clave(adjunto["clave"])
        limite = settings.documento_max_bytes
        try:
            with medir("minio", ok_si=(FileNotFoundError,)):
                try:
                    resp = self._cliente.get_object(settings.minio_bucket, clave)
                    try:
                        datos = resp.read(limite + 1)
                    finally:
                        try:
                            resp.close()
                        finally:
                            resp.release_conn()
                except S3Error as e:
                    if e.code == "NoSuchKey":
                        raise FileNotFoundError(errno.ENOENT, clave) from e
                    if e.code == "NoSuchBucket":
                        raise _SinBucket(f"S3Error: NoSuchBucket ({settings.minio_bucket})") from e
                    if e.code == "AccessDenied":
                        raise PermissionError(errno.EACCES, clave) from e
                    raise OSError(f"{type(e).__name__}: {e}") from e
                except Exception as e:
                    raise OSError(f"{type(e).__name__}: {e}") from e
        except _SinBucket as e:
            # For the reader it stays a file that is not there; Integraciones got the failure:
            # with a wrong MINIO_BUCKET no attachment can be read (B5-31).
            raise FileNotFoundError(errno.ENOENT, clave) from e
        if len(datos) > limite:
            raise ValueError("El archivo supera el tamaño máximo permitido")
        return datos
