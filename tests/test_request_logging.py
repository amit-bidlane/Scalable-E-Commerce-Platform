"""Request ids and the JSON access log.

The tests go through the app and read what the app's own root log handler writes. Routes that only a test needs
are added to the app for that test and removed afterwards. Nothing here uses Postgres; the login stub keeps it
that way.
"""

import asyncio
import io
import json
import logging
import re

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.config import settings
from app.core.logging import ServiceNameFilter
from app.main import app
from app.models.user import User, UserRole

IP = "203.0.113.10"  # documentation address ranges
HEADER = "X-Request-ID"
GENERATED_ID = re.compile(r"[0-9a-f]{32}")
ACCESS_LOGGER = "app.access"
LOGIN = "/api/v1/auth/login"
REGISTER = "/api/v1/auth/register"
GOOGLE_CALLBACK = "/api/v1/auth/google/callback"


# -------------------------------------------------------------------------- helpers


class LogOutput:
    """What the app's root handler wrote during the test."""

    def __init__(self, buffer: io.StringIO) -> None:
        self.buffer = buffer

    @property
    def text(self) -> str:
        return self.buffer.getvalue()

    def records(self, message: str | None = None) -> list[dict]:
        records = [json.loads(line) for line in self.text.splitlines()]
        return [r for r in records if message is None or r["message"] == message]

    def access_lines(self) -> list[dict]:
        return [r for r in self.records() if r["logger"] == ACCESS_LOGGER]

    def only_access_line(self) -> dict:
        lines = self.access_lines()
        assert len(lines) == 1, f"expected 1 access line, found {len(lines)}"
        return lines[0]


@pytest.fixture
def log_output(monkeypatch):
    root = logging.getLogger()
    handler = next(h for h in root.handlers if any(isinstance(f, ServiceNameFilter) for f in h.filters))
    buffer = io.StringIO()
    monkeypatch.setattr(handler, "stream", buffer)
    # The test client logs every URL it calls, query string included. That is not the app's output.
    monkeypatch.setattr(logging.getLogger("httpx"), "disabled", True)
    level = root.level
    root.setLevel(logging.INFO)  # a local .env may set another level
    yield LogOutput(buffer)
    root.setLevel(level)


@pytest.fixture
def add_route():
    """Add a route to the app for one test."""
    added = []

    def add(path: str, endpoint) -> None:
        app.add_api_route(path, endpoint)
        added.append(app.router.routes[-1])

    yield add
    for route in added:
        app.router.routes.remove(route)


@pytest.fixture
def ok_route(add_route) -> str:
    async def ok() -> dict[str, str]:
        return {"status": "ok"}

    add_route("/test/ok", ok)
    return "/test/ok"


@pytest.fixture
def boom_route(add_route) -> str:
    async def boom() -> None:
        raise RuntimeError("boom")

    add_route("/test/boom", boom)
    return "/test/boom"


@pytest.fixture
def stub_login(monkeypatch) -> None:
    async def authenticate_user(email, password, session):
        return User(id=1, email="a@example.com", hashed_password="unused", role=UserRole.CUSTOMER)

    async def issue_token_pair(user, session):
        return {
            "access_token": "stub-access-token-9f3a",
            "refresh_token": "stub-refresh-token-9f3a",
            "token_type": "bearer",
        }

    monkeypatch.setattr("app.api.routes.auth.authenticate_user", authenticate_user)
    monkeypatch.setattr("app.api.routes.auth.issue_token_pair", issue_token_pair)


def client_for(ip: str = IP, raise_errors: bool = False) -> AsyncClient:
    transport = ASGITransport(app=app, client=(ip, 50000), raise_app_exceptions=raise_errors)
    return AsyncClient(transport=transport, base_url="http://testserver")


def assert_generated(request_id: str | None) -> None:
    assert request_id is not None, f"the response has no {HEADER} header"
    assert GENERATED_ID.fullmatch(request_id), f"not a generated id: {request_id!r}"


# ------------------------------------------------------------------- the request id


async def test_a_request_without_an_id_gets_a_generated_one() -> None:
    async with client_for() as client:
        first = (await client.get("/health")).headers.get(HEADER)
        second = (await client.get("/health")).headers.get(HEADER)

    assert_generated(first)
    assert_generated(second)
    assert first != second


