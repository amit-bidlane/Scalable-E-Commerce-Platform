import os
import time
from collections.abc import Mapping
from urllib.parse import urlsplit


LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


def resolve_test_env(env: Mapping[str, str]) -> dict[str, str]:
    """Build the POSTGRES_* and REDIS_URL values from TEST_*, so the app itself uses the test databases.

    Outside CI these are refused: the default ports (5432, 6379), which belong to the dev containers;
    a Postgres or Redis host that is not local; and a database name without "test" in it, because
    the regression tests run DROP SCHEMA on that database.
    """
    expected = {
        "POSTGRES_SERVER": env.get("TEST_PG_HOST", "localhost"),
        "POSTGRES_PORT": env.get("TEST_PG_PORT", "5432"),
        "POSTGRES_USER": env.get("TEST_PG_USER", "postgres"),
        "POSTGRES_PASSWORD": env.get("TEST_PG_PASSWORD", "postgres"),
        "POSTGRES_DB": env.get("TEST_PG_DB", "ecommerce_test"),
        "REDIS_URL": env.get("TEST_REDIS_URL", "redis://localhost:6379/5"),
    }
    if not env.get("CI"):
        problems = []
        redis = urlsplit(expected["REDIS_URL"])
        if int(expected["POSTGRES_PORT"]) == 5432:
            problems.append("TEST_PG_PORT is the default Postgres port 5432")
        if (redis.port or 6379) == 6379:
            problems.append("TEST_REDIS_URL uses the default Redis port 6379")
        if expected["POSTGRES_SERVER"] not in LOCAL_HOSTS:
            problems.append("TEST_PG_HOST is not a local host")
        if redis.hostname not in LOCAL_HOSTS:
            problems.append("TEST_REDIS_URL host is not a local host")
        if "test" not in expected["POSTGRES_DB"].lower():
            problems.append('TEST_PG_DB does not contain "test"')
        if problems:
            raise RuntimeError(
                "Refusing to run the tests: " + "; ".join(problems)
                + ". Set TEST_PG_PORT and TEST_REDIS_URL to your throwaway containers, for example "
                "TEST_PG_PORT=55432 and TEST_REDIS_URL=redis://localhost:56379/5, with a local host and a "
                'database name that contains "test". Only CI (the CI variable is set) may use 5432/6379.'
            )
    return expected


def check_settings_match(expected: Mapping[str, str], settings) -> None:
    """Fail if the loaded app settings point anywhere other than the TEST_* databases."""
    resolved = {
        "POSTGRES_SERVER": settings.postgres_server,
        "POSTGRES_PORT": settings.postgres_port,
        "POSTGRES_DB": settings.postgres_db,
        "REDIS_URL": settings.redis_url,
    }
    wrong = [name for name, value in resolved.items() if str(value) != expected[name]]
    if wrong:
        raise RuntimeError(
            "The app settings do not match the TEST_* values for: " + ", ".join(wrong)
            + ". The app would not use the test Postgres and Redis."
        )


# Dummy provider and Google settings. They are assigned, not defaulted, so a value from .env or the shell
# never reaches a test. A real key could not be sent anywhere anyway: see block_real_provider_calls below.
DUMMY_PROVIDER_ENV = {
    "RAZORPAY_KEY_ID": "rzp_test_dummy",
    "RAZORPAY_KEY_SECRET": "dummy-razorpay-secret",
    "RAZORPAY_WEBHOOK_SECRET": "dummy-razorpay-webhook-secret",
    "STRIPE_SECRET_KEY": "sk_test_dummy",
    "STRIPE_PUBLISHABLE_KEY": "pk_test_dummy",
    "STRIPE_WEBHOOK_SECRET": "whsec_dummy",
    "GOOGLE_CLIENT_ID": "dummy-google-client-id",
    "GOOGLE_CLIENT_SECRET": "dummy-google-client-secret",
    "PAYMENT_PROVIDER": "razorpay",
    "PAYMENT_CURRENCY": "INR",
}

# This must run before `app` is imported, because the app reads its settings at import time.
_expected_env = resolve_test_env(os.environ)
os.environ.update(_expected_env)
os.environ.update(DUMMY_PROVIDER_ENV)

import pytest  # noqa: E402
import razorpay  # noqa: E402
import stripe  # noqa: E402
from httpx import ASGITransport, AsyncClient  # noqa: E402
from limits.storage import RedisStorage  # noqa: E402
from redis.asyncio import Redis  # noqa: E402

from app.core.cache import redis_cache  # noqa: E402
from app.core.config import settings  # noqa: E402
from app.core.messaging import rabbitmq_client  # noqa: E402
from app.core.rate_limiter import limiter  # noqa: E402
from app.main import app  # noqa: E402
from app.db.base import Base  # noqa: E402
from sqlalchemy import DDL, event, text  # noqa: E402
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine  # noqa: E402

check_settings_match(_expected_env, settings)

# The product search indexes need the pg_trgm extension, and the database fixture runs DROP SCHEMA public
# CASCADE, which drops it. So it is created again before every create_all. Production gets it from the
# migration; this hook is for the tests only.
event.listen(Base.metadata, "before_create", DDL("CREATE EXTENSION IF NOT EXISTS pg_trgm"))


def _refuse_real_provider_call(*args, **kwargs):
    raise AssertionError(
        "A real provider call was attempted in a test. Patch the app's own helper "
        "(for example payments._create_provider_order) instead."
    )


