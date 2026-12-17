"""Two small HTTP guards: an optional API key and a per-client limit on the chat endpoint."""

import hmac
import time
from collections import defaultdict, deque

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

OPEN_PATHS = {"/", "/healthz", "/docs", "/openapi.json"}
OPEN_PREFIX = "/static/"  # the page's own files, which contain no data


class ApiKeyMiddleware:
    """When an API key is configured, require it as `Authorization: Bearer <key>` or `X-API-Key`."""

    def __init__(self, app: ASGIApp, api_key: str | None) -> None:
        self.app = app
        self.api_key = api_key

    def _needs_key(self, scope: Scope) -> bool:
        if scope["type"] != "http" or not self.api_key:
            return False
        return scope["path"] not in OPEN_PATHS and not scope["path"].startswith(OPEN_PREFIX)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if self._needs_key(scope):
            headers = Request(scope).headers
            given = headers.get("x-api-key") or headers.get("authorization", "").removeprefix("Bearer ")
            if not hmac.compare_digest(given.encode(), self.api_key.encode()):
                error = {"code": "unauthorized", "message": "A valid API key is required.", "details": {}}
                await JSONResponse({"error": error}, status_code=401)(scope, receive, send)
                return
        await self.app(scope, receive, send)


class RateLimiter:
    """Sliding one-minute window per client. In memory, so each process counts on its own."""

    def __init__(self, per_minute: int) -> None:
        self.per_minute = per_minute
        self._hits: dict[str, deque[float]] = defaultdict(deque)

    def allow(self, client: str) -> bool:
        now = time.monotonic()
        if len(self._hits) > 10_000:  # forget idle clients instead of growing forever
            self._hits = defaultdict(deque, {k: v for k, v in self._hits.items() if v and v[-1] > now - 60})
        hits = self._hits[client]
        while hits and hits[0] <= now - 60:
            hits.popleft()
        if len(hits) >= self.per_minute:
            return False
        hits.append(now)
        return True
