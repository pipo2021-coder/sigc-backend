import enum
import uuid
from datetime import datetime

from sqlalchemy import DateTime, Enum, MetaData, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from app.core.dates import ahora

NAMING = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING)


def pg_enum(enum_cls: type[enum.Enum]) -> Enum:
    return Enum(
        enum_cls,
        name=enum_cls.__name__.lower(),
        values_callable=lambda e: [m.value for m in e],
    )


class Origen(enum.StrEnum):
    simat = "simat"
    prisma = "prisma"
    codice = "codice"
    manual = "manual"
    ia = "ia"
    abc = "abc"


class Calidad(enum.StrEnum):
    original = "original"
    corregido_ia = "corregido_ia"
    validado = "validado"


class Alcance(enum.StrEnum):
    municipal = "municipal"
    departamental = "departamental"
    nacional = "nacional"


class Rol(enum.StrEnum):
    admin = "admin"
    analista = "analista"
    autoridad = "autoridad"
    entidad = "entidad"
    consulta = "consulta"
    pantalla = "pantalla"  # read-only crisis-room TV login


class IdMixin:
    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=func.gen_random_uuid(),
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), default=ahora
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), default=ahora, onupdate=ahora
    )


class OrigenMixin:
    origen: Mapped[Origen] = mapped_column(pg_enum(Origen))
    calidad: Mapped[Calidad] = mapped_column(pg_enum(Calidad), default=Calidad.original)