@pytest.fixture(autouse=True)
def block_real_provider_calls(monkeypatch):
    monkeypatch.setattr(razorpay, "Client", _refuse_real_provider_call)
    monkeypatch.setattr(stripe.PaymentIntent, "create", _refuse_real_provider_call)
    monkeypatch.setattr(stripe.PaymentIntent, "retrieve", _refuse_real_provider_call)


def _check_limiter_redis(storage) -> None:
    """limiter.reset() deletes every LIMITS:* key on the limiter's Redis, so refuse any Redis but the test one."""
    kwargs = storage.storage.connection_pool.connection_kwargs
    actual = (kwargs.get("host"), kwargs.get("port"), kwargs.get("db"))
    expected = ("localhost", 45379, 5)
    if os.environ.get("CI"):  # CI's own throwaway service, see resolve_test_env
        url = urlsplit(_expected_env["REDIS_URL"])
        expected = (url.hostname, url.port, int(url.path.lstrip("/")))
    assert actual == expected, f"limiter.reset() refused: the limiter's Redis is {actual}, expected {expected}"


@pytest.fixture(autouse=True)
def reset_rate_limiter():
    """The limiter keeps its counters for the whole pytest process (in Redis they even outlive it), and every
    test that registers a user hits it from the same IP. Without this, the registrations of earlier tests count
    against later ones and they fail with 429 once the suite is big enough. The limiter stays enabled."""
    # What a fallback leaves behind: the "Redis is dead" flag, the probe delay and the in-memory counters.
    limiter._storage_dead = False
    limiter._Limiter__check_backend_count = 0
    limiter._Limiter__last_check_backend = time.time()
    if limiter._fallback_limiter is not None:
        limiter._fallback_storage.reset()
    if isinstance(limiter._storage, RedisStorage):
        _check_limiter_redis(limiter._storage)
        if not limiter._storage.check():
            return  # Redis is down, so nothing was counted there, and reset() would raise
    limiter.reset()


@pytest.fixture(autouse=True)
def stub_external_infra(monkeypatch):
    async def noop():
        return None

    monkeypatch.setattr(redis_cache, "connect", noop)
    monkeypatch.setattr(redis_cache, "close", noop)
    monkeypatch.setattr(rabbitmq_client, "connect", noop)
    monkeypatch.setattr(rabbitmq_client, "close", noop)
    yield
    app.dependency_overrides.clear()


@pytest.fixture
def as_admin():
    """Act as an admin. conftest.py clears app.dependency_overrides after every test."""
    from app.dependencies import get_current_user
    from app.main import app
    from app.models.user import User, UserRole

    async def admin():
        return User(id=1, email="admin@example.com", hashed_password="x", role=UserRole.ADMIN)

    app.dependency_overrides[get_current_user] = admin


@pytest.fixture
async def engine():
    import app.models  # noqa: F401  (registers all tables on Base.metadata)
    from app.db.base import Base

    eng = create_async_engine(
        f"postgresql+asyncpg://{_expected_env['POSTGRES_USER']}:{_expected_env['POSTGRES_PASSWORD']}"
        f"@{_expected_env['POSTGRES_SERVER']}:{_expected_env['POSTGRES_PORT']}/{_expected_env['POSTGRES_DB']}"
    )
    async with eng.begin() as conn:
        await conn.execute(text("DROP SCHEMA public CASCADE"))
        await conn.execute(text("CREATE SCHEMA public"))
        await conn.run_sync(Base.metadata.create_all)
    yield eng
    await eng.dispose()


@pytest.fixture
def maker(engine):
    return async_sessionmaker(engine, expire_on_commit=False)


@pytest.fixture
async def client(engine, maker):
    from app.db.session import get_db_session
    from app.main import app

    async def override():
        async with maker() as session:
            yield session

    app.dependency_overrides[get_db_session] = override
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://testserver") as c:
        yield c
    app.dependency_overrides.pop(get_db_session, None)


@pytest.fixture
async def live_redis():
    """Connect the app's cache object to a real Redis (the default test setup stubs it)."""
    from app.core.cache import redis_cache

    redis = Redis.from_url(_expected_env["REDIS_URL"], encoding="utf-8", decode_responses=True)
    await redis.flushdb()
    previous = redis_cache._client
    redis_cache._client = redis
    yield redis
    redis_cache._client = previous
    await redis.flushdb()
    await redis.aclose()


@pytest.fixture
def published(monkeypatch):
    """Collect the messages the app would publish to RabbitMQ."""
    from app.core.messaging import rabbitmq_client

    messages = []

    async def fake_publish(message):
        messages.append(message)

    monkeypatch.setattr(rabbitmq_client, "publish", fake_publish)
    return messages


WEBHOOK_SECRET = "whsec_regression_test"


@pytest.fixture
def webhook_secret(monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "razorpay_webhook_secret", WEBHOOK_SECRET)


class FakeProvider:
    """Stands in for payments._create_provider_order. Records what it was asked to charge."""

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.error: Exception | None = None

    def __call__(self, *, provider: str, order) -> dict:
        if self.error is not None:
            raise self.error
        self.calls.append({"provider": provider, "order_id": order.id, "amount": order.total_amount})
        response = {"provider_order_id": f"order_fake_{order.id}"}
        if provider == "razorpay":
            # Like the real _create_razorpay_order, so a replay (built from the stored order) matches this.
            response["razorpay_key_id"] = settings.razorpay_key_id
        return response


@pytest.fixture
def provider(monkeypatch) -> FakeProvider:
    from app.services import payments

    fake = FakeProvider()
    monkeypatch.setattr(payments, "_create_provider_order", fake)
    return fake
