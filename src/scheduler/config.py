"""All settings come from environment variables (or a local .env file)."""

from functools import lru_cache
from zoneinfo import ZoneInfo

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # --- Database -----------------------------------------------------------
    database_url: str = "postgresql+asyncpg://scheduler:scheduler@localhost:5432/scheduler"
    # Login used only by the free-form SQL tool. When unset, the main login is used; the
    # connection is still opened with default_transaction_read_only=on.
    readonly_database_url: str | None = None
    db_pool_size: int = 5
    db_max_overflow: int = 5
    db_statement_timeout_ms: int = 5_000
    query_statement_timeout_ms: int = 2_000
    query_max_rows: int = 100

    # --- Scheduling ---------------------------------------------------------
    default_timezone: str = "Asia/Kolkata"
    workday_start_hour: int = 9
    workday_end_hour: int = 18

    # --- HTTP ---------------------------------------------------------------
    api_key: str | None = None  # when set, required by the REST API, the agent and the MCP server
    chat_requests_per_minute: int = 30
    mcp_url: str = "http://localhost:8001/mcp"  # where the agent finds the MCP server
    mcp_allowed_hosts: str = "localhost:*,127.0.0.1:*"  # Host headers the MCP server accepts
    # What the web page tells people to connect to, when the MCP server is a separate service.
    mcp_public_url: str | None = None

    # --- Agent --------------------------------------------------------------
    agent_max_steps: int = 8
    agent_history_messages: int = 24
    llm_timeout_seconds: float = 30.0
    # Any OpenAI-compatible endpoint. Tried first, then Groq and Gemini when their keys are set.
    llm_base_url: str | None = None
    llm_api_key: str | None = None
    llm_model: str | None = None
    groq_api_key: str | None = None
    # Comma-separated, tried in order. Groq limits each model separately, so a second and third
    # model multiply what a free key can do.
    groq_models: str = "openai/gpt-oss-120b,openai/gpt-oss-20b,qwen/qwen3.8-27b"
    gemini_api_key: str | None = None
    gemini_model: str = "gemini-3.8-flash"

    @field_validator("database_url", "readonly_database_url")
    @classmethod
    def _use_asyncpg(cls, url: str | None) -> str | None:
        """Hosting providers hand out postgres:// or postgresql:// URLs; SQLAlchemy needs the driver name."""
        for prefix in ("postgres://", "postgresql://"):
            if url and url.startswith(prefix):
                return "postgresql+asyncpg://" + url.removeprefix(prefix)
        return url or None

    @field_validator("default_timezone")
    @classmethod
    def _known_timezone(cls, name: str) -> str:
        ZoneInfo(name)  # raises for an unknown name, so a typo fails at startup
        return name

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.default_timezone)


@lru_cache
def get_settings() -> Settings:
    return Settings()
