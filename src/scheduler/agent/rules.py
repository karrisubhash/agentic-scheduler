"""An offline planner that needs no API key.

It understands plainly worded requests and uses the same tools through the same loop as the LLM. It
exists so that the project runs out of the box, tests are repeatable, and the service still answers
when every LLM provider is down. It does not replace an LLM: unusual wording gets a help text.
"""

import json
import re
import uuid
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any

from scheduler.agent.planner import Decision, ToolCall, Turn

EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]*\w")
UUID = re.compile(r"\b[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}\b", re.I)
QUOTED = re.compile(r"[\"“]([^\"”]{2,200})[\"”]")
WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]

# Checked in this order, so "reschedule" wins over "schedule" and "free" over "book".
INTENTS = [
    ("reschedule", r"\b(re-?schedule|move|postpone|push|shift)\b"),
    ("cancel", r"\b(cancel|call off|delete)\b"),
    ("remove", r"\b(remove|drop|uninvite)\b"),
    ("add", r"\b(add|invite|include)\b"),
    ("count", r"\b(how many|number of|count)\b"),
    ("free", r"\b(free|available|availability|open slots?)\b"),
    ("book", r"\b(book|schedule an?|set up|arrange|create|meet with)\b"),
    ("list", r"\b(list|show|what|which|upcoming|my (meetings|appointments|calendar|schedule))\b"),
]
WRITES = {"reschedule", "cancel", "remove", "add", "book"}
# Only these need to know who is meant. None is a reply to a question, which may contain a name.
NEEDS_PEOPLE = {"book", "add", "remove", "free", None}

# Words that end a list of names: "with Priya and Rahul tomorrow at 3pm about budgets".
NAME_STOP = re.compile(
    r"\b(on|at|for|about|to|from|tomorrow|today|next|this|day|titled|called|free|available|when|in|"
    + "|".join(WEEKDAYS)
    + r")\b|[?.!\"“]|\d",
    re.I,
)
NOT_NAMES = {"", "me", "us", "it", "that", "them", "the", "a", "an", "meeting", "appointment", "someone", "i"}
KIND = re.compile(
    r"\b(?:book|schedule|set up|arrange|create)\s+(?:an?\s+|the\s+)?([a-z][a-z \-]*?)"
    r"\s+(?:with|on|at|for|tomorrow|today|next)\b"
)
TITLE_HINT = re.compile(
    r"\b(?:the|my)\s+([a-z][a-z \-]*?)(?:\s+(?:meeting|appointment|to|on|at|from)\b|[.?!]|$)"
)
TITLED = re.compile(
    r"\b(?:titled|called|about)\s+(.+?)(?=\s+(?:with|on|at|for|tomorrow|today|next)\b|[.?!]|$)", re.I
)

HELP = (
    "I can book, move, cancel and list appointments, add or remove members, and find free times. "
    'For example: "Book a design review with priya@example.com tomorrow at 3pm for 45 minutes".'
)

Request = dict[str, Any]


@dataclass(frozen=True)
class Result:
    tool: str
    arguments: dict[str, Any]
    data: Any
    failed: bool


