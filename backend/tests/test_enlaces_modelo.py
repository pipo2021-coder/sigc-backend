import pytest
from sqlalchemy.exc import IntegrityError

from app.models.base import Rol


async def test_liaison_without_unit_is_rejected(make_user):
    with pytest.raises(IntegrityError):
        await make_user(Rol.entidad)  # no entidad_id


async def test_liaison_with_unit_is_accepted(make_user, institucion):
    user = await make_user(Rol.entidad, entidad_id=institucion.id)
    assert user.entidad_id == institucion.id
