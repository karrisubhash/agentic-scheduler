"""The agent loop: decide, call tools over MCP, look at the results, repeat, answer."""

import json
import logging
import re
import time
from collections.abc import Iterator
from datetime import datetime
from typing import Any

from scheduler.agent.memory import Memory
from scheduler.agent.planner import Decision, Planner, PlannerUnavailableError, ToolCall, Turn
from scheduler.agent.toolbox import Toolbox, ToolResult, open_toolbox
from scheduler.config import Settings
from scheduler.models import AgentStep, Conversation
from scheduler.schemas import ChatRequest, ChatResponse, StepOut

logger = logging.getLogger(__name__)

EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
MAX_RESULT_CHARS = 8_000  # what one tool result may add to the prompt
GAVE_UP = "I couldn't finish this in the number of steps I'm allowed. Please try a simpler request."
NO_PLANNER = "The assistant is not available right now. Please try again in a minute."


class AgentRuntime:
    def __init__(self, memory: Memory, planner: Planner, settings: Settings) -> None:
        self._memory = memory
        self._planner = planner
        self._settings = settings

    @property
    def planner_name(self) -> str:
        return self._planner.name

    async def chat(self, request: ChatRequest) -> ChatResponse:
        conversation = await self._memory.begin_turn(
            request.conversation_id, request.user_email, request.mode
        )
        state = dict(conversation.state)
        try:
            async with open_toolbox(
                self._settings.mcp_url, self._settings.api_key, conversation.id
            ) as toolbox:
                runner = _TurnRunner(
                    self._memory, self._planner, self._settings, conversation, toolbox, state
                )
                return await runner.run(request.message)
        finally:
            await self._memory.end_turn(conversation.id, state)


