import hashlib
import logging
from typing import Optional

import redis as redis_lib
from fastapi import Depends, HTTPException, Request, status

from app.auth import get_current_user
from app.cache import cache
from app.config import settings
from app.models import User

logger = logging.getLogger(__name__)

# Redis failures are logged and bypassed (fail-open) so the cache server is
# never a hard dependency of the API.


def _hit(key: str, window: int) -> tuple[int, int]:
    """Count one event in a fixed window. Returns (count, seconds until reset).

    SET NX EX creates the key with its expiry in one step, and INCR keeps the
    TTL, so the key can never be left behind without an expiry.
    """
    pipe = cache.pipeline(transaction=True)
    pipe.set(key, 0, ex=window, nx=True)
    pipe.incr(key)
    pipe.ttl(key)
    _, count, ttl = pipe.execute()
    return int(count), int(ttl) if ttl and ttl > 0 else window


def _too_many(limit: int, window: int, retry_after: int, what: str) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        detail=f"Too many {what}: {limit} allowed per {window}s. Try again in {retry_after}s.",
        headers={"Retry-After": str(retry_after)},
    )


def check_rate_limit(current_user: User = Depends(get_current_user)) -> None:
    """FastAPI dependency that enforces a per-user fixed-window rate limit on /ask."""
    limit = settings.RATE_LIMIT_REQUESTS
    window = settings.RATE_LIMIT_WINDOW_SECONDS
    try:
        count, retry_after = _hit(f"rate_limit:ask:{current_user.id}", window)
    except redis_lib.RedisError as e:
        logger.warning("Rate limiter Redis error (bypassing): %s", e)
        return
    if count > limit:
        raise _too_many(limit, window, retry_after, "requests")


# ---------------------------------------------------------------------------
# Failed-login throttling
# ---------------------------------------------------------------------------

def login_throttle_key(request: Request, email: str) -> str:
    client_ip = request.client.host if request.client else "unknown"
    digest = hashlib.sha256(f"{client_ip}|{email.strip().lower()}".encode()).hexdigest()[:32]
    return f"rate_limit:login:{digest}"


def check_login_allowed(key: str) -> None:
    """Reject the attempt if this client + email has too many recent failures."""
    limit = settings.LOGIN_RATE_LIMIT_ATTEMPTS
    window = settings.LOGIN_RATE_LIMIT_WINDOW_SECONDS
    try:
        failures: Optional[bytes] = cache.get(key)
        if failures is not None and int(failures) >= limit:
            ttl = cache.ttl(key)
            raise _too_many(limit, window, ttl if ttl and ttl > 0 else window, "failed login attempts")
    except redis_lib.RedisError as e:
        logger.warning("Login throttle Redis error (bypassing): %s", e)


def record_failed_login(key: str) -> None:
    try:
        _hit(key, settings.LOGIN_RATE_LIMIT_WINDOW_SECONDS)
    except redis_lib.RedisError as e:
        logger.warning("Login throttle Redis error (bypassing): %s", e)


def clear_failed_logins(key: str) -> None:
    try:
        cache.delete(key)
    except redis_lib.RedisError as e:
        logger.warning("Login throttle Redis error (bypassing): %s", e)
