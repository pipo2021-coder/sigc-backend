import uuid
from datetime import datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    SmallInteger,
    Text,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, IdMixin, Rol, pg_enum


class Usuario(IdMixin, Base):
    __tablename__ = "usuario"
    # Login matches emails case-insensitively, so uniqueness must too.
    __table_args__ = (
        Index("uq_usuario_email_lower", text("lower(email)"), unique=True),
        CheckConstraint(
            "rol <> 'entidad' OR entidad_id IS NOT NULL", name="ck_usuario_entidad_con_unidad"
        ),
    )
    email: Mapped[str] = mapped_column(Text)
    nombre: Mapped[str] = mapped_column(Text)
    password_hash: Mapped[str | None] = mapped_column(Text)
    rol: Mapped[Rol] = mapped_column(pg_enum(Rol))
    institucion_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("entidad.id"), index=True)
    entidad_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("entidad.id"))
    activo: Mapped[bool] = mapped_column(Boolean, default=True)
    intentos_fallidos: Mapped[int] = mapped_column(SmallInteger, default=0)
    whatsapp: Mapped[str | None] = mapped_column(Text)
    bloqueado_hasta: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
