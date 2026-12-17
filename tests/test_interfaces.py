"""The REST API and the MCP server: same rules, each with its own error format."""

import json
import uuid

import httpx2 as httpx
import pytest
from mcp import Client

from scheduler.api import build_app
from scheduler.mcp_server import build_mcp_server


class InProcessMCP:
    """Connects for each call, because a client must be closed by the task that opened it."""

    def __init__(self, server):
        self.server = server

    async def list_tools(self):
        async with Client(self.server) as client:
            return (await client.list_tools()).tools

    async def call_tool(self, name, arguments):
        async with Client(self.server) as client:
            return await client.call_tool(name, arguments)


@pytest.fixture
def mcp(service, db, settings):
    return InProcessMCP(build_mcp_server(service, db, settings))


def error_of(result):
    """The library puts "Error executing tool <name>: " before our JSON."""
    assert result.is_error
    return json.loads(result.content[0].text.split(": ", 1)[1])


def booking(organizer, start, **extra):
    return {"title": "Sync", "starts_at": start.isoformat(), "organizer_email": organizer, **extra}


# ------------------------------------------------------------------ REST


async def test_rest_lifecycle(http, person, at):
    organizer, guest, late = person(), person(), person()
    created = await http.post("/api/v1/appointments", json=booking(organizer, at(10), member_emails=[guest]))
    assert created.status_code == 201
    url = f"/api/v1/appointments/{created.json()['id']}"

    moved = await http.post(f"{url}/reschedule", json={"starts_at": at(11).isoformat()})
    assert moved.json()["starts_at"] == at(11).isoformat()
    added = await http.post(f"{url}/members", json={"member_emails": [late]})
    assert len(added.json()["members"]) == 3
    removed = await http.delete(f"{url}/members/{guest}")
    assert [m["email"] for m in removed.json()["members"]] == [organizer, late]
    cancelled = await http.post(f"{url}/cancel")
    assert cancelled.json()["status"] == "cancelled"

    assert (await http.get("/api/v1/appointments", params={"member_email": organizer})).json() == []
    actions = [entry["action"] for entry in (await http.get(f"{url}/audit")).json()]
    assert actions == ["booked", "rescheduled", "members_added", "members_removed", "cancelled"]


async def test_rest_errors_share_one_format(http, person, at):
    organizer = person()
    await http.post("/api/v1/appointments", json=booking(organizer, at(10)))
    conflict = await http.post("/api/v1/appointments", json=booking(organizer, at(10)))
    missing = await http.get(f"/api/v1/appointments/{uuid.uuid4()}")
    invalid = await http.post(
        "/api/v1/appointments", json=booking("not-an-email", at(10), duration_minutes=1)
    )
    assert [(r.status_code, r.json()["error"]["code"]) for r in (conflict, missing, invalid)] == [
        (409, "schedule_conflict"),
        (404, "not_found"),
        (422, "invalid_request"),
    ]
    fields = {problem["field"] for problem in invalid.json()["error"]["details"]["problems"]}
    assert fields == {"body.organizer_email", "body.duration_minutes"}


async def test_rest_availability(http, person, at):
    someone = person()
    await http.post("/api/v1/appointments", json=booking(someone, at(9), duration_minutes=60))
    day = at(0).date().isoformat()
    response = await http.get(
        "/api/v1/availability", params={"email": someone, "date_from": day, "date_to": day}
    )
    assert response.json()[0]["starts_at"] == at(10).isoformat()


async def test_api_key_protects_everything_but_the_public_pages(settings):
    app = build_app(settings.model_copy(update={"api_key": "secret"}), include_mcp=True)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        assert (await client.get("/healthz")).status_code == 200
        for path in ("/api/v1/appointments", "/mcp"):
            assert (await client.get(path)).status_code == 401
            assert (await client.get(path, headers={"X-API-Key": "wrong"})).status_code == 401
        for headers in ({"X-API-Key": "secret"}, {"Authorization": "Bearer secret"}):
            assert (await client.get("/api/v1/appointments", headers=headers)).status_code == 200


async def test_rest_availability_accepts_a_time_window(http, person, at):
    someone = person()
    await http.post("/api/v1/appointments", json=booking(someone, at(15), duration_minutes=60))
    day = at(0).date().isoformat()
    params = {"email": someone, "date_from": day, "date_to": day, "duration_minutes": 60}
    window = {"earliest_time": "14:00", "latest_time": "18:00"}
    response = await http.get("/api/v1/availability", params=params | window)
    assert [slot["starts_at"][11:16] for slot in response.json()][:2] == ["14:00", "16:00"]


# ------------------------------------------------------------------ MCP


async def test_mcp_tools_say_whether_they_only_read(mcp):
    tools = {tool.name: tool.annotations for tool in await mcp.list_tools()}
    reads = {name for name, hints in tools.items() if hints.read_only_hint}
    destroys = {name for name, hints in tools.items() if hints.destructive_hint}
    assert reads == {
        "get_appointment",
        "list_appointments",
        "find_free_slots",
        "find_people",
        "query_database",
    }
    assert destroys == {"cancel_appointment", "remove_members"}
    assert set(tools) - reads == {"book_appointment", "reschedule_appointment", "add_members"} | destroys


async def test_mcp_and_rest_see_the_same_appointments(mcp, http, person, at):
    organizer = person()
    booked = await mcp.call_tool("book_appointment", booking(organizer, at(10)))
    appointment_id = booked.structured_content["id"]
    over_rest = await http.get(f"/api/v1/appointments/{appointment_id}")
    assert over_rest.json() == booked.structured_content
    audit = (await http.get(f"/api/v1/appointments/{appointment_id}/audit")).json()
    assert audit[0]["source"] == "mcp"


async def test_mcp_errors_are_readable(mcp, person, at):
    organizer = person()
    await mcp.call_tool("book_appointment", booking(organizer, at(10)))
    conflict = await mcp.call_tool("book_appointment", booking(organizer, at(10)))
    error = error_of(conflict)
    assert error["code"] == "schedule_conflict" and error["details"]["suggested_starts"]

    invalid = await mcp.call_tool("get_appointment", {"appointment_id": "42"})
    assert invalid.is_error and "UUID" in invalid.content[0].text


async def test_mcp_query_tool_is_guarded(mcp):
    good = await mcp.call_tool("query_database", {"sql": "SELECT count(*) AS n FROM people"})
    assert good.structured_content["row_count"] == 1
    bad = await mcp.call_tool("query_database", {"sql": "DROP TABLE people"})
    assert error_of(bad)["code"] == "unsafe_query"


async def test_mcp_endpoint_rejects_unknown_hosts(live_app):
    """Protects a locally running server from DNS rebinding by a web page."""
    async with httpx.AsyncClient() as client:
        response = await client.post(f"{live_app}/mcp", json={}, headers={"Host": "evil.example"})
    assert response.status_code == 421
