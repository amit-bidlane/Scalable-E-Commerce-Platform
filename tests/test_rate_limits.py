"""Rate limiter: counters in Redis, an in-memory fallback, and no limiter work on undecorated routes.

The limit here is settings.rate_limit_per_minute, the one login has today. The routes' services are stubbed,
so no Postgres is used. Redis is the throwaway one from TEST_REDIS_URL; the autouse fixture in conftest.py
clears its limiter keys and the fallback state before every test.

"Unreachable" is a local port nothing listens on; "hung" is a local socket that accepts and never answers.
No test waits for a window to end: the Redis key is expired, and the in-memory storage gets a later clock.
"""

import socket
import threading
import time
from types import SimpleNamespace

import limits.storage.memory
import pytest
from httpx import ASGITransport, AsyncClient
from limits.storage import MemoryStorage, RedisStorage
from limits.strategies import FixedWindowRateLimiter
from redis.asyncio import Redis

from app.core.cache import invalidate_product_cache, redis_cache
from app.core.config import settings
from app.core.rate_limiter import limiter
from app.main import app
from app.models.user import User, UserRole
from tests.test_regressions import REDIS_URL

LIMIT = settings.rate_limit_per_minute
IP = "203.0.113.10"  # documentation address ranges
OTHER_IP = "203.0.113.20"
LOGIN = "/api/v1/auth/login"
WEBHOOK = "/api/v1/payments/webhooks/razorpay"
LOGIN_KEY = f"LIMITS:LIMITER/{IP}/{LOGIN}/{LIMIT}/1/minute"
FALLBACK_LOG = "Rate limit storage unreachable"
TIMEOUT = 0.25
RESERVED_PORTS = {5432, 6379, 45432, 45379}
HUNG_CLOSES_AFTER = 5.0


# -------------------------------------------------------------------------- helpers


@pytest.fixture(autouse=True)
def stub_services(monkeypatch):
    user = User(id=1, email="a@example.com", hashed_password="unused", role=UserRole.CUSTOMER)

    async def authenticate_user(email, password, session):
        return user

    async def process_payment_webhook(**kwargs):
        return True, "Processed."

    monkeypatch.setattr("app.api.routes.auth.authenticate_user", authenticate_user)
    monkeypatch.setattr("app.api.routes.orders.process_payment_webhook", process_payment_webhook)


@pytest.fixture
async def store():
    """A client on the test Redis, to look at what the limiter wrote."""
    redis = Redis.from_url(REDIS_URL, decode_responses=True)
    yield redis
    await redis.aclose()


def client_for(ip: str = IP) -> AsyncClient:
    transport = ASGITransport(app=app, client=(ip, 50000), raise_app_exceptions=False)
    return AsyncClient(transport=transport, base_url="http://testserver")


async def login(client: AsyncClient, **headers: str) -> int:
    form = {"username": "a@example.com", "password": "Password123"}
    return (await client.post(LOGIN, data=form, headers=headers)).status_code


async def logins(client: AsyncClient, count: int) -> list[int]:
    statuses = []
    for _ in range(count):
        statuses.append(await login(client))
        if statuses[-1] >= 500:
            break  # an error, not a limit: the remaining requests would only repeat it
    return statuses


async def webhook(client: AsyncClient) -> int:
    return (await client.post(WEBHOOK, content=b"{}")).status_code