@pytest.mark.parametrize("sent", ["abc-123", "a" * 64, "A.b_C-9"], ids=["short", "64 characters", "dot underscore"])
async def test_a_valid_incoming_id_is_echoed(sent) -> None:
    async with client_for() as client:
        response = await client.get("/health", headers={HEADER: sent})

    assert response.headers.get(HEADER) == sent


@pytest.mark.parametrize(
    "sent",
    ["a" * 65, "has space", "semi;colon", "", "café".encode(), "two\nlines", "trailing\n"],
    ids=["65 characters", "space", "semicolon", "empty", "non-ascii", "newline", "trailing newline"],
)
async def test_an_invalid_incoming_id_is_replaced(sent) -> None:
    async with client_for() as client:
        response = await client.get("/health", headers={HEADER: sent})

    assert_generated(response.headers.get(HEADER))


@pytest.mark.parametrize("status", [200, 404, 422, 429, 500])
async def test_the_header_is_on_every_kind_of_response(status, monkeypatch, stub_login, boom_route) -> None:
    monkeypatch.setattr(settings, "auth_rate_limit_per_minute", 1)
    form = {"username": "a@example.com", "password": "Password123"}

    async with client_for() as client:
        if status == 200:
            response = await client.get("/health")
        elif status == 404:
            response = await client.get("/api/v1/nothing-here")
        elif status == 422:
            response = await client.post(REGISTER, json={})
        elif status == 429:
            await client.post(LOGIN, data=form)
            response = await client.post(LOGIN, data=form)
        else:
            response = await client.get(boom_route)

    assert response.status_code == status
    assert_generated(response.headers.get(HEADER))


# ------------------------------------------------------------------ the access line


async def test_one_access_line_is_json_with_the_fields(log_output, ok_route) -> None:
    async with client_for() as client:
        response = await client.get(ok_route)

    line = log_output.only_access_line()
    assert line["request_id"] == response.headers[HEADER]
    assert (line["method"], line["path"], line["status"], line["client_ip"]) == ("GET", ok_route, 200, IP)
    assert line["level"] == "INFO"


async def test_client_ip_is_the_asgi_client_not_a_header_the_middleware_reads(log_output, ok_route) -> None:
    """Reading X-Forwarded-For is uvicorn's job (--forwarded-allow-ips); this test does not cover uvicorn."""
    async with client_for("198.51.100.7") as client:
        await client.get(ok_route, headers={"X-Forwarded-For": "192.0.2.99"})

    assert log_output.only_access_line()["client_ip"] == "198.51.100.7"
    assert "192.0.2.99" not in log_output.text


async def test_duration_ms_is_a_non_negative_number(log_output, ok_route) -> None:
    async with client_for() as client:
        await client.get(ok_route)

    duration = log_output.only_access_line()["duration_ms"]
    assert type(duration) in (int, float)
    assert duration >= 0


async def test_the_query_string_is_never_logged(log_output) -> None:
    async with client_for() as client:
        await client.get(f"{GOOGLE_CALLBACK}?code=secret-code&state=secret-state")

    # The line first: with no line at all, the two "not in" checks would pass for the wrong reason.
    assert log_output.only_access_line()["path"] == GOOGLE_CALLBACK
    assert "secret-code" not in log_output.text
    assert "secret-state" not in log_output.text


async def test_authorization_cookie_and_body_values_are_never_logged(log_output, stub_login) -> None:
    async with client_for() as client:
        response = await client.post(
            LOGIN,
            data={"username": "a@example.com", "password": "secret-password"},
            headers={"Authorization": "Bearer secret-token", "Cookie": "session=secret-cookie"},
        )

    assert response.status_code == 200
    assert log_output.only_access_line()["path"] == LOGIN
    for secret in ("secret-password", "secret-token", "secret-cookie", response.json()["access_token"]):
        assert secret not in log_output.text


# ------------------------------------------------------- the id on every log record