class RulePlanner:
    name = "rules"

    async def decide(self, turn: Turn) -> Decision:
        text, results = _current_turn(turn.messages)
        request = understand(text, turn.state.get("pending") or {}, turn.now)
        intent = request.get("intent")
        if intent is None:
            return Decision(self.name, answer=HELP, state={"pending": None}, understood=False)
        if intent in WRITES and turn.read_only:
            return self._answer("This conversation is read-only, so I can't change any appointments.")
        failure = next((result for result in results if result.failed), None)
        if failure:
            return self._explain(failure, request)

        # Any request may name people. Turn the names into addresses first.
        emails = list(request.get("emails", []))
        for name in request.get("names", []):
            lookup = _find(results, "find_people", query=name)
            if lookup is None:
                return self._call("find_people", {"query": name}, f"I need an email address for {name}.")
            exact = [person for person in lookup.data if person["name"].lower() == name.lower()]
            people = exact if len(exact) == 1 else lookup.data
            if len(people) != 1:
                options = ", ".join(person["email"] for person in people)
                problem = (
                    f"I found several people called {name}: {options}." if people else f"I don't know {name}."
                )
                return self._ask(f"{problem} Which email address should I use?", request | {"names": []})
            emails.append(people[0]["email"])
        handle = getattr(self, f"_{intent}")
        return handle(turn, request | {"emails": emails, "names": []}, results)

    # -------------------------------------------------------- one method per intent

    def _book(self, turn: Turn, request: Request, results: list[Result]) -> Decision:
        if booked := _find(results, "book_appointment"):
            return self._answer(f"Booked {_describe(booked.data)}.")
        if not request.get("date"):
            return self._ask("Which day should I book it for?", request)
        if not request.get("time"):
            return self._ask("What time should it start? For example, 3pm.", request)
        arguments = {
            "title": request.get("title") or "Meeting",
            "starts_at": _combine(request["date"], request["time"], turn.now),
            "organizer_email": turn.user_email,
            "duration_minutes": request.get("duration") or 30,
            "member_emails": [email for email in request["emails"] if email != turn.user_email],
        }
        return self._call(
            "book_appointment", arguments, "The day, time and members are known, so I can book it."
        )

    def _reschedule(self, turn: Turn, request: Request, results: list[Result]) -> Decision:
        if moved := _find(results, "reschedule_appointment"):
            return self._answer(f"Moved {_describe(moved.data)}.")
        target = self._target(turn, request, results)
        if isinstance(target, Decision):
            return target
        if not request.get("date") and not request.get("time"):
            return self._ask("What day and time should I move it to?", request | {"target": target})
        current = _find(results, "get_appointment")
        if current is None:
            return self._call(
                "get_appointment", {"appointment_id": target}, "I need its current day and time."
            )
        starts_at = datetime.fromisoformat(current.data["starts_at"])
        day = request.get("date") or starts_at.date().isoformat()
        clock = request.get("time") or starts_at.strftime("%H:%M")
        arguments = {"appointment_id": target, "starts_at": _combine(day, clock, turn.now)}
        if request.get("duration"):
            arguments["duration_minutes"] = request["duration"]
        return self._call("reschedule_appointment", arguments, "The appointment and its new time are known.")

    def _cancel(self, turn: Turn, request: Request, results: list[Result]) -> Decision:
        if cancelled := _find(results, "cancel_appointment"):
            return self._answer(f"Cancelled {_describe(cancelled.data)}.")
        target = self._target(turn, request, results)
        if isinstance(target, Decision):
            return target
        return self._call(
            "cancel_appointment", {"appointment_id": target}, "I know which appointment to cancel."
        )

    def _add(self, turn: Turn, request: Request, results: list[Result]) -> Decision:
        return self._change_members("add_members", turn, request, results)

    def _remove(self, turn: Turn, request: Request, results: list[Result]) -> Decision:
        return self._change_members("remove_members", turn, request, results)

    def _change_members(self, tool: str, turn: Turn, request: Request, results: list[Result]) -> Decision:
        if changed := _find(results, tool):
            return self._answer(f"Updated {_describe(changed.data)}.")
        if not request["emails"]:
            return self._ask("Who do you mean? Please give me an email address.", request)
        target = self._target(turn, request, results)
        if isinstance(target, Decision):
            return target
        arguments = {"appointment_id": target, "member_emails": request["emails"]}
        return self._call(tool, arguments, "I know the appointment and the people.")

    def _list(self, turn: Turn, request: Request, results: list[Result]) -> Decision:
        listed = _find(results, "list_appointments")
        if listed is None:
            arguments = {"member_email": turn.user_email, "starts_from": turn.now.isoformat()}
            if day := request.get("date"):
                next_day = (date.fromisoformat(day) + timedelta(days=1)).isoformat()
                arguments["starts_from"] = _combine(day, "00:00", turn.now)
                arguments["starts_before"] = _combine(next_day, "00:00", turn.now)
            return self._call("list_appointments", arguments, "The user wants to see their appointments.")
        if not listed.data:
            return self._answer("You have no appointments in that period.")
        if len(listed.data) == 1:
            return self._answer(f"You have {_describe(listed.data[0])}.")
        lines = "".join(f"\n- {_describe(item)}" for item in listed.data)
        return self._answer(f"You have {len(listed.data)} appointments:{lines}")

    def _free(self, turn: Turn, request: Request, results: list[Result]) -> Decision:
        found = _find(results, "find_free_slots")
        if found is None:
            first = date.fromisoformat(request["date"]) if request.get("date") else turn.now.date()
            last = first if request.get("date") else first + timedelta(days=6)
            arguments = {
                "member_emails": list(dict.fromkeys([turn.user_email, *request["emails"]])),
                "date_from": first.isoformat(),
                "date_to": last.isoformat(),
                "duration_minutes": request.get("duration") or 30,
            }
            return self._call("find_free_slots", arguments, "I need times when everyone is free.")
        if not found.data:
            return self._answer("There is no time in that period when everyone is free.")
        return self._answer(f"Everyone is free {_times([slot['starts_at'] for slot in found.data[:5]])}.")

    def _count(self, turn: Turn, request: Request, results: list[Result]) -> Decision:
        counted = _find(results, "query_database")
        if counted is None:
            sql = (
                "SELECT m.status, COUNT(*) AS total FROM appointment_members m "
                "JOIN people p ON p.id = m.person_id WHERE p.email = :email GROUP BY m.status"
            )
            arguments = {"sql": sql, "params": {"email": turn.user_email}}
            return self._call("query_database", arguments, "Counting needs a query.")
        totals = {row["status"]: row["total"] for row in counted.data["rows"]}
        scheduled, cancelled = totals.get("scheduled", 0), totals.get("cancelled", 0)
        return self._answer(f"You have {scheduled} scheduled and {cancelled} cancelled appointments.")

    # -------------------------------------------------------- shared steps

    def _target(self, turn: Turn, request: Request, results: list[Result]) -> str | Decision:
        """Which appointment is meant: an id, a title, or the one we were just talking about."""
        if request.get("target"):
            return request["target"]
        title = request.get("title") or request.get("title_hint")
        focus = turn.state.get("focus_appointment_id")
        if focus and not title:
            return focus
        listed = _find(results, "list_appointments")
        if listed is None:
            arguments = {"member_email": turn.user_email, "starts_from": turn.now.isoformat()}
            return self._call("list_appointments", arguments, "I need to find which appointment is meant.")
        matches = [item for item in listed.data if not title or title.lower() in item["title"].lower()]
        if len(matches) == 1:
            return matches[0]["id"]
        if not matches:
            return self._answer("I can't find an upcoming appointment like that.")
        options = "; ".join(_describe(item) for item in matches[:5])
        return self._ask(f"Which one do you mean? {options}. Please give me its title in quotes.", request)

    def _explain(self, failure: Result, request: Request) -> Decision:
        message = failure.data["message"]
        suggestions = failure.data.get("details", {}).get("suggested_starts") or []
        if failure.data["code"] == "schedule_conflict" and suggestions:
            # Keep what we know, so that "11am" is enough as a reply.
            question = f"{message} Everyone is free {_times(suggestions)}. Which time should I use?"
            return self._ask(question, request | {"time": None})
        return self._answer(message)

    def _call(self, tool: str, arguments: dict[str, Any], reasoning: str) -> Decision:
        call = ToolCall(f"call_{uuid.uuid4().hex[:12]}", tool, arguments, reasoning)
        return Decision(self.name, tool_calls=[call])

    def _ask(self, question: str, request: Request) -> Decision:
        """Ask, and remember what is already known for the next message."""
        return Decision(self.name, answer=question, state={"pending": request})

    def _answer(self, text: str) -> Decision:
        return Decision(self.name, answer=text, state={"pending": None})


