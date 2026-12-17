"""MCP interface: the scheduling service as tools that any MCP client can discover and call.

Run on its own with `python -m scheduler.mcp_server`, over HTTP or with `--stdio`.
"""

import argparse
import functools
import json
import uuid
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import date, datetime
from datetime import time as dt_time
from typing import Annotated, Any

import uvicorn
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import Field
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse

from scheduler.config import Settings, get_settings
from scheduler.db import Database
from scheduler.errors import SchedulingError
from scheduler.http_security import ApiKeyMiddleware
from scheduler.schemas import AppointmentOut, BookRequest, Duration, Email, Members, PersonOut, Slot, Title
from scheduler.service import Caller, SchedulingService
from scheduler.sqlguard import SCHEMA_DESCRIPTION, run_query

# Clients, including our own agent, use these hints to decide what is safe to run.
READS = ToolAnnotations(read_only_hint=True, open_world_hint=False)
WRITES = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False)
DESTROYS = ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=False)

CONVERSATION_META_KEY = "scheduler/conversation_id"

When = Annotated[datetime, Field(description="ISO 8601, e.g. 2026-12-21T15:00:00+05:30")]
AppointmentId = Annotated[uuid.UUID, Field(description="The appointment's id")]
MemberEmails = Annotated[Members, Field(min_length=1, description="Email addresses")]


