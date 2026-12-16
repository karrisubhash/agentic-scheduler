"""Tests run against a real PostgreSQL, because the double-booking guarantee lives in the database.

TEST_DATABASE_URL must point to a server where the user may create databases. A database called
scheduler_test is dropped and created again for every run.
"""

import asyncio
import os
import socket
import subprocess
import sys
import uuid
from datetime import datetime, time, timedelta
from pathlib import Path

import asyncpg
import httpx2 as httpx
import pytest
import uvicorn

from scheduler.api import build_app
from scheduler.config import Settings
from scheduler.db import Database
from scheduler.schemas import BookRequest
from scheduler.service import Caller, SchedulingService

ADMIN_URL = os.environ.get("TEST_DATABASE_URL", "postgresql://scheduler:scheduler@localhost:55432/scheduler")
TEST_URL = ADMIN_URL.rsplit("/", 1)[0] + "/scheduler_test"
ROOT = Path(__file__).parent.parent
CALLER = Caller("rest")


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture(scope="session")
async def settings():
    admin = await asyncpg.connect(ADMIN_URL)
    await admin.execute("DROP DATABASE IF EXISTS scheduler_test WITH (FORCE)")
    await admin.execute("CREATE DATABASE scheduler_test")
    await admin.close()
    await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=ROOT,
        env={**os.environ, "DATABASE_URL": TEST_URL},
        check=True,
    )
    return Settings(
        _env_file=None,
        database_url=TEST_URL,
        mcp_url=f"http://127.0.0.1:{free_port()}/mcp",
        chat_requests_per_minute=1000,
        groq_api_key=None,
        gemini_api_key=None,
        openai_api_key=None,
    )


@pytest.fixture(scope="session")
async def db(settings):
    database = Database(settings)
    yield database
    await database.close()


@pytest.fixture(scope="session")
def service(db, settings):
    return SchedulingService(db, settings)


@pytest.fixture(scope="session")
async def live_app(settings):
    """The combined app on a real port, so the agent reaches the MCP server over real HTTP."""
    port = httpx.URL(settings.mcp_url).port
    server = uvicorn.Server(
        uvicorn.Config(
            build_app(settings, include_mcp=True), host="127.0.0.1", port=port, log_level="warning"
        )
    )
    task = asyncio.create_task(server.serve())
    while not server.started:
        if task.done():
            task.result()
        await asyncio.sleep(0.05)
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    await task


@pytest.fixture
async def http(live_app):
    async with httpx.AsyncClient(base_url=live_app, timeout=30) as client:
        yield client


@pytest.fixture
def person():
    """A new email address on each call, so tests never clash with each other's calendars."""

    def make(name: str = "user") -> str:
        return f"{name}.{uuid.uuid4().hex[:8]}@example.com"

    return make


@pytest.fixture
def at(settings):
    """A time on the next Monday at least a week away."""

    def make(hour: int, minute: int = 0) -> datetime:
        today = datetime.now(settings.tz).date()
        monday = today + timedelta(days=14 - today.weekday())
        return datetime.combine(monday, time(hour, minute), settings.tz)

    return make


@pytest.fixture
def book(service, at):
    async def make(
        organizer: str, *members: str, start: datetime | None = None, minutes: int = 30, title="Sync"
    ):
        request = BookRequest(
            title=title,
            starts_at=start or at(10),
            duration_minutes=minutes,
            organizer_email=organizer,
            member_emails=list(members),
        )
        return await service.book(request, CALLER)

    return make