# ------------------------------------------------------------ understanding text


def understand(text: str, pending: Request, now: datetime) -> Request:
    """Turn a message into a request. A message without an intent continues the pending request."""
    plain = QUOTED.sub(" ", EMAIL.sub(" ", text)).lower()
    intent = next((name for name, pattern in INTENTS if re.search(pattern, plain)), None)
    uuid_match = UUID.search(text)
    found = {
        "emails": [email.lower() for email in EMAIL.findall(text)],
        "names": _names(text, intent) if intent in NEEDS_PEOPLE else [],
        "date": parse_date(plain, now),
        "time": parse_time(plain),
        "duration": parse_duration(plain),
        "title": _title(text),
        "target": uuid_match.group().lower() if uuid_match else None,
    }
    if intent == "book" and not found["title"]:
        kind = KIND.search(plain)
        if kind and kind.group(1) not in NOT_NAMES:
            found["title"] = kind.group(1).capitalize()
    if intent in {"cancel", "reschedule", "add", "remove"}:
        hint = TITLE_HINT.search(plain)
        if hint and hint.group(1) not in NOT_NAMES:
            found["title_hint"] = hint.group(1)

    found = {key: value for key, value in found.items() if value}
    if intent is None or intent == pending.get("intent"):
        return pending | found
    return {"intent": intent} | found


def _names(text: str, intent: str | None) -> list[str]:
    """People mentioned by name: after "with", or after "add", "invite" or "remove"."""
    starters = "with|is|are" if intent == "free" else "with|add|invite|include|remove|drop|uninvite"
    match = re.search(rf"\b(?:{starters})\s+(.+)", EMAIL.sub(" ", text), re.I)
    if not match:
        return []
    listed = NAME_STOP.split(match.group(1))[0]
    names = [name.strip() for name in re.split(r",|\band\b|&", listed, flags=re.I)]
    return [
        name
        for name in names
        if name.lower() not in NOT_NAMES and re.fullmatch(r"[A-Za-z][A-Za-z '-]*", name)
    ]


def _title(text: str) -> str | None:
    match = QUOTED.search(text) or TITLED.search(text)
    return match.group(1).strip() if match else None


