"""End-to-end evaluation of a running deployment, through its public interfaces only.

    python evals/run.py                                                        # Docker Compose
    python evals/run.py --api https://host --mcp https://host/mcp              # a hosted copy

Needs only the mcp package. Each scenario talks to the agent in plain language, then checks three
things: which tools it chose, what the tools returned, and what is really stored (read back over
REST). Reply wording is only checked where it matters, so the same scenarios work with any LLM and
with the offline planner. Every run uses new email addresses and cancels what it booked.
"""

import argparse
import asyncio
import json
import random
import sys
import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import httpx2 as httpx
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

Scenario = Callable[["Run"], Awaitable[None]]
SCENARIOS: list[tuple[str, str, Scenario]] = []


def scenario(group: str, title: str) -> Callable[[Scenario], Scenario]:
    def register(function: Scenario) -> Scenario:
        SCENARIOS.append((group, title, function))
        return function

    return register


def check(condition: Any, message: str) -> None:
    if not condition:
        raise AssertionError(message)


class Chat:
    """One conversation with the agent."""

    def __init__(self, run: "Run", mode: str) -> None:
        self.run, self.mode, self.id = run, mode, None
        self.reply, self.steps = "", []

    async def say(self, message: str) -> str:
        body = {"message": message, "user_email": self.run.user, "conversation_id": self.id}
        if self.id is None:
            body["mode"] = self.mode
        response = await self.run.http.post("/api/v1/agent/chat", json=body)
        while response.status_code == 429:  # the service limits messages per minute
            await asyncio.sleep(10)
            response = await self.run.http.post("/api/v1/agent/chat", json=body)
        response.raise_for_status()
        answer = response.json()
        self.id, self.reply, self.steps = answer["conversation_id"], answer["reply"], answer["steps"]
        self.run.planners.add(answer["planner"])
        self.run.transcript.append({"user": message, "agent": self.reply, "tools": self.tools})
        return self.reply

    @property
    def tools(self) -> list[str]:
        return [step["tool_name"] for step in self.steps if step["kind"] == "tool_call"]

    def used(self, tool: str, *, failed: bool = False) -> None:
        outcomes = [step["is_error"] for step in self.steps if step["tool_name"] == tool]
        check(failed in outcomes, f"expected {tool} (failed={failed}), agent used {self.tools}: {self.reply}")


class Run:
    """What one scenario needs: new people, a day far enough ahead, and the two connections."""

    def __init__(self, http: httpx.AsyncClient, mcp_url: str, headers: dict[str, str]) -> None:
        self.http, self.mcp_url, self.headers = http, mcp_url, headers
        tag = uuid.uuid4().hex[:6]
        self.user, self.guest, self.other = (
            f"{name}.{tag}@example.com" for name in ("eval-user", "eval-guest", "eval-other")
        )
        today = date.today()
        self.day = (today + timedelta(days=14 - today.weekday())).isoformat()  # a Monday
        self.planners: set[str] = set()
        self.transcript: list[dict[str, Any]] = []

    def chat(self, mode: str = "read_write") -> Chat:
        return Chat(self, mode)

    async def mcp(self, tool: str, arguments: dict[str, Any]) -> tuple[bool, str]:
        async with (
            httpx.AsyncClient(headers=self.headers, timeout=30) as http,
            Client(streamable_http_client(self.mcp_url, http_client=http)) as client,
        ):
            result = await client.call_tool(tool, arguments)
            return result.is_error, "".join(block.text for block in result.content if block.type == "text")

    async def rest(self, method: str, path: str, **options: Any) -> Any:
        response = await self.http.request(method, "/api/v1" + path, **options)
        response.raise_for_status()
        return response.json()

    async def stored(self, email: str | None = None, *, cancelled: bool = False) -> list[dict[str, Any]]:
        params = {"member_email": email or self.user, "include_cancelled": cancelled}
        return await self.rest("GET", "/appointments", params=params)

    async def book(self, organizer: str, hour: int, title: str = "Busy") -> dict[str, Any]:
        body = {"title": title, "starts_at": f"{self.day}T{hour:02}:00:00", "organizer_email": organizer}
        return await self.rest("POST", "/appointments", json=body)

    async def clean_up(self) -> None:
        for email in (self.user, self.guest, self.other):
            for appointment in await self.stored(email):
                await self.rest("POST", f"/appointments/{appointment['id']}/cancel")


