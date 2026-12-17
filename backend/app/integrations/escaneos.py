"""Read-only SFTP access to the CÓDICE scans server. SIGC never writes there (project rule)."""

import re
from collections.abc import Callable

import paramiko

from app.core.config import settings
from app.integrations.codice import FUENTE_V2
from app.integrations.objetos import LectorObjetos
from app.services.salud import medir

_SUB = re.compile(r"^\d{4}_\d{2}$")
_CHUNK = 1024 * 1024


def ruta_escaneo(sub_directorio: str, nombre_archivo: str) -> str:
    if not _SUB.fullmatch(sub_directorio or ""):
        raise ValueError("sub_directorio inválido")
    if not nombre_archivo or any(c in nombre_archivo for c in "/\\\x00") or ".." in nombre_archivo:
        raise ValueError("nombre_archivo inválido")
    return f"{settings.escaneos_base}/{sub_directorio}/{nombre_archivo}"


def _conectar() -> tuple[paramiko.SSHClient, paramiko.SFTPClient]:
    with medir("escaneos"):  # a missing or invalid host key leaves its row too (B5-41)
        return _abrir()


def _abrir() -> tuple[paramiko.SSHClient, paramiko.SFTPClient]:
    if not settings.escaneos_ssh_hostkey.strip():
        raise RuntimeError("ESCANEOS_SSH_HOSTKEY no está configurada (host key obligatoria)")
    entrada = paramiko.hostkeys.HostKeyEntry.from_line(settings.escaneos_ssh_hostkey.strip())
    if entrada is None:
        raise RuntimeError("ESCANEOS_SSH_HOSTKEY no es una línea known_hosts válida")
    cliente = paramiko.SSHClient()
    cliente.get_host_keys().add(settings.escaneos_ssh_host, entrada.key.get_name(), entrada.key)
    cliente.set_missing_host_key_policy(paramiko.RejectPolicy())
    t = settings.escaneos_timeout
    try:
        cliente.connect(
            settings.escaneos_ssh_host,
            username=settings.escaneos_ssh_user,
            pkey=paramiko.Ed25519Key.from_private_key_file(settings.escaneos_ssh_key),
            allow_agent=False,
            look_for_keys=False,
            timeout=t,
            banner_timeout=t,
            auth_timeout=t,
        )
        sftp = cliente.open_sftp()
        sftp.get_channel().settimeout(t)  # a stalled read must not hang the run
        return cliente, sftp
    except Exception:
        cliente.close()
        raise


class LectorEscaneos:
    """One SSH connection per context; exposes reads only."""

    def __init__(self, sftp_factory: Callable[[], paramiko.SFTPClient] | None = None):
        self._factory = sftp_factory
        self._ssh = None
        self._sftp = None

    def __enter__(self):
        if self._factory:
            self._sftp = self._factory()
        else:
            self._ssh, self._sftp = _conectar()
        return self

    def __exit__(self, *exc):
        try:
            self._sftp.close()
        finally:
            if self._ssh:
                self._ssh.close()

    def leer(self, sub_directorio: str, nombre_archivo: str) -> bytes:
        ruta = ruta_escaneo(sub_directorio, nombre_archivo)
        limite = settings.documento_max_bytes + 1
        partes, total = [], 0
        with self._sftp.open(ruta, "rb") as f:
            while total < limite:
                trozo = f.read(min(_CHUNK, limite - total))
                if not trozo:
                    break
                partes.append(trozo)
                total += len(trozo)
        if total > settings.documento_max_bytes:
            raise ValueError("El archivo supera el tamaño máximo permitido")
        return b"".join(partes)

    def leer_adjunto(self, adjunto: dict) -> bytes:
        return self.leer(adjunto["sub_directorio"], adjunto["nombre_archivo"])


def lector_para(fuente: str):
    return LectorObjetos() if fuente == FUENTE_V2 else LectorEscaneos()