def _reports_errors(tool: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
    """Send domain errors to the client as readable tool errors. Other exceptions stay hidden."""

    @functools.wraps(tool)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return await tool(*args, **kwargs)
        except SchedulingError as exc:
            raise ToolError(json.dumps(exc.to_dict())) from exc

    return wrapper


def _caller(ctx: Context) -> Caller:
    """Our agent tags its calls with the conversation id, so the audit log can link the two."""
    meta = ctx.request_context.meta or {}
    try:
        return Caller("agent", uuid.UUID(str(meta[CONVERSATION_META_KEY])))
    except (KeyError, ValueError):
        return Caller("mcp")


def build_mcp_server(service: SchedulingService, db: Database, settings: Settings) -> MCPServer:
    server = MCPServer(
        "scheduler",
        instructions=(
            "Book, reschedule and cancel appointments and manage who attends them. "
            f"Times without an offset are read as {settings.default_timezone}."
        ),
    )

    @server.tool(annotations=WRITES)
    @_reports_errors
    async def book_appointment(
        ctx: Context,
        title: Title,
        starts_at: When,
        organizer_email: Email,
        duration_minutes: Duration = 30,
        member_emails: Members = [],  # noqa: B006 - pydantic copies defaults
        description: Annotated[str | None, Field(max_length=2000)] = None,
        location: Annotated[str | None, Field(max_length=200)] = None,
    ) -> AppointmentOut:
        """Book an appointment. Fails with suggested_starts if anyone is already busy at that time."""
        request = BookRequest(
            title=title,
            starts_at=starts_at,
            duration_minutes=duration_minutes,
            organizer_email=organizer_email,
            member_emails=member_emails,
            description=description,
            location=location,
        )
        return await service.book(request, _caller(ctx))

    @server.tool(annotations=WRITES)
    @_reports_errors
    async def reschedule_appointment(
        ctx: Context,
        appointment_id: AppointmentId,
        starts_at: When,
        duration_minutes: Annotated[
            Duration | None, Field(description="Omit to keep the current length")
        ] = None,
    ) -> AppointmentOut:
        """Move an appointment to a new time. Fails with suggested_starts if a member is busy then."""
        return await service.reschedule(appointment_id, starts_at, duration_minutes, _caller(ctx))

    @server.tool(annotations=DESTROYS)
    @_reports_errors
    async def cancel_appointment(
        ctx: Context,
        appointment_id: AppointmentId,
        reason: Annotated[str | None, Field(max_length=500)] = None,
    ) -> AppointmentOut:
        """Cancel an appointment. This cannot be undone."""
        return await service.cancel(appointment_id, reason, _caller(ctx))

    @server.tool(annotations=WRITES)
    @_reports_errors
    async def add_members(
        ctx: Context, appointment_id: AppointmentId, member_emails: MemberEmails
    ) -> AppointmentOut:
        """Add people to an appointment. Fails if any of them is busy at that time."""
        return await service.add_members(appointment_id, member_emails, _caller(ctx))

    @server.tool(annotations=DESTROYS)
    @_reports_errors
    async def remove_members(
        ctx: Context, appointment_id: AppointmentId, member_emails: MemberEmails
    ) -> AppointmentOut:
        """Remove people from an appointment. The organizer cannot be removed."""
        return await service.remove_members(appointment_id, member_emails, _caller(ctx))

    @server.tool(annotations=READS)
    @_reports_errors
    async def get_appointment(appointment_id: AppointmentId) -> AppointmentOut:
        """Get one appointment with its members."""
        return await service.get(appointment_id)

    @server.tool(annotations=READS)
    @_reports_errors
    async def list_appointments(
        member_email: Annotated[
            Email | None, Field(description="Only appointments this person attends")
        ] = None,
        starts_from: When | None = None,
        starts_before: When | None = None,
        include_cancelled: bool = False,
        limit: Annotated[int, Field(ge=1, le=50)] = 20,
    ) -> list[AppointmentOut]:
        """List appointments in time order, optionally for one person or a period."""
        return await service.list_appointments(
            member_email=member_email,
            starts_from=starts_from,
            starts_before=starts_before,
            include_cancelled=include_cancelled,
            limit=limit,
        )

    @server.tool(annotations=READS)
    @_reports_errors
    async def find_free_slots(
        member_emails: MemberEmails,
        date_from: Annotated[date, Field(description="First day to search, YYYY-MM-DD")],
        date_to: Annotated[date, Field(description="Last day to search, YYYY-MM-DD")],
        duration_minutes: Duration = 30,
        earliest_time: Annotated[
            dt_time | None, Field(description="Start looking at this time of day, HH:MM. Default 09:00")
        ] = None,
        latest_time: Annotated[
            dt_time | None, Field(description="Stop looking at this time of day, HH:MM. Default 18:00")
        ] = None,
    ) -> list[Slot]:
        """Find times when everyone listed is free. Returns only the 10 earliest in the window, so to
        check a part of the day, such as around 3 PM, set earliest_time and latest_time around it."""
        return await service.find_free_slots(
            member_emails,
            date_from,
            date_to,
            duration_minutes,
            earliest=earliest_time,
            latest=latest_time,
        )

    @server.tool(annotations=READS)
    @_reports_errors
    async def find_people(
        query: Annotated[
            str, Field(min_length=1, max_length=100, description="Part of a name or email address")
        ],
    ) -> list[PersonOut]:
        """Look up people by name or email. Use it to turn a name into an email address."""
        return await service.find_people(query)

    @server.tool(
        annotations=READS,
        description=(
            "Answer questions the other tools cannot, such as counts and totals, with one read-only "
            "PostgreSQL SELECT. Pass every value through params and refer to it as :name in the query. "
            "Cast non-text values, e.g. starts_at >= CAST(:since AS timestamptz).\n\nTables:\n"
            + SCHEMA_DESCRIPTION
        ),
    )
    @_reports_errors
    async def query_database(
        sql: Annotated[str, Field(max_length=4000)],
        params: dict[str, str | int | float | bool | None] = {},  # noqa: B006
    ) -> dict[str, Any]:
        return await run_query(db, settings, sql, params)

    @server.resource("scheduler://schema", mime_type="text/plain")
    def schema() -> str:
        """The tables that query_database can read."""
        return SCHEMA_DESCRIPTION

    return server


def mcp_http_app(server: MCPServer, settings: Settings) -> Starlette:
    """The MCP endpoint at /mcp. Stateless, so it can run as several replicas behind a load balancer."""
    hosts = [host.strip() for host in settings.mcp_allowed_hosts.split(",") if host.strip()]
    return server.streamable_http_app(
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(
            allowed_hosts=hosts,
            allowed_origins=[f"{scheme}://{host}" for host in hosts for scheme in ("http", "https")],
        ),
    )


def create_app() -> Starlette:
    settings = get_settings()
    db = Database(settings)
    server = build_mcp_server(SchedulingService(db, settings), db, settings)

    @server.custom_route("/healthz", methods=["GET"])
    async def healthz(_: Request) -> JSONResponse:
        await db.ping()
        return JSONResponse({"status": "ok"})

    app = mcp_http_app(server, settings)
    run_mcp = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(app: Starlette):
        async with run_mcp(app):
            yield
        await db.close()

    app.router.lifespan_context = lifespan
    app.add_middleware(ApiKeyMiddleware, api_key=settings.api_key)
    return app


def main() -> None:
    parser = argparse.ArgumentParser(description="Scheduler MCP server")
    parser.add_argument(
        "--stdio", action="store_true", help="talk over stdin/stdout, e.g. for a desktop client"
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8001)
    args = parser.parse_args()
    if args.stdio:
        settings = get_settings()
        db = Database(settings)
        build_mcp_server(SchedulingService(db, settings), db, settings).run("stdio")
    else:
        uvicorn.run(create_app(), host=args.host, port=args.port)


if __name__ == "__main__":
    main()
