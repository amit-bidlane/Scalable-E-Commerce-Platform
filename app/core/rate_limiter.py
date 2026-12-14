from slowapi import Limiter, _rate_limit_exceeded_handler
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


def setup_rate_limiter(app) -> None:
    app.state.limiter = limiter
    app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
