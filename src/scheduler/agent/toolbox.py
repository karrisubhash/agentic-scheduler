"""The agent's side of MCP: discover the tools, then call them."""

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import httpx2 as httpx
from mcp import Client, MCPError
from mcp.client.streamable_http import streamable_http_client
from mcp.types import Tool

from scheduler.agent.planner import ToolSpec
from scheduler.mcp_server import CONVERSATION_META_KEY

TOOL_TIMEOUT_SECONDS = 15


class ToolboxUnavailableError(Exception):
    """The MCP server cannot be reached."""


@dataclass(frozen=True)
class ToolResult:
    text: str
    data: Any
    is_error: bool


class Toolbox:
    def __init__(self, client: Client, tools: list[ToolSpec], conversation_id: UUID) -> None:
        self._client = client
        self._meta = {CONVERSATION_META_KEY: str(conversation_id)}
        self.tools = tools

    async def call(self, name: str, arguments: dict[str, Any]) -> ToolResult:
        try:
            result = await self._client.call_tool(name, arguments, meta=self._meta)
        except (MCPError, httpx.HTTPError, TimeoutError) as exc:
            error = {"code": "tool_unavailable", "message": f"The tool call failed: {type(exc).__name__}"}
            return ToolResult(text=json.dumps(error), data=error, is_error=True)

        text = "\n".join(block.text for block in result.content if block.type == "text")
        if result.is_error:
            data = _parse_error(text)
        else:
            data = result.structured_content
            if isinstance(data, dict) and data.keys() == {"result"}:  # how MCP wraps lists
                data = data["result"]
        return ToolResult(text=json.dumps(data, ensure_ascii=False), data=data, is_error=result.is_error)


def _parse_error(text: str) -> dict[str, Any]:
    """Our tools report errors as JSON. Argument errors come from the MCP library as plain text."""
    try:
        error = json.loads(text[text.index("{") :])
        if isinstance(error, dict) and {"code", "message"} <= error.keys():
            return error
    except ValueError:
        pass
    return {"code": "invalid_arguments", "message": text}


@asynccontextmanager
async def open_toolbox(url: str, api_key: str | None, conversation_id: UUID) -> AsyncIterator[Toolbox]:
    """Connect, discover the tools, and disconnect when the turn is over."""
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    connected = False
    try:
        async with (
            httpx.AsyncClient(headers=headers, timeout=TOOL_TIMEOUT_SECONDS) as http,
            Client(
                streamable_http_client(url, http_client=http), read_timeout_seconds=TOOL_TIMEOUT_SECONDS
            ) as client,
        ):
            tools = [_to_spec(tool) for tool in (await client.list_tools()).tools]
            connected = True
            yield Toolbox(client, tools, conversation_id)
    except Exception as exc:
        if connected:
            raise
        raise ToolboxUnavailableError(f"Cannot reach the MCP server at {url}") from exc


def _to_spec(tool: Tool) -> ToolSpec:
    return ToolSpec(
        name=tool.name,
        description=tool.description or "",
        input_schema=tool.input_schema,
        # A tool without the hint is treated as one that writes.
        read_only=bool(tool.annotations and tool.annotations.read_only_hint),
    )