async def test_a_record_written_during_a_request_carries_its_id(log_output, add_route) -> None:
    async def in_the_event_loop() -> dict[str, str]:
        logging.getLogger("app.test").info("inside async")
        return {}

    def in_the_threadpool() -> dict[str, str]:
        logging.getLogger("app.test").info("inside sync")
        return {}

    add_route("/test/async", in_the_event_loop)
    add_route("/test/sync", in_the_threadpool)

    async with client_for() as client:
        await client.get("/test/async", headers={HEADER: "id-for-async"})
        await client.get("/test/sync", headers={HEADER: "id-for-sync"})
    logging.getLogger("app.test").info("outside")

    (inside_async,) = log_output.records("inside async")
    (inside_sync,) = log_output.records("inside sync")
    (outside,) = log_output.records("outside")
    assert inside_async.get("request_id") == "id-for-async"
    assert inside_sync.get("request_id") == "id-for-sync"
    assert "request_id" not in outside


async def test_concurrent_requests_keep_their_own_ids(log_output, add_route) -> None:
    arrived: list[str] = []
    both_in_flight = asyncio.Event()

    async def wait_for_the_other(tag: str) -> dict[str, str]:
        arrived.append(tag)
        if len(arrived) == 2:
            both_in_flight.set()
        await asyncio.wait_for(both_in_flight.wait(), timeout=5)
        logging.getLogger("app.test").info("both in flight", extra={"tag": tag})
        return {}

    add_route("/test/wait", wait_for_the_other)

    async with client_for() as client:
        first, second = await asyncio.gather(
            client.get("/test/wait?tag=first", headers={HEADER: "first-id"}),
            client.get("/test/wait?tag=second", headers={HEADER: "second-id"}),
        )

    assert (first.headers.get(HEADER), second.headers.get(HEADER)) == ("first-id", "second-id")
    records = {r["tag"]: r.get("request_id") for r in log_output.records("both in flight")}
    assert records == {"first": "first-id", "second": "second-id"}
    assert sorted(line["request_id"] for line in log_output.access_lines()) == ["first-id", "second-id"]


async def test_a_raising_handler_still_writes_the_line_with_status_500(log_output, boom_route) -> None:
    async with client_for() as client:
        response = await client.get(boom_route, headers={HEADER: "boom-id"})

    assert response.status_code == 500
    line = log_output.only_access_line()
    assert (line["status"], line["path"], line["request_id"]) == (500, boom_route, "boom-id")


async def test_the_traceback_of_a_raising_handler_can_carry_the_id(log_output, boom_route) -> None:
    """uvicorn logs the traceback after the app has raised, in the same task. A record logged here, at the same
    point, stands in for it."""
    async with client_for(raise_errors=True) as client:
        with pytest.raises(RuntimeError, match="boom"):
            await client.get(boom_route, headers={HEADER: "boom-id"})
    logging.getLogger("app.test").error("after the failure")

    (record,) = log_output.records("after the failure")
    assert record.get("request_id") == "boom-id"


# -------------------------------------------------------------- health and metrics


async def test_successful_health_and_metrics_requests_are_not_logged_at_info(log_output, ok_route) -> None:
    async with client_for() as client:
        for path in ("/health", "/metrics", ok_route):
            assert (await client.get(path)).status_code == 200

    assert [line["path"] for line in log_output.access_lines()] == [ok_route]


async def test_successful_health_and_metrics_requests_are_logged_at_debug(log_output) -> None:
    logging.getLogger().setLevel(logging.DEBUG)  # the log_output fixture restores the level

    async with client_for() as client:
        await client.get("/health")
        await client.get("/metrics")

    assert [(line["path"], line["level"]) for line in log_output.access_lines()] == [
        ("/health", "DEBUG"),
        ("/metrics", "DEBUG"),
    ]


async def test_a_failing_health_request_is_logged_at_info(log_output) -> None:
    async with client_for() as client:
        assert (await client.post("/health")).status_code == 405

    line = log_output.only_access_line()
    assert (line["path"], line["status"], line["level"]) == ("/health", 405, "INFO")


# ---------------------------------------------------------------------------- uvicorn


def test_uvicorn_writes_no_access_line_of_its_own() -> None:
    # hasHandlers() is what uvicorn asks before it writes an access line.
    assert logging.getLogger("uvicorn.access").hasHandlers() is False