def closed_port() -> int:
    """A local port that nothing listens on."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    assert port not in RESERVED_PORTS
    with socket.socket() as check:
        check.settimeout(0.5)
        assert check.connect_ex(("127.0.0.1", port)) != 0, f"something listens on port {port}"
    return port


@pytest.fixture
def hung_redis_port():
    """A listening socket that never answers. A connection is closed after HUNG_CLOSES_AFTER seconds, so that
    a client without a timeout gets an error and the test fails instead of hanging."""
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    listener.settimeout(0.05)
    stop = threading.Event()
    connections: list[tuple[socket.socket, float]] = []

    def serve() -> None:
        while not stop.is_set():
            try:
                connection, _ = listener.accept()
                connections.append((connection, time.monotonic()))
            except TimeoutError:
                pass
            for connection, since in connections:
                if time.monotonic() - since > HUNG_CLOSES_AFTER:
                    connection.close()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    port = listener.getsockname()[1]
    assert port not in RESERVED_PORTS
    yield port
    stop.set()
    thread.join()
    for connection, _ in connections:
        connection.close()
    listener.close()


def point_limiter_at(monkeypatch, port: int) -> RedisStorage:
    """Replace the limiter's storage with one on 127.0.0.1:port that has the app's own socket timeouts."""
    configured = {}
    if isinstance(limiter._storage, RedisStorage):
        kwargs = limiter._storage.storage.connection_pool.connection_kwargs
        configured = {k: kwargs[k] for k in ("socket_timeout", "socket_connect_timeout") if k in kwargs}
    storage = RedisStorage(f"redis://127.0.0.1:{port}/5", **configured)
    monkeypatch.setattr(limiter, "_storage", storage)
    monkeypatch.setattr(limiter, "_limiter", FixedWindowRateLimiter(storage))
    return storage


def enter_fallback(monkeypatch) -> None:
    """The state slowapi is left in after Redis failed, with the next probe of Redis already due."""
    memory = MemoryStorage()
    monkeypatch.setattr(limiter, "_fallback_storage", memory, raising=False)
    monkeypatch.setattr(limiter, "_fallback_limiter", FixedWindowRateLimiter(memory))
    monkeypatch.setattr(limiter, "_storage_dead", True)
    monkeypatch.setattr(limiter, "_Limiter__check_backend_count", 0)
    monkeypatch.setattr(limiter, "_Limiter__last_check_backend", 0.0)


def limiter_state() -> tuple:
    return (limiter._storage_dead, limiter._Limiter__check_backend_count, limiter._Limiter__last_check_backend)


# -------------------------------------------------------------- counting and keys


async def test_a_request_is_counted_in_the_test_redis(store) -> None:
    async with client_for() as client:
        assert await login(client) == 200

    assert await store.keys("LIMITS:*") == [LOGIN_KEY]  # this IP, this route, this limit
    assert await store.get(LOGIN_KEY) == "1"


async def test_the_request_after_the_limit_is_refused() -> None:
    async with client_for() as client:
        assert await logins(client, LIMIT + 1) == [200] * LIMIT + [429]


async def test_the_window_is_the_lifetime_of_the_redis_key(store) -> None:
    async with client_for() as client:
        assert await logins(client, LIMIT + 1) == [200] * LIMIT + [429]
        assert await store.get(LOGIN_KEY) == str(LIMIT + 1)
        assert 0 < await store.ttl(LOGIN_KEY) <= 60

        await store.pexpire(LOGIN_KEY, 0)  # ends the window now; nothing waits a minute

        assert await login(client) == 200


async def test_another_client_has_its_own_allowance() -> None:
    async with client_for() as first, client_for(OTHER_IP) as second:
        assert (await logins(first, LIMIT + 1))[-1] == 429
        assert await login(second) == 200


async def test_x_forwarded_for_does_not_give_a_new_allowance() -> None:
    """The app reads only the connection's address. Trusting the header is uvicorn's job
    (--forwarded-allow-ips); this test does not cover uvicorn or nginx."""
    async with client_for() as client:
        statuses = [await login(client, **{"X-Forwarded-For": f"198.51.100.{n % 250}"}) for n in range(LIMIT + 1)]

    assert statuses == [200] * LIMIT + [429]


async def test_cache_invalidation_leaves_the_limiter_counters(store, monkeypatch) -> None:
    monkeypatch.setattr(redis_cache, "_client", store)
    await store.set("products:list:::::20", "{}")
    async with client_for() as client:
        assert await login(client) == 200

    await invalidate_product_cache(redis_cache, 1)

    assert await store.get("products:list:::::20") is None
    assert await store.get(LOGIN_KEY) == "1"


@pytest.mark.parametrize("run", [1, 2])
async def test_exhausting_the_limit_does_not_leak_into_the_next_test(run) -> None:
    async with client_for() as client:
        assert await logins(client, LIMIT + 1) == [200] * LIMIT + [429]


# --------------------------------------------------------------- Redis failures


def test_the_limiter_redis_client_has_short_timeouts_and_no_retries() -> None:
    assert isinstance(limiter._storage, RedisStorage), "the limiter does not keep its counters in Redis"
    pool = limiter._storage.storage.connection_pool

    assert pool.connection_kwargs.get("socket_timeout") == TIMEOUT
    assert pool.connection_kwargs.get("socket_connect_timeout") == TIMEOUT
    assert pool.make_connection().retry._retries == 0  # does not connect


async def test_while_redis_is_unreachable_requests_are_answered_and_still_limited(monkeypatch, caplog) -> None:
    point_limiter_at(monkeypatch, closed_port())

    async with client_for() as client:
        statuses = await logins(client, LIMIT + 1)

    assert statuses == [200] * LIMIT + [429]
    assert limiter._storage_dead
    assert FALLBACK_LOG in caplog.text


async def test_a_hung_redis_does_not_hold_a_request(monkeypatch, hung_redis_port) -> None:
    """One Redis operation costs at most one connect and one read timeout (0.5 s), and the first failing
    request makes two (the count and a probe), so 1 s is the ceiling. The bound leaves twice that."""
    point_limiter_at(monkeypatch, hung_redis_port)
    monkeypatch.setattr(limiter, "_Limiter__last_check_backend", 0.0)  # the probe is due

    async with client_for() as client:
        started = time.perf_counter()
        status = await login(client)
        elapsed = time.perf_counter() - started

    assert elapsed < 2, f"the request took {elapsed:.2f} s"
    assert status == 200


async def test_counting_returns_to_redis_after_an_outage(monkeypatch, store) -> None:
    healthy_storage, healthy_limiter = limiter._storage, limiter._limiter
    point_limiter_at(monkeypatch, closed_port())

    async with client_for() as client:
        assert await login(client) == 200  # counted in memory
        assert limiter._storage_dead

        monkeypatch.setattr(limiter, "_storage", healthy_storage)
        monkeypatch.setattr(limiter, "_limiter", healthy_limiter)
        monkeypatch.setattr(limiter, "_Limiter__last_check_backend", 0.0)  # the probe delay has passed
        assert await login(client) == 200

    assert not limiter._storage_dead
    assert await store.get(LOGIN_KEY) == "1"


async def test_the_in_memory_window_ends_too(monkeypatch) -> None:
    point_limiter_at(monkeypatch, closed_port())

    async with client_for() as client:
        assert await logins(client, LIMIT + 1) == [200] * LIMIT + [429]

        later = time.time() + 61  # only the memory storage module sees this clock
        monkeypatch.setattr(limits.storage.memory, "time", SimpleNamespace(time=lambda: later))

        assert await login(client) == 200


@pytest.mark.parametrize("run", [1, 2])
async def test_the_fallback_state_does_not_leak_into_the_next_test(monkeypatch, run) -> None:
    assert not limiter._storage_dead
    point_limiter_at(monkeypatch, closed_port())

    async with client_for() as client:
        assert await logins(client, LIMIT + 1) == [200] * LIMIT + [429]

    assert limiter._storage_dead


# -------------------------------------------------------------------- webhook


async def test_the_webhook_is_never_limited(store) -> None:
    async with client_for() as client:
        statuses = [await webhook(client) for _ in range(LIMIT + 1)]

    assert statuses == [200] * (LIMIT + 1)
    assert await store.keys("LIMITS:*") == []


async def test_a_webhook_while_redis_is_unreachable_leaves_the_limiter_alone(monkeypatch, caplog) -> None:
    point_limiter_at(monkeypatch, closed_port())
    before = limiter_state()

    async with client_for() as client:
        assert await webhook(client) == 200

    assert limiter_state() == before
    assert not limiter._storage_dead
    assert FALLBACK_LOG not in caplog.text


async def test_a_webhook_during_a_fallback_does_not_probe_redis(monkeypatch, caplog) -> None:
    storage = point_limiter_at(monkeypatch, closed_port())
    enter_fallback(monkeypatch)
    probes: list[int] = []
    monkeypatch.setattr(storage, "check", lambda: probes.append(1) or False)
    before = limiter_state()

    async with client_for() as client:
        assert await webhook(client) == 200

    assert probes == []
    assert limiter_state() == before
    assert FALLBACK_LOG not in caplog.text
