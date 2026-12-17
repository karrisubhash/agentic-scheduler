"""HTTP interface: REST endpoints for appointments, the agent's chat endpoint, and a small web page.

Two ways to run it:
- scheduler.api:create_app       API and agent only; the MCP server is a separate service (Docker Compose)
- scheduler.api:create_combined  the same plus the MCP server at /mcp, for hosts that expose one port
"""

import mimetypes
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import date, datetime, time
from pathlib import Path
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, FastAPI, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from scheduler.agent.memory import Memory
from scheduler.agent.planner import Planner, build_planner
from scheduler.agent.runtime import AgentRuntime
from scheduler.agent.toolbox import ToolboxUnavailableError
from scheduler.config import Settings, get_settings
from scheduler.db import Database
from scheduler.errors import SchedulingError
from scheduler.http_security import ApiKeyMiddleware, RateLimiter
from scheduler.mcp_server import build_mcp_server, mcp_http_app
from scheduler.schemas import (
    AddMembersRequest,
    AppointmentOut,
    AuditOut,
    BookRequest,
    CancelRequest,
    ChatRequest,
    ChatResponse,
    ConversationOut,
    Duration,
    Email,
    PersonOut,
    RescheduleRequest,
    ServiceInfo,
    Slot,
    StepOut,
)
from scheduler.service import Caller, SchedulingService

STATIC = Path(__file__).parent / "static"
REST = Caller("rest")
# The page loads nothing from other sites and has no inline scripts, so the browser can refuse both.
PAGE_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
    "Cache-Control": "no-cache",
}
# Python takes these from the operating system, which differs between machines and containers.
mimetypes.add_type("text/javascript", ".js")
mimetypes.add_type("font/woff2", ".woff2")


class PageFiles(StaticFiles):
    """Browsers check for a new version each time, so a deployment never mixes old and new scripts."""

    def file_response(self, *args: Any, **kwargs: Any) -> Response:
        response = super().file_response(*args, **kwargs)
        response.headers["Cache-Control"] = "no-cache"
        return response


def appointment_routes(service: SchedulingService) -> APIRouter:
    router = APIRouter(prefix="/api/v1", tags=["appointments"])

    @router.post("/appointments", status_code=201)
    async def book(body: BookRequest) -> AppointmentOut:
        """Book an appointment. 409 with suggested_starts when anyone is already busy."""
        return await service.book(body, REST)

    @router.get("/appointments")
    async def list_appointments(
        member_email: Email | None = None,
        starts_from: datetime | None = None,
        starts_before: datetime | None = None,
        include_cancelled: bool = False,
        limit: Annotated[int, Query(ge=1, le=100)] = 20,
    ) -> list[AppointmentOut]:
        return await service.list_appointments(
            member_email=member_email,
            starts_from=starts_from,
            starts_before=starts_before,
            include_cancelled=include_cancelled,
            limit=limit,
        )

    @router.get("/appointments/{appointment_id}")
    async def get_appointment(appointment_id: UUID) -> AppointmentOut:
        return await service.get(appointment_id)

    @router.post("/appointments/{appointment_id}/reschedule")
    async def reschedule(appointment_id: UUID, body: RescheduleRequest) -> AppointmentOut:
        return await service.reschedule(appointment_id, body.starts_at, body.duration_minutes, REST)

    @router.post("/appointments/{appointment_id}/cancel")
    async def cancel(appointment_id: UUID, body: CancelRequest | None = None) -> AppointmentOut:
        return await service.cancel(appointment_id, body.reason if body else None, REST)

    @router.post("/appointments/{appointment_id}/members")
    async def add_members(appointment_id: UUID, body: AddMembersRequest) -> AppointmentOut:
        return await service.add_members(appointment_id, body.member_emails, REST)

    @router.delete("/appointments/{appointment_id}/members/{email}")
    async def remove_member(appointment_id: UUID, email: Email) -> AppointmentOut:
        return await service.remove_members(appointment_id, [email], REST)

    @router.get("/appointments/{appointment_id}/audit")
    async def audit_trail(appointment_id: UUID) -> list[AuditOut]:
        """Every change to this appointment: what changed, when, and through which interface."""
        return await service.audit_trail(appointment_id)

    @router.get("/availability")
    async def availability(
        email: Annotated[list[Email], Query(min_length=1, max_length=50)],
        date_from: date,
        date_to: date,
        duration_minutes: Duration = 30,
        earliest_time: time | None = None,
        latest_time: time | None = None,
    ) -> list[Slot]:
        """The ten earliest times when everyone listed is free, in working hours unless a window is given."""
        return await service.find_free_slots(
            email, date_from, date_to, duration_minutes, earliest=earliest_time, latest=latest_time
        )

    @router.get("/people")
    async def find_people(q: Annotated[str, Query(min_length=1, max_length=100)]) -> list[PersonOut]:
        return await service.find_people(q)

    return router


