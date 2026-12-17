import csv
from pathlib import Path

from sqlalchemy import Boolean, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.core.config import settings
from app.models.base import Base, IdMixin


class GrupoWhatsapp(IdMixin, Base):
    """A WhatsApp group notifications go to.
    `clave`: admin | autoridades | vm:<SIGLA> | ent:<SIGLA>.
    The JID is filled by `make grupos-whatsapp` (or by hand); without it the group is skipped."""

    __tablename__ = "grupo_whatsapp"
    clave: Mapped[str] = mapped_column(Text, unique=True)
    tipo: Mapped[str] = mapped_column(Text)  # admin | analistas | autoridades | vm | ent
    nombre: Mapped[str] = mapped_column(Text)
    jid: Mapped[str | None] = mapped_column(Text)
    activo: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")


def leer_catalogo_grupos() -> list[dict]:
    with (Path(settings.catalogs_dir) / "grupos_whatsapp.csv").open(encoding="utf-8") as f:
        return list(csv.DictReader(f))