def parse_date(text: str, now: datetime) -> str | None:
    today = now.date()
    if match := re.search(r"\b\d{4}-\d{2}-\d{2}\b", text):
        try:
            return date.fromisoformat(match.group()).isoformat()
        except ValueError:
            return None
    for words, days in (("day after tomorrow", 2), ("tomorrow", 1), ("today", 0)):
        if words in text:
            return (today + timedelta(days=days)).isoformat()

    months = "|".join(MONTHS)
    day_month = re.search(rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s+({months})[a-z]*\b", text)
    month_day = re.search(rf"\b({months})[a-z]*\s+(\d{{1,2}})(?:st|nd|rd|th)?\b", text)
    if day_month or month_day:
        day, month = day_month.groups() if day_month else month_day.groups()[::-1]
        try:
            found = date(today.year, MONTHS.index(month) + 1, int(day))
            return (found if found >= today else found.replace(year=today.year + 1)).isoformat()
        except ValueError:
            return None

    for index, weekday in enumerate(WEEKDAYS):
        if re.search(rf"\b{weekday}\b", text):
            # The next such day, never today: 1 to 7 days ahead.
            return (today + timedelta(days=(index - today.weekday() - 1) % 7 + 1)).isoformat()
    return None


def parse_time(text: str) -> str | None:
    if match := re.search(r"\b(1[0-2]|0?[1-9])(?::([0-5]\d))?\s*([ap])\.?m\b", text):
        hour = int(match.group(1)) % 12 + (12 if match.group(3) == "p" else 0)
        return f"{hour:02}:{match.group(2) or '00'}"
    if match := re.search(r"\b([01]?\d|2[0-3]):([0-5]\d)\b", text):
        return f"{int(match.group(1)):02}:{match.group(2)}"
    return "12:00" if re.search(r"\bnoon\b", text) else None


def parse_duration(text: str) -> int | None:
    if match := re.search(r"\b(\d+(?:\.\d+)?)[\s-]*(hours?|hrs?|h|minutes?|mins?)\b", text):
        amount = float(match.group(1))
        return round(amount * 60 if match.group(2).startswith("h") else amount)
    if "half an hour" in text:
        return 30
    return 60 if re.search(r"\ban hour\b", text) else None


# ------------------------------------------------------------ reading the conversation


def _current_turn(messages: list[dict[str, Any]]) -> tuple[str, list[Result]]:
    """The user's latest message and the tool results that came after it."""
    start = max(index for index, message in enumerate(messages) if message["role"] == "user")
    calls: dict[str, tuple[str, dict[str, Any]]] = {}
    results = []
    for message in messages[start + 1 :]:
        for call in message.get("tool_calls") or []:
            function = call["function"]
            calls[call["id"]] = (function["name"], json.loads(function["arguments"]))
        if message["role"] == "tool":
            tool, arguments = calls[message["tool_call_id"]]
            try:
                data = json.loads(message["content"])
            except ValueError:
                data = {"code": "too_long", "message": "There are too many results. Please narrow it down."}
            failed = isinstance(data, dict) and "code" in data and "message" in data
            results.append(Result(tool, arguments, data, failed))
    return messages[start]["content"], results


def _find(results: list[Result], tool: str, **arguments: Any) -> Result | None:
    """The result of a call made earlier in this turn, if there was one."""
    for result in results:
        if result.tool == tool and arguments.items() <= result.arguments.items():
            return result
    return None


# ------------------------------------------------------------ formatting


def _combine(day: str, clock: str, now: datetime) -> str:
    return datetime.combine(date.fromisoformat(day), time.fromisoformat(clock), now.tzinfo).isoformat()


def _when(value: str) -> str:
    moment = datetime.fromisoformat(value)
    return f"{moment:%a} {moment.day} {moment:%b}, {moment.hour % 12 or 12}:{moment:%M %p}"


def _times(values: list[str]) -> str:
    """Several times, with each day named once: "on Fri 18 Dec at 9:00 AM or 9:15 AM"."""
    days: dict[str, list[str]] = {}
    for value in values:
        day, clock = _when(value).split(", ")
        days.setdefault(day, []).append(clock)
    parts = []
    for day, clocks in days.items():
        listed = " or ".join(filter(None, [", ".join(clocks[:-1]), clocks[-1]]))
        parts.append(f"on {day} at {listed}")
    return ", ".join(parts)


def _describe(appointment: dict[str, Any]) -> str:
    others = [member["name"] for member in appointment["members"] if member["role"] == "attendee"]
    people = f" with {', '.join(others)}" if others else ""
    when = _when(appointment["starts_at"])
    return f'"{appointment["title"]}" on {when} ({appointment["duration_minutes"]} min){people}'