class _TurnRunner:
    """Handles one user message."""

    def __init__(
        self,
        memory: Memory,
        planner: Planner,
        settings: Settings,
        conversation: Conversation,
        toolbox: Toolbox,
        state: dict[str, Any],
    ) -> None:
        self._memory = memory
        self._planner = planner
        self._settings = settings
        self._conversation = conversation
        self._toolbox = toolbox
        self._state = state  # changed in place; AgentRuntime.chat() saves it
        self._steps: list[StepOut] = []
        self._read_only = conversation.mode == "read_only"
        # In a read-only conversation the planner never sees the tools that write, and _execute()
        # refuses them as well, in case a model asks for one anyway.
        self._known = {tool.name for tool in toolbox.tools}
        self._allowed = {tool.name: tool for tool in toolbox.tools if tool.read_only or not self._read_only}

    async def run(self, text: str) -> ChatResponse:
        history = await self._memory.history(self._conversation.id)
        user_message = {"role": "user", "content": text}
        await self._remember([user_message])
        messages = [*history, user_message]

        for _ in range(self._settings.agent_max_steps):
            started = time.perf_counter()
            try:
                decision = await self._planner.decide(self._turn(messages))
            except PlannerUnavailableError as exc:
                logger.error("No planner could answer: %s", exc)
                return await self._answer(NO_PLANNER, self._planner.name, started, kind="error")
            self._state.update(decision.state)
            if not decision.tool_calls:
                return await self._answer(
                    decision.answer or "", decision.planner, started, reasoning=decision.reasoning
                )

            exchange = [_assistant_message(decision.tool_calls)]
            for call in decision.tool_calls:
                result = await self._execute(call, decision, self._addresses(messages + exchange))
                exchange.append({"role": "tool", "tool_call_id": call.id, "content": result})
            # Stored together: a tool call without its result would make the history unusable for an LLM.
            await self._remember(exchange)
            messages.extend(exchange)

        return await self._answer(GAVE_UP, self._planner.name, time.perf_counter(), kind="error")

    def _turn(self, messages: list[dict[str, Any]]) -> Turn:
        return Turn(
            messages=messages,
            tools=list(self._allowed.values()),
            user_email=self._conversation.user_email,
            read_only=self._read_only,
            state=self._state,
            now=datetime.now(self._settings.tz),
        )

    def _addresses(self, messages: list[dict[str, Any]]) -> set[str]:
        """Email addresses from the user and from tool results. What the model wrote does not count."""
        sources = [message["content"] for message in messages if message["role"] != "assistant"]
        return _emails_in([self._conversation.user_email, sources, self._state])

    async def _execute(self, call: ToolCall, decision: Decision, addresses: set[str]) -> str:
        started = time.perf_counter()
        kind = "tool_call"
        if call.name not in self._known:
            kind, result = "blocked", _refusal("unknown_tool", f"There is no tool called {call.name}.")
        elif call.name not in self._allowed:
            kind, result = "blocked", _refusal("not_allowed", "This conversation is read-only.")
        elif call.arguments is None:
            result = _refusal("invalid_arguments", "The arguments were not a valid JSON object.")
        elif _emails_in(call.arguments) - addresses:
            # Models sometimes misspell an address they were given. That would invite a stranger.
            kind, result = (
                "blocked",
                _refusal(
                    "unknown_address",
                    "An email address in this call is not in the conversation. Copy one of these exactly, "
                    f"look it up with find_people, or ask the user: {', '.join(sorted(addresses))}",
                ),
            )
        else:
            result = await self._toolbox.call(call.name, call.arguments)
        self._track_focus(result)

        content = result.text
        if len(content) > MAX_RESULT_CHARS:
            content = content[:MAX_RESULT_CHARS] + "... (shortened)"
        await self._log(
            kind,
            decision.planner,
            started,
            reasoning=call.reasoning or decision.reasoning,
            tool_name=call.name[:64],
            arguments=call.arguments,
            result=content,
            is_error=result.is_error,
        )
        return content

    def _track_focus(self, result: ToolResult) -> None:
        """Remember the appointment under discussion, so "move it to 4pm" keeps working later on."""
        data = result.data
        if isinstance(data, list) and len(data) == 1:
            data = data[0]
        if not result.is_error and isinstance(data, dict) and {"id", "title", "starts_at"} <= data.keys():
            self._state["focus_appointment_id"] = data["id"]
            self._state["focus_title"] = data["title"]

    async def _answer(
        self, text: str, planner: str, started: float, *, kind: str = "final", reasoning: str | None = None
    ) -> ChatResponse:
        await self._remember([{"role": "assistant", "content": text}])
        await self._log(kind, planner, started, reasoning=reasoning, result=text, is_error=kind == "error")
        return ChatResponse(
            conversation_id=self._conversation.id,
            turn=self._conversation.turns,
            reply=text,
            planner=planner,
            steps=self._steps,
        )

    async def _remember(self, messages: list[dict[str, Any]]) -> None:
        await self._memory.add_messages(self._conversation.id, self._conversation.turns, messages)

    async def _log(self, kind: str, planner: str, started: float, **fields: Any) -> None:
        step = AgentStep(
            conversation_id=self._conversation.id,
            turn=self._conversation.turns,
            step=len(self._steps) + 1,
            kind=kind,
            planner=planner[:100],
            duration_ms=round((time.perf_counter() - started) * 1000),
            **fields,
        )
        self._steps.append(await self._memory.add_step(step))


def _strings_in(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict | list):
        for item in value.values() if isinstance(value, dict) else value:
            yield from _strings_in(item)


def _emails_in(value: Any) -> set[str]:
    return {email.lower() for text in _strings_in(value) for email in EMAIL.findall(text)}


def _assistant_message(calls: list[ToolCall]) -> dict[str, Any]:
    return {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": call.id,
                "type": "function",
                "function": {"name": call.name, "arguments": json.dumps(call.arguments or {})},
            }
            for call in calls
        ],
    }


def _refusal(code: str, message: str) -> ToolResult:
    error = {"code": code, "message": message, "details": {}}
    return ToolResult(text=json.dumps(error), data=error, is_error=True)
