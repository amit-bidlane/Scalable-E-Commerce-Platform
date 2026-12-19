import math
import time

from fastapi import Request
from fastapi.responses import JSONResponse
from redis.exceptions import RedisError
from slowapi import Limiter
from slowapi.errors import RateLimitExceeded
from slowapi.util import get_remote_address

from app.core.config import settings

# The longest one Redis operation waits to connect, and again for each answer. The limiter's Redis calls are
# synchronous inside async routes, so a waiting call holds up the event loop.
REDIS_CONNECT_TIMEOUT_SECONDS = 0.25
REDIS_TIMEOUT_SECONDS = 0.25

# Counters are kept in Redis. While Redis does not answer, the same limits are counted in this process's memory.
limiter = Limiter(
    key_func=get_remote_address,
    default_limits=[],
    storage_uri=settings.redis_url,
    storage_options={
        "socket_connect_timeout": REDIS_CONNECT_TIMEOUT_SECONDS,
        "socket_timeout": REDIS_TIMEOUT_SECONDS,
    },
    in_memory_fallback_enabled=True,
)
public_rate_limit = f"{settings.rate_limit_per_minute}/minute"
refresh_rate_limit = "30/minute"


def auth_rate_limit() -> str:
    """The limit of login and register. slowapi calls this on every request."""
    return f"{settings.auth_rate_limit_per_minute}/minute"


def _seconds_left(request: Request) -> int:
    """Whole seconds left in the window of the refused request, at least 1."""
    limit, key_parts = request.state.view_rate_limit
    try:
        # limiter.limiter is the in-memory one while Redis is down, which is where the request was counted.
        reset_at = limiter.limiter.get_window_stats(limit, *key_parts).reset_time
    except RedisError:
        return 60  # Redis failed after refusing the request: the longest a window can be
    return max(1, math.ceil(reset_at - time.time()))


def _too_many_requests(request: Request, exc: RateLimitExceeded) -> JSONResponse:
    return JSONResponse(
        {"detail": "Too many requests. Try again later."},
        status_code=429,
        headers={"Retry-After": str(_seconds_left(request))},
    )


def setup_rate_limiter(app) -> None:
    app.state.limiter = limiter
    app.add_exception_handler(RateLimitExceeded, _too_many_requests)
