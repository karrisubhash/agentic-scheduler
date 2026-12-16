"""Connection management: one read-write pool and one read-only pool, both with hard time limits."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy import text
from sqlalchemy.ext.asyncio import (
    AsyncConnection,
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from scheduler.config import Settings


class Database:
    def __init__(self, settings: Settings) -> None:
        self._write_engine = self._create_engine(
            settings.database_url,
            pool_size=settings.db_pool_size,
            max_overflow=settings.db_max_overflow,
            statement_timeout_ms=settings.db_statement_timeout_ms,
            read_only=False,
        )
        self._read_engine = self._create_engine(
            settings.readonly_database_url or settings.database_url,
            pool_size=2,
            max_overflow=1,
            statement_timeout_ms=settings.query_statement_timeout_ms,
            read_only=True,
        )
        self._sessions = async_sessionmaker(self._write_engine, expire_on_commit=False)

    @staticmethod
    def _create_engine(
        url: str, *, pool_size: int, max_overflow: int, statement_timeout_ms: int, read_only: bool
    ) -> AsyncEngine:
        server_settings = {
            "application_name": "scheduler-readonly" if read_only else "scheduler",
            "statement_timeout": str(statement_timeout_ms),
            "idle_in_transaction_session_timeout": "10000",
            "default_transaction_read_only": "on" if read_only else "off",
        }
        return create_async_engine(
            url,
            pool_size=pool_size,
            max_overflow=max_overflow,
            pool_timeout=5,
            pool_pre_ping=True,
            pool_recycle=1800,
            connect_args={"server_settings": server_settings, "timeout": 10},
        )

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[AsyncSession]:
        """One unit of work: commits on success, rolls back on any exception."""
        async with self._sessions() as session, session.begin():
            yield session

    @asynccontextmanager
    async def read_only(self) -> AsyncIterator[AsyncConnection]:
        """A transaction in which PostgreSQL itself refuses every write."""
        async with self._read_engine.connect() as connection, connection.begin():
            await connection.execute(text("SET TRANSACTION READ ONLY"))
            yield connection

    async def ping(self) -> None:
        async with self._write_engine.connect() as connection:
            await connection.execute(text("SELECT 1"))

    async def close(self) -> None:
        await self._write_engine.dispose()
        await self._read_engine.dispose()
