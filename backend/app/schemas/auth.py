import uuid

from pydantic import BaseModel, ConfigDict, Field

from app.models.base import Rol


class LoginIn(BaseModel):
    # Plain str: EmailStr rejects internal domains such as .local used by the ministry.
    email: str = Field(min_length=3, max_length=254)
    password: str = Field(min_length=1, max_length=256)


class UsuarioOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    email: str
    nombre: str
    rol: Rol


class ActivarIn(BaseModel):
    token: str = Field(min_length=20, max_length=200)
    password: str = Field(min_length=8, max_length=256)


class CambiarPasswordIn(BaseModel):
    actual: str = Field(min_length=1, max_length=256)
    nueva: str = Field(min_length=8, max_length=256)
