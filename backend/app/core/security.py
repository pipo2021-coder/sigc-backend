import secrets
import uuid

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerifyMismatchError
from fastapi import Response
from redis.asyncio import Redis

from app.core.config import settings

_hasher = PasswordHasher()
# Verified against unknown emails so response time does not reveal which accounts exist.
_DUMMY_HASH = _hasher.hash(secrets.token_urlsafe(16))

redis = Redis.from_url(settings.redis_url, decode_responses=True)


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(password_hash: str | None, password: str) -> bool:
    try:
        return _hasher.verify(password_hash or _DUMMY_HASH, password) and password_hash is not None
    except (VerifyMismatchError, InvalidHashError):
        return False


def needs_rehash(password_hash: str) -> bool:
    return _hasher.check_needs_rehash(password_hash)


def _key(token: str) -> str:
    return f"session:{token}"


def _set_key(user_id: uuid.UUID | str) -> str:
    return f"sesiones:{user_id}"


async def _tocar_conjunto(user_id: uuid.UUID | str) -> None:
    # The per-user set outlives its longest session (kept alive by every create/renew).
    ttl = max(settings.session_ttl_minutes, settings.session_ttl_pantalla_minutes)
    await redis.expire(_set_key(user_id), ttl * 60 + 3600)


async def create_session(user_id: uuid.UUID, ttl_minutes: int | None = None) -> str:
    token = secrets.token_urlsafe(32)
    ttl = ttl_minutes or settings.session_ttl_minutes
    await redis.set(_key(token), str(user_id), ex=ttl * 60)
    await redis.sadd(_set_key(user_id), token)
    await _tocar_conjunto(user_id)
    return token


async def revoke_sessions(user_id: uuid.UUID, except_token: str | None = None) -> None:
    """Kills every session of the user (shortcut: sessions opened before this set existed are
    not in it and die with their TTL, at most the session lifetime after the deploy)."""
    tokens = [t for t in await redis.smembers(_set_key(user_id)) if t != except_token]
    if tokens:
        await redis.delete(*[_key(t) for t in tokens])
        await redis.srem(_set_key(user_id), *tokens)


async def get_session_user_id(token: str) -> uuid.UUID | None:
    value = await redis.get(_key(token))
    return uuid.UUID(value) if value else None


async def renew_session_if_half_spent(token: str, ttl_minutes: int) -> bool:
    """Extends a session back to its full TTL once less than half remains; True if it did."""
    if 0 <= await redis.ttl(_key(token)) < ttl_minutes * 30:
        renovada = bool(await redis.expire(_key(token), ttl_minutes * 60))
        if renovada and (dueno := await redis.get(_key(token))):
            await _tocar_conjunto(dueno)
        return renovada
    return False


def set_session_cookie(response: Response, token: str, ttl_minutes: int) -> None:
    response.set_cookie(
        settings.session_cookie,
        token,
        max_age=ttl_minutes * 60,
        httponly=True,
        secure=settings.cookie_secure,
        samesite="lax",
        path="/",
    )


async def delete_session(token: str) -> None:
    if dueno := await redis.get(_key(token)):
        await redis.srem(_set_key(dueno), token)
    await redis.delete(_key(token))