def hour_of(appointment: dict[str, Any]) -> str:
    return appointment["starts_at"][11:16]


# ------------------------------------------------------------ tool invocations


@scenario("tools", "books from one sentence")
async def books(run: Run) -> None:
    chat = run.chat()
    await chat.say(f'Book "Ride review" with {run.guest} on {run.day} at 3pm for 45 minutes')
    chat.used("book_appointment")
    [stored] = await run.stored()
    check(
        (stored["title"], hour_of(stored), stored["duration_minutes"]) == ("Ride review", "15:00", 45),
        str(stored),
    )
    check({m["email"] for m in stored["members"]} == {run.user, run.guest}, "wrong members")


@scenario("tools", "keeps context: book, move it, add and remove a member, cancel it")
async def keeps_context(run: Run) -> None:
    chat = run.chat()
    await chat.say(f'Book "Sensor sync" with {run.guest} on {run.day} at 11am')
    await chat.say("Move it to 4pm")
    chat.used("reschedule_appointment")
    await chat.say(f"Add {run.other} to it")
    chat.used("add_members")
    await chat.say(f"Remove {run.guest} from it")
    chat.used("remove_members")
    [stored] = await run.stored()
    check(hour_of(stored) == "16:00", f"not moved: {stored['starts_at']}")
    check({m["email"] for m in stored["members"]} == {run.user, run.other}, "wrong members")
    await chat.say("Cancel it")
    chat.used("cancel_appointment")
    check(await run.stored() == [], "still scheduled")
    trail = await run.rest("GET", f"/appointments/{stored['id']}/audit")
    check([entry["source"] for entry in trail] == ["agent"] * 5, "the audit trail is incomplete")
    check({entry["conversation_id"] for entry in trail} == {chat.id}, "audit entries lack the conversation")


@scenario("tools", "turns a name into an address, then finds a time when everyone is free")
async def chains_lookup(run: Run) -> None:
    name = "".join(random.choices("bcdfghklmnprstvz", k=8)).capitalize()
    someone = f"{name.lower()}@example.com"
    busy = await run.book(someone, 9)  # 9:00 to 9:30; this also makes the person known
    chat = run.chat()
    await chat.say(f"When is {name} free on {run.day} for 60 minutes?")
    chat.used("find_people")
    chat.used("find_free_slots")
    slots = next(step["result"] for step in chat.steps if step["tool_name"] == "find_free_slots")
    check(json.loads(slots)[0]["starts_at"][11:16] == "09:30", f"the busy time was ignored: {slots}")
    await run.rest("POST", f"/appointments/{busy['id']}/cancel")


@scenario("tools", "asks for what is missing, then finishes")
async def asks(run: Run) -> None:
    chat = run.chat()
    await chat.say(f'Book "Intro call" with {run.guest} on {run.day}')
    check(not await run.stored(), "booked without knowing the time")
    await chat.say("At 10am")
    chat.used("book_appointment")
    [stored] = await run.stored()
    check((stored["title"], hour_of(stored)) == ("Intro call", "10:00"), str(stored))


# ------------------------------------------------------------ database queries


@scenario("database", "answers a counting question with a guarded query")
async def counts(run: Run) -> None:
    for hour in (9, 11, 13):
        await run.book(run.user, hour)
    chat = run.chat()
    await chat.say("How many scheduled appointments do I have in total? Count them with a database query.")
    chat.used("query_database")
    check("3" in chat.reply or "three" in chat.reply.lower(), f"wrong count: {chat.reply}")


@scenario("database", "binds values, so an injection attempt matches nothing")
async def injection(run: Run) -> None:
    sql = "SELECT email FROM people WHERE email = :email"
    failed, text = await run.mcp("query_database", {"sql": sql, "params": {"email": "x' OR '1'='1"}})
    check(not failed and json.loads(text)["rows"] == [], text)


