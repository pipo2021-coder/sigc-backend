from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.llm import contactos_para
from app.api.deps import get_current_user
from app.core.db import get_session
from app.models import Usuario
from app.services import palancas

router = APIRouter(prefix="/palancas", tags=["palancas"])


@router.get("")
async def listar(
    departamento: str | None = None,
    sector: str | None = None,
    traba: list[str] | None = Query(None),
    solo_afines: bool = False,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(get_current_user),
):
    datos = await palancas.listar(
        session,
        user,
        departamento=departamento,
        sector=sector,
        trabas=traba,
        solo_afines=solo_afines,
        limit=limit,
        offset=offset,
    )
    return contactos_para(user.rol, datos)  # rule 3 (B2-01): case titles
