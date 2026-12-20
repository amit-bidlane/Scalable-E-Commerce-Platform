"""A request id on every HTTP request, and one access log line for it."""

import contextvars
import logging
import re
import time
import uuid

from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

logger = logging.getLogger("app.access")

# The id of the request being served. app.core.logging adds it to every record written while it is set.
request_id_var: contextvars.ContextVar[str | None] = contextvars.ContextVar("request_id", default=None)

HEADER = "X-Request-ID"
VALID_ID = re.compile(r"[A-Za-z0-9._-]{1,64}")
QUIET_PATHS = {"/health", "/metrics"}  # asked for every few seconds: DEBUG unless they fail


class RequestLogMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        sent = Headers(scope=scope).get(HEADER)  # the first one, if there are several
        request_id = sent if sent is not None and VALID_ID.fullmatch(sent) else uuid.uuid4().hex
        token = request_id_var.set(request_id)
        started_at = time.perf_counter()
        status = 500
        response_started = False

        async def send_with_id(message: Message) -> None:
            nonlocal status, response_started
            if message["type"] == "http.response.start":
                response_started = True
                status = message["status"]
                MutableHeaders(scope=message)[HEADER] = request_id
            await send(message)

        try:
            await self.app(scope, receive, send_with_id)
        except Exception:
            # Starlette's own 500 is sent outside this middleware and would not carry the header.
            if not response_started:
                await PlainTextResponse("Internal Server Error", status_code=500)(scope, receive, send_with_id)
            status = 500
            raise
        finally:
            client = scope.get("client")
            path = scope["path"]  # without the query string, which can hold secrets
            level = logging.DEBUG if path in QUIET_PATHS and status < 400 else logging.INFO
            logger.log(
                level,
                "request",
                extra={
                    "request_id": request_id,
                    "method": scope["method"],
                    "path": path,
                    "status": status,
                    "duration_ms": round((time.perf_counter() - started_at) * 1000, 2),
                    "client_ip": client[0] if client else None,
                },
            )

        # Not reached after an exception: the id stays set, so that the server's traceback line carries it.
        # Each request runs in its own asyncio task, which works on a copy of the context, so a value set there is
        # not visible to tasks that already exist.
        request_id_var.reset(token)
