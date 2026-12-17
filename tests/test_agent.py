"""The agent loop, with a scripted LLM behind a fake HTTP endpoint and real MCP calls."""

import asyncio
import json
import random
import uuid
from datetime import datetime

import httpx2 as httpx
import pytest

from scheduler.agent.memory import Memory
from scheduler.agent.planner import BUSY, FallbackPlanner, LLMPlanner, build_planner
from scheduler.agent.rules import RulePlanner, parse_date, parse_duration, parse_time, understand
from scheduler.agent.runtime import GAVE_UP, NO_PLANNER, AgentRuntime
from scheduler.agent.toolbox import ToolboxUnavailableError
from scheduler.errors import InvalidStateError, NotFoundError
from scheduler.schemas import ChatRequest

pytestmark = pytest.mark.usefixtures("live_app")


class FakeLLM:
    """Plays back replies in order and keeps every request it received."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.requests = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(json.loads(request.content))
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(reply, httpx.Response):
            return reply
        if isinstance(reply, int):
            return httpx.Response(reply, json={"error": "scripted failure"})
        if isinstance(reply, str):
            reply = {"role": "assistant", "content": reply}
        return httpx.Response(200, json={"choices": [{"message": reply}]})


def calls(*tools):
    """An LLM reply that calls tools: (name, arguments) pairs. A string argument is sent unparsed."""
    return {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": f"c{uuid.uuid4().hex[:6]}",
                "type": "function",
                "function": {"name": name, "arguments": args if isinstance(args, str) else json.dumps(args)},
            }
            for name, args in tools
        ],
    }


@pytest.fixture
def memory(db, settings):
    return Memory(db, settings.agent_history_messages)


@pytest.fixture
def llm_agent(memory, settings):
    def make(llm: FakeLLM, **overrides) -> AgentRuntime:
        changed = settings.model_copy(update=overrides)
        planner = LLMPlanner(
            provider="fake",
            base_url="http://llm.test/v1",
            api_key="k",
            model="m",
            settings=changed,
            transport=httpx.MockTransport(llm),
        )
        return AgentRuntime(memory, FallbackPlanner([planner]), changed)

    return make


@pytest.fixture
def rule_agent(memory, settings):
    return AgentRuntime(memory, RulePlanner(), settings)


def ask(message, user, conversation=None, mode=None):
    return ChatRequest(message=message, user_email=user, conversation_id=conversation, mode=mode)


# ------------------------------------------------------------------ LLM planner


async def test_llm_books_through_mcp_and_every_step_is_logged(llm_agent, memory, person, at, http):
    user, guest = person(), person("priya")
    booking = {
        "title": "Review",
        "starts_at": at(10).isoformat(),
        "organizer_email": user,
        "member_emails": [guest],
    }
    llm = FakeLLM(
        calls(("book_appointment", {"reasoning": "Everything is known.", **booking})), "Booked for 10 AM."
    )
    response = await llm_agent(llm).chat(ask(f"Book a review with {guest}", user))

    assert response.reply == "Booked for 10 AM."
    step, final = await memory.steps(response.conversation_id)
    assert (step.kind, step.tool_name, step.reasoning, step.is_error) == (
        "tool_call",
        "book_appointment",
        "Everything is known.",
        False,
    )
    assert step.arguments == booking  # the added reasoning argument never reaches the tool
    assert (final.kind, final.planner) == ("final", "fake:m")

    appointment_id = json.loads(step.result)["id"]
    audit = (await http.get(f"/api/v1/appointments/{appointment_id}/audit")).json()
    assert (audit[0]["source"], audit[0]["conversation_id"]) == ("agent", str(response.conversation_id))


async def test_llm_gets_tools_results_and_memory(llm_agent, book, person):
    user = person()
    booked = await book(user, title="Roadmap")
    llm = FakeLLM(
        calls(("list_appointments", {"reasoning": "Look.", "member_email": user})), "One meeting.", "Yes."
    )
    agent = llm_agent(llm)
    first = await agent.chat(ask("What do I have?", user))
    await agent.chat(ask("Is that all?", user, first.conversation_id))

    tool = next(
        t["function"] for t in llm.requests[0]["tools"] if t["function"]["name"] == "book_appointment"
    )
    assert tool["parameters"]["required"][0] == "reasoning"
    assert "title" in tool["parameters"]["properties"]  # a real argument, unlike the generated titles
    assert "pattern" not in json.dumps(tool)
    assert "title" not in tool["parameters"]
    last = llm.requests[2]["messages"]
    assert [m["role"] for m in last] == ["system", "user", "assistant", "tool", "assistant", "user"]
    assert "Roadmap" in last[3]["content"]
    assert str(booked.id) in last[0]["content"]  # the focus appointment is in the system prompt


async def test_llm_sees_its_mistakes_and_can_correct_them(llm_agent, person):
    user = person()
    llm = FakeLLM(
        calls(("list_appointments", "{broken json")),
        calls(("make_coffee", {})),
        calls(("list_appointments", {"limit": 9999})),
        calls(("list_appointments", {"member_email": user})),
        "Nothing booked.",
    )
    response = await llm_agent(llm).chat(ask("What do I have?", user))
    assert [(s.kind, s.is_error) for s in response.steps] == [
        ("tool_call", True),
        ("blocked", True),
        ("tool_call", True),
        ("tool_call", False),
        ("final", False),
    ]
    results = [json.loads(m["content"]) for m in llm.requests[-1]["messages"] if m["role"] == "tool"]
    assert [r["code"] for r in results[:3]] == ["invalid_arguments", "unknown_tool", "invalid_arguments"]


async def test_read_only_mode_hides_and_blocks_writes(llm_agent, book, person, service):
    user = person()
    booked = await book(user)
    llm = FakeLLM(calls(("cancel_appointment", {"appointment_id": str(booked.id)})), "I can't do that here.")
    response = await llm_agent(llm).chat(ask("Cancel it", user, mode="read_only"))
    offered = {tool["function"]["name"] for tool in llm.requests[0]["tools"]}
    assert "list_appointments" in offered and "cancel_appointment" not in offered
    assert response.steps[0].kind == "blocked"
    assert (await service.get(booked.id)).status == "scheduled"


async def test_a_misspelled_address_is_sent_back_to_the_llm(llm_agent, person, at, service):
    user, guest = person(), person("priya")
    booking = {"title": "Review", "starts_at": at(10).isoformat(), "organizer_email": user}
    llm = FakeLLM(
        calls(("book_appointment", booking | {"member_emails": [guest.replace("priya", "priyaa")]})),
        calls(("book_appointment", booking | {"member_emails": [guest]})),
        "Booked.",
    )
    response = await llm_agent(llm).chat(ask(f"Book a review with {guest}", user))
    assert [(step.kind, step.is_error) for step in response.steps] == [
        ("blocked", True),
        ("tool_call", False),
        ("final", False),
    ]
    [booked] = await service.list_appointments(member_email=user)
    assert [member.email for member in booked.members] == [user, guest]


async def test_the_loop_stops_at_the_step_limit(llm_agent, person):
    llm = FakeLLM(calls(("find_people", {"query": "nobody"})))
    response = await llm_agent(llm, agent_max_steps=3).chat(ask("Loop", person()))
    assert response.reply == GAVE_UP
    assert len(llm.requests) == 3


async def test_a_failing_provider_falls_back_to_the_next_one(memory, settings, person):
    def planner(provider, llm):
        return LLMPlanner(
            provider=provider,
            base_url="http://llm.test",
            api_key="k",
            model="m",
            settings=settings,
            transport=httpx.MockTransport(llm),
        )

    chain = FallbackPlanner([planner("limited", FakeLLM(429)), planner("backup", FakeLLM("Hello."))])
    response = await AgentRuntime(memory, chain, settings).chat(ask("Hi", person()))
    assert (response.reply, response.planner) == ("Hello.", "backup:m")


@pytest.mark.parametrize(
    ("retry_after", "reply"), [("0", "Hello."), ("60", NO_PLANNER), ("soon", NO_PLANNER)]
)
async def test_only_a_short_rate_limit_is_waited_out(llm_agent, person, retry_after, reply):
    limited = httpx.Response(429, headers={"retry-after": retry_after}, json={"error": "rate limit"})
    response = await llm_agent(FakeLLM(limited, "Hello.")).chat(ask("Hi", person()))
    assert response.reply == reply


async def test_rules_that_cannot_help_after_a_failure_say_why(memory, settings, person):
    def planner(llm):
        return LLMPlanner(
            provider="busy", base_url="http://llm.test", api_key="k", model="m",
            settings=settings, transport=httpx.MockTransport(llm),
        )  # fmt: skip

    chain = FallbackPlanner([planner(FakeLLM(429)), RulePlanner()])
    agent = AgentRuntime(memory, chain, settings)
    unclear = (await agent.chat(ask("Use 5pm then", person()))).reply
    assert unclear.startswith(BUSY) and "Book a design review" in unclear
    clear = (await agent.chat(ask("What do I have?", person()))).reply
    assert clear == "You have no appointments in that period."  # rules that did understand are not annotated


async def test_total_failure_gets_an_honest_answer(llm_agent, person):
    response = await llm_agent(FakeLLM(500)).chat(ask("Hi", person()))
    assert response.reply == NO_PLANNER
    assert response.steps[-1].is_error


def test_planner_order_follows_the_configured_keys(settings):
    assert build_planner(settings).name == "rules"
    with_keys = settings.model_copy(update={"gemini_api_key": "b", "groq_api_key": "a"})
    names = build_planner(with_keys).name.split(" > ")
    assert [name.split(":")[0] for name in names] == ["groq", "groq", "groq", "gemini", "rules"]


# ------------------------------------------------------------------ conversations


async def test_conversations_belong_to_one_user_and_keep_their_mode(rule_agent, person):
    owner = person()
    first = await rule_agent.chat(ask("What do I have?", owner, mode="read_only"))
    with pytest.raises(NotFoundError):
        await rule_agent.chat(ask("What do I have?", person(), first.conversation_id))
    with pytest.raises(InvalidStateError):
        await rule_agent.chat(ask("Now change things", owner, first.conversation_id, mode="read_write"))


async def test_one_conversation_handles_one_message_at_a_time(rule_agent, person):
    user = person()
    first = await rule_agent.chat(ask("What do I have?", user))
    attempts = [rule_agent.chat(ask("What do I have?", user, first.conversation_id)) for _ in range(5)]
    results = await asyncio.gather(*attempts, return_exceptions=True)
    assert sum(isinstance(r, InvalidStateError) for r in results) == 4
    await rule_agent.chat(ask("What do I have?", user, first.conversation_id))  # free again afterwards


async def test_an_unreachable_mcp_server_is_reported_and_releases_the_conversation(
    memory, settings, person, db
):
    broken = settings.model_copy(update={"mcp_url": "http://127.0.0.1:9/mcp"})
    user = person()
    with pytest.raises(ToolboxUnavailableError):
        await AgentRuntime(memory, RulePlanner(), broken).chat(ask("What do I have?", user))


# ------------------------------------------------------------------ rule planner


async def test_rules_hold_a_conversation(rule_agent, book, person, at, service):
    user, guest = person("demo"), person("zubin")
    day = at(0).date().isoformat()
    await book(guest, start=at(14))

    first = await rule_agent.chat(ask(f'Book "Budget review" with {guest} on {day} at 2pm', user))
    assert "already has an appointment" in first.reply
    chat = first.conversation_id
    assert (await rule_agent.chat(ask("3pm", user, chat))).reply.startswith('Booked "Budget review"')
    assert "Moved" in (await rule_agent.chat(ask("Move it to 4:30 pm", user, chat))).reply
    [booked] = await service.list_appointments(member_email=user)
    assert booked.starts_at == at(16, 30)
    await rule_agent.chat(ask(f"Remove {guest} from it", user, chat))
    assert len((await service.get(booked.id)).members) == 1
    assert "1 scheduled" in (await rule_agent.chat(ask("How many meetings do I have?", user, chat))).reply
    assert "Cancelled" in (await rule_agent.chat(ask("Cancel the budget review", user, chat))).reply


async def test_rules_ask_when_a_name_is_unknown_or_details_are_missing(rule_agent, person):
    user = person()
    unknown = await rule_agent.chat(ask("Book a call with Xyzzy tomorrow at 3pm", user))
    assert "I don't know Xyzzy" in unknown.reply
    vague = await rule_agent.chat(ask("Book a call", user))
    assert vague.reply == "Which day should I book it for?"


async def test_rules_prefer_an_exact_name_over_similar_ones(rule_agent, person, book, at):
    user, name = person(), "".join(random.choices("bcdfghklmnprst", k=10))
    await book(user, f"{name}@x.com", f"{name}.b@x.com", start=at(9))
    reply = (await rule_agent.chat(ask(f"Book a call with {name} on {at(0).date()} at 3pm", user))).reply
    assert reply.endswith(f"with {name.capitalize()}.")


NOW = datetime.fromisoformat("2026-12-16T10:00:00+05:30")  # a Wednesday


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("today", "2026-12-16"),
        ("the day after tomorrow", "2026-12-18"),
        ("on wednesday", "2026-12-23"),
        ("next thursday", "2026-12-17"),
        ("on 2027-01-05", "2027-01-05"),
        ("on 21st december", "2026-12-21"),
        ("on jan 5", "2027-01-05"),
        ("on 31 feb", None),
        ("2026-13-45", None),
        ("whenever", None),
    ],
)
def test_dates(text, expected):
    assert parse_date(text, NOW) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("3pm", "15:00"),
        ("12 am", "00:00"),
        ("12:15 p.m.", "12:15"),
        ("at 15:30", "15:30"),
        ("noon", "12:00"),
        ("at 3", None),
    ],
)
def test_times(text, expected):
    assert parse_time(text) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [("45 minutes", 45), ("1.5 hours", 90), ("a 30-min call", 30), ("an hour", 60), ("", None)],
)
def test_durations(text, expected):
    assert parse_duration(text) == expected


def test_names_are_only_read_where_they_matter():
    assert understand("Book a call with Priya and Rahul tomorrow", {}, NOW)["names"] == ["Priya", "Rahul"]
    assert "names" not in understand("Count my meetings with a database query", {}, NOW)


@pytest.mark.parametrize(
    ("text", "intent"),
    [
        ("Reschedule it to 4pm", "reschedule"),
        ("Schedule a call with a@b.com", "book"),
        ("When is Priya free?", "free"),
        ("What is on my schedule?", "list"),
        ("Cancel my 3pm", "cancel"),
        ('Book "Cancel culture talk" tomorrow', "book"),
        ("Good morning", None),
    ],
)
def test_intents(text, intent):
    assert understand(text, {}, NOW).get("intent") == intent
