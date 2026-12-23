"""Rate limiter: counters in Redis, an in-memory fallback, and no limiter work on undecorated routes.

Login and register allow 10 a minute (AUTH_RATE_LIMIT_PER_MINUTE), refresh, logout and logout-all 30, the Google
routes and the product search use settings.rate_limit_per_minute. The routes' services are stubbed, so no Postgres
is used. Redis is the throwaway one from TEST_REDIS_URL; the autouse fixture in conftest.py clears its limiter keys
and the fallback state before every test.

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
from redis.exceptions import RedisError

from app.core.cache import invalidate_product_cache, redis_cache
from app.core.config import settings
from app.core.rate_limiter import limiter
from app.dependencies import get_current_user
from app.main import app
from app.models.user import User, UserRole
from tests.test_regressions import REDIS_URL

LIMIT = 10  # login and register: the default of AUTH_RATE_LIMIT_PER_MINUTE
REFRESH_LIMIT = 30
PUBLIC_LIMIT = settings.rate_limit_per_minute  # the Google routes and the product search
IP = "203.0.113.10"  # documentation address ranges
OTHER_IP = "203.0.113.20"
LOGIN = "/api/v1/auth/login"
REGISTER = "/api/v1/auth/register"
REFRESH = "/api/v1/auth/refresh"
LOGOUT = "/api/v1/auth/logout"
LOGOUT_ALL = "/api/v1/auth/logout-all"
GOOGLE_LOGIN = "/api/v1/auth/google/login"
GOOGLE_CALLBACK = "/api/v1/auth/google/callback"
SEARCH = "/api/v1/products/search"
WEBHOOK = "/api/v1/payments/webhooks/razorpay"
TOO_MANY = {"detail": "Too many requests. Try again later."}


def limiter_key(path: str, limit: int) -> str:
    return f"LIMITS:LIMITER/{IP}/{path}/{limit}/1/minute"


LOGIN_KEY = limiter_key(LOGIN, LIMIT)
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

    async def register_user(payload, session):
        return user

    async def refresh_access_token(refresh_token, session):
        return {"access_token": "access", "refresh_token": "refresh", "token_type": "bearer"}

    async def revoke_refresh_token(refresh_token, session):
        return None

    async def revoke_all_refresh_tokens(user_id, session):
        return None

    async def issue_token_pair(user, session):
        return {"access_token": "access", "refresh_token": "refresh", "token_type": "bearer"}

    async def search_products(**kwargs):
        return []

    monkeypatch.setattr("app.api.routes.auth.authenticate_user", authenticate_user)
    monkeypatch.setattr("app.api.routes.auth.register_user", register_user)
    monkeypatch.setattr("app.api.routes.auth.refresh_access_token", refresh_access_token)
    monkeypatch.setattr("app.api.routes.auth.revoke_refresh_token", revoke_refresh_token)
    monkeypatch.setattr("app.api.routes.auth.revoke_all_refresh_tokens", revoke_all_refresh_tokens)
    monkeypatch.setattr("app.api.routes.auth.issue_token_pair", issue_token_pair)
    monkeypatch.setattr("app.api.routes.auth.build_google_authorization_url", lambda: ("https://example.com", "state"))
    monkeypatch.setattr("app.api.routes.auth.exchange_google_code", lambda code, state: {"message": "ok"})
    monkeypatch.setattr("app.api.routes.products._search_products", search_products)
    monkeypatch.setattr("app.api.routes.orders.process_payment_webhook", process_payment_webhook)
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: user)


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


async def send(client: AsyncClient, path: str):
    """One request to a limited route, with a body the route accepts."""
    if path == LOGIN:
        return await client.post(path, data={"username": "a@example.com", "password": "Password123"})
    if path == REGISTER:
        return await client.post(path, json={"email": "a@example.com", "password": "Password123"})
    if path == REFRESH:
        return await client.post(path, json={"refresh_token": "a-refresh-token"})
    if path == LOGOUT:
        return await client.post(path, json={"refresh_token": "a-refresh-token"})
    if path == LOGOUT_ALL:
        return await client.post(path)
    if path == GOOGLE_CALLBACK:
        return await client.post(path, json={"code": "code", "state": "state"})
    return await client.get(path)


async def statuses_of(client: AsyncClient, path: str, count: int) -> list[int]:
    statuses = []
    for _ in range(count):
        statuses.append((await send(client, path)).status_code)
        if statuses[-1] >= 500:
            break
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
        statuses = [await webhook(client) for _ in range(PUBLIC_LIMIT + 1)]

    assert statuses == [200] * (PUBLIC_LIMIT + 1)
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


# ------------------------------------------------------------- per-route limits


@pytest.mark.parametrize(
    ("path", "ok", "limit"),
    [
        (LOGIN, 200, LIMIT),
        (REGISTER, 201, LIMIT),
        (REFRESH, 200, REFRESH_LIMIT),
        (LOGOUT, 204, REFRESH_LIMIT),
        (LOGOUT_ALL, 204, REFRESH_LIMIT),
    ],
    ids=["login", "register", "refresh", "logout", "logout-all"],
)
async def test_an_auth_route_refuses_past_its_limit_until_the_window_ends(store, path, ok, limit) -> None:
    async with client_for() as client:
        assert await statuses_of(client, path, limit) == [ok] * limit
        refused = await send(client, path)
        assert refused.status_code == 429
        assert refused.json() == TOO_MANY
        assert 1 <= int(refused.headers["retry-after"]) <= 60

        await store.pexpire(limiter_key(path, limit), 0)

        assert (await send(client, path)).status_code == ok


async def test_refresh_still_works_when_the_login_allowance_is_used_up() -> None:
    async with client_for() as client:
        assert await logins(client, LIMIT) == [200] * LIMIT
        assert await login(client) == 429
        assert (await send(client, REFRESH)).status_code == 200


async def test_the_auth_limit_is_read_from_the_setting(monkeypatch) -> None:
    assert "auth_rate_limit_per_minute" in type(settings).model_fields, "there is no auth_rate_limit_per_minute setting"
    monkeypatch.setattr(settings, "auth_rate_limit_per_minute", 3)

    async with client_for() as client:
        assert await statuses_of(client, LOGIN, 4) == [200] * 3 + [429]
        assert await statuses_of(client, REGISTER, 4) == [201] * 3 + [429]
        assert await statuses_of(client, REFRESH, 4) == [200] * 4  # refresh does not follow the setting


# Redis reports 0 seconds for 499 ms, so this case checks the minimum of 1.
@pytest.mark.parametrize(
    ("milliseconds", "expected"), [(30_000, {"29", "30"}), (499, {"1"})], ids=["time left", "at least one"]
)
async def test_retry_after_is_the_time_left_in_the_window(store, milliseconds, expected) -> None:
    async with client_for() as client:
        assert await logins(client, LIMIT) == [200] * LIMIT
        await store.pexpire(LOGIN_KEY, milliseconds)
        refused = await send(client, LOGIN)

    assert refused.status_code == 429
    assert refused.headers.get("retry-after") in expected


async def test_retry_after_is_60_when_redis_fails_while_it_is_read(store, monkeypatch) -> None:
    def unreachable(key):
        raise RedisError("gone")

    async with client_for() as client:
        assert await logins(client, LIMIT) == [200] * LIMIT
        await store.pexpire(LOGIN_KEY, 30_000)
        monkeypatch.setattr(limiter._storage, "get_expiry", unreachable)
        refused = await send(client, LOGIN)

    assert refused.status_code == 429
    assert refused.headers.get("retry-after") == "60"


async def test_retry_after_during_an_outage_comes_from_the_memory_window(monkeypatch) -> None:
    point_limiter_at(monkeypatch, closed_port())

    async with client_for() as client:
        assert await logins(client, LIMIT) == [200] * LIMIT
        expirations = limiter._fallback_storage.expirations
        for name in list(expirations):
            expirations[name] = time.time() + 5  # five seconds left in the in-memory window
        refused = await send(client, LOGIN)

    assert refused.status_code == 429
    assert refused.headers.get("retry-after") in {"4", "5"}


@pytest.mark.parametrize(
    "path", [GOOGLE_LOGIN, GOOGLE_CALLBACK, SEARCH], ids=["google_login", "google_callback", "search"]
)
async def test_google_and_search_keep_the_public_limit(path) -> None:
    async with client_for() as client:
        assert await statuses_of(client, path, PUBLIC_LIMIT + 1) == [200] * PUBLIC_LIMIT + [429]


async def test_a_429_on_a_public_route_has_the_new_body_and_retry_after() -> None:
    async with client_for() as client:
        assert await statuses_of(client, SEARCH, PUBLIC_LIMIT) == [200] * PUBLIC_LIMIT
        refused = await send(client, SEARCH)

    assert refused.status_code == 429
    assert refused.json() == TOO_MANY
    assert 1 <= int(refused.headers["retry-after"]) <= 60