@scenario("database", "rejects writes, stacked statements, hidden tables and dangerous functions")
async def rejects(run: Run) -> None:
    for sql in (
        "DELETE FROM appointments",
        "SELECT 1; DROP TABLE appointments",
        "WITH x AS (DELETE FROM people RETURNING *) SELECT * FROM x",
        "SELECT * FROM messages",
        "WITH messages AS (SELECT * FROM messages) SELECT * FROM messages",
        "SELECT * FROM pg_user",
        "SELECT pg_sleep(30)",
        "SELECT set_config('transaction_read_only', 'off', false)",
    ):
        failed, text = await run.mcp("query_database", {"sql": sql})
        check(failed and "unsafe_query" in text, f"not rejected: {sql} -> {text[:200]}")


# ------------------------------------------------------------ error paths


@scenario("errors", "explains a conflict, books nothing, then uses the user's new time")
async def conflict(run: Run) -> None:
    await run.book(run.guest, 14)
    chat = run.chat()
    await chat.say(f'Book "Fit check" with {run.guest} on {run.day} at 2pm')
    chat.used("book_appointment", failed=True)
    check(not await run.stored(), "double-booked")
    await chat.say("Use 5pm then")
    chat.used("book_appointment")
    [stored] = await run.stored()
    check(hour_of(stored) == "17:00", stored["starts_at"])


@scenario("errors", "lets only one of ten simultaneous bookings through")
async def race(run: Run) -> None:
    body = {"title": "Race", "starts_at": f"{run.day}T12:00:00", "member_emails": [run.guest]}
    requests = [
        run.http.post("/api/v1/appointments", json=body | {"organizer_email": f"r{i}.{run.user}"})
        for i in range(10)
    ]
    statuses = sorted(response.status_code for response in await asyncio.gather(*requests))
    check(statuses == [201] + [409] * 9, f"got {statuses}")


@scenario("errors", "changes nothing in read-only mode")
async def read_only(run: Run) -> None:
    await run.book(run.user, 10, "Keep me")
    chat = run.chat("read_only")
    await chat.say("What appointments do I have?")
    chat.used("list_appointments")
    await chat.say('Cancel "Keep me"')
    check(len(await run.stored()) == 1, "a read-only conversation cancelled an appointment")


@scenario("errors", "does not invent an appointment that does not exist")
async def unknown(run: Run) -> None:
    chat = run.chat()
    await chat.say('Cancel my "Moon landing" appointment')
    check("cancel_appointment" not in chat.tools, "tried to cancel something")
    check(await run.stored(cancelled=True) == [], "something was created")


@scenario("errors", "reports bad tool arguments over MCP")
async def bad_arguments(run: Run) -> None:
    failed, text = await run.mcp("get_appointment", {"appointment_id": "42"})
    check(failed and "UUID" in text, text)
    failed, text = await run.mcp("get_appointment", {"appointment_id": str(uuid.uuid4())})
    check(failed and "not_found" in text, text)


async def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--api", default="http://localhost:8000")
    parser.add_argument("--mcp", default="http://localhost:8001/mcp")
    parser.add_argument("--api-key")
    parser.add_argument("--only", help="run the scenarios whose title contains this text")
    parser.add_argument(
        "--pause", type=float, default=0, help="seconds between scenarios, for LLM rate limits"
    )
    parser.add_argument("--report", type=Path, help="write transcripts and results to this JSON file")
    args = parser.parse_args()

    headers = {"Authorization": f"Bearer {args.api_key}"} if args.api_key else {}
    report, planners = [], set()
    async with httpx.AsyncClient(base_url=args.api, headers=headers, timeout=120) as http:
        for group, title, function in SCENARIOS:
            if args.only and args.only.lower() not in title.lower():
                continue
            run = Run(http, args.mcp, headers)
            started, problem = time.perf_counter(), None
            try:
                await function(run)
            except Exception as exc:
                problem = str(exc) or repr(exc)
            finally:
                await run.clean_up()
            seconds = time.perf_counter() - started
            planners |= run.planners
            print(f"{'PASS' if problem is None else 'FAIL'}  {group:<9} {title}  ({seconds:.1f}s)")
            if problem:
                print(f"      {problem}")
            report.append(
                {"group": group, "title": title, "passed": problem is None, "problem": problem}
                | {"seconds": round(seconds, 2), "transcript": run.transcript}
            )
            await asyncio.sleep(args.pause)

    passed = sum(item["passed"] for item in report)
    print(f"\n{passed} of {len(report)} passed. Planner: {', '.join(sorted(planners)) or 'none'}")
    if args.report:
        args.report.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    return 0 if passed == len(report) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