def agent_routes(runtime: AgentRuntime, memory: Memory, limiter: RateLimiter) -> APIRouter:
    router = APIRouter(prefix="/api/v1/agent", tags=["agent"])

    @router.post("/chat", response_model=ChatResponse)
    async def chat(body: ChatRequest, request: Request) -> ChatResponse | JSONResponse:
        """Send a message in plain language. Pass conversation_id back to continue the conversation."""
        if not limiter.allow(request.client.host if request.client else "unknown"):
            return _error(429, "rate_limited", "Too many messages. Please wait a minute.")
        return await runtime.chat(body)

    @router.get("/conversations/{conversation_id}")
    async def conversation(conversation_id: UUID) -> ConversationOut:
        """The stored messages and the state the agent keeps between turns."""
        return await memory.show(conversation_id)

    @router.get("/conversations/{conversation_id}/steps")
    async def steps(conversation_id: UUID) -> list[StepOut]:
        """The reasoning log: each tool call with its reason, arguments, result and duration."""
        return await memory.steps(conversation_id)

    return router


def _error(status: int, code: str, message: str, details: object = None) -> JSONResponse:
    body = {"error": {"code": code, "message": message, "details": details or {}}}
    return JSONResponse(jsonable_encoder(body), status_code=status)


def build_app(settings: Settings, *, include_mcp: bool, planner: Planner | None = None) -> FastAPI:
    db = Database(settings)
    service = SchedulingService(db, settings)
    memory = Memory(db, settings.agent_history_messages)
    runtime = AgentRuntime(memory, planner or build_planner(settings), settings)
    mcp_app = mcp_http_app(build_mcp_server(service, db, settings), settings) if include_mcp else None

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        async with AsyncExitStack() as stack:
            stack.push_async_callback(db.close)
            if mcp_app:
                await stack.enter_async_context(mcp_app.router.lifespan_context(mcp_app))
            yield

    app = FastAPI(
        title="Agentic Scheduler",
        version="1.0.0",
        description="Book, reschedule and cancel appointments over REST, over MCP, or by asking an agent.",
        lifespan=lifespan,
    )
    app.add_middleware(ApiKeyMiddleware, api_key=settings.api_key)
    app.include_router(appointment_routes(service))
    app.include_router(agent_routes(runtime, memory, RateLimiter(settings.chat_requests_per_minute)))

    @app.exception_handler(SchedulingError)
    async def scheduling_error(_: Request, exc: SchedulingError) -> JSONResponse:
        return _error(exc.http_status, exc.code, exc.message, exc.details)

    @app.exception_handler(RequestValidationError)
    async def validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
        problems = [{"field": ".".join(map(str, e["loc"])), "problem": e["msg"]} for e in exc.errors()]
        return _error(422, "invalid_request", "The request is not valid.", {"problems": problems})

    @app.exception_handler(ToolboxUnavailableError)
    async def toolbox_unavailable(_: Request, exc: ToolboxUnavailableError) -> JSONResponse:
        return _error(503, "mcp_unavailable", "The agent cannot reach its tools right now.")

    @app.get("/healthz", tags=["health"])
    async def healthz() -> dict[str, str]:
        await db.ping()
        return {"status": "ok"}

    @app.get("/api/v1/info", tags=["service"])
    async def info() -> ServiceInfo:
        """Timezone, working hours, planners and the MCP address. The web page reads this first."""
        return ServiceInfo(
            timezone=settings.default_timezone,
            workday_start_hour=settings.workday_start_hour,
            workday_end_hour=settings.workday_end_hour,
            planners=runtime.planner_name.split(" > "),
            mcp_url="/mcp" if include_mcp else settings.mcp_public_url,
        )

    @app.get("/", include_in_schema=False)
    async def page() -> FileResponse:
        return FileResponse(STATIC / "index.html", headers=PAGE_HEADERS)

    app.mount("/static", PageFiles(directory=STATIC))
    if mcp_app:
        app.mount("/", mcp_app)  # last, so the routes above win; the MCP app itself only serves /mcp
    return app


def create_app() -> FastAPI:
    return build_app(get_settings(), include_mcp=False)


def create_combined() -> FastAPI:
    return build_app(get_settings(), include_mcp=True)
