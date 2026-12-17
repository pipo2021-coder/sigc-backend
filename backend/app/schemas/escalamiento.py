import re
import uuid
from typing import Annotated

from pydantic import AfterValidator, BaseModel, Field

from app.models.cargo import NivelCargo


def _whatsapp(v: str | None) -> str | None:
    """Digits only with the country code (an optional leading '+' is dropped); '' clears it."""
    if not v:
        return None
    if not re.fullmatch(r"\+?\d{10,15}", v):
        raise ValueError("WhatsApp: solo dígitos con código de país (10 a 15 dígitos).")
    return v.removeprefix("+")


Whatsapp = Annotated[str | None, AfterValidator(_whatsapp)]


class AtenderIn(BaseModel):
    situacion: str = Field(min_length=10, max_length=2000)


class CargoIn(BaseModel):
    nombre: str = Field(min_length=1, max_length=200)
    unidad: str | None = Field(default=None, max_length=200)
    nivel: NivelCargo
    superior_id: uuid.UUID | None = None
    whatsapp: Whatsapp = None
    email: str | None = Field(default=None, max_length=254, pattern=r"^[^@\s]+@[^@\s]+$")
    codice_oficina_id: int | None = None
    por_defecto: bool = False
    activo: bool = False


class CargoEdit(BaseModel):
    """Only the fields sent change."""

    nombre: str | None = Field(default=None, min_length=1, max_length=200)
    unidad: str | None = Field(default=None, max_length=200)
    nivel: NivelCargo | None = None
    superior_id: uuid.UUID | None = None
    whatsapp: Whatsapp = None
    email: str | None = Field(default=None, max_length=254, pattern=r"^[^@\s]+@[^@\s]+$")
    titular_nombre: str | None = Field(default=None, max_length=200)
    celular: str | None = Field(default=None, max_length=30, pattern=r"^[0-9 +()-]+$")
    interno: str | None = Field(default=None, max_length=10, pattern=r"^[0-9]+$")
    # Liaison who gets the top-of-ladder reminders for this post (falls back to the cargo).
    enlace_nombre: str | None = Field(default=None, max_length=200)
    enlace_whatsapp: Whatsapp = None
    enlace_email: str | None = Field(default=None, max_length=254, pattern=r"^[^@\s]+@[^@\s]+$")
    codice_oficina_id: int | None = None
    por_defecto: bool | None = None
    activo: bool | None = None
