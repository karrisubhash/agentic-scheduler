# Agentic Scheduler

An appointment scheduling service with two interfaces, a REST API and an MCP server, and an agent that turns plain-language requests into tool calls. Built for Domesly's Track 2, Problem 2.1.

**Live copy:** [web page](https://agentic-scheduler-mhnp.onrender.com) · [REST API docs](https://agentic-scheduler-mhnp.onrender.com/docs) · MCP server at `https://agentic-scheduler-mhnp.onrender.com/mcp`

The live copy sleeps when idle, so the first request can take about a minute. The agent uses an LLM (three models on a free Groq key, tried in turn). That key allows only a few requests a minute and a hundred a day per model. When all of them are used up, the agent falls back to the offline planner described below, says so, and understands plainly worded requests only.

You can book, reschedule and cancel appointments and manage their members through any of the three. All of them use the same service layer and the same PostgreSQL rules, so they cannot disagree.

```
 REST client      web page / chat          any MCP client
      │                  │                  (Claude, Cursor, ...)
      ▼                  ▼                        │
 ┌─────────────────────────────┐                  │
 │ agent service        :8000  │                  │
 │  REST API     agent loop ───┼── MCP / HTTP ──┐ │
 └──────┬──────────────────────┘                ▼ ▼
        │                        ┌─────────────────────────┐
        │                        │ MCP server       :8001  │
        │                        │  10 tools, 1 resource   │
        │                        └──────┬───────────┬──────┘
        ▼                               ▼           ▼
   SchedulingService  ◄── same code ── SchedulingService   SQL guard
        │                               │           │
        ▼  read-write login             ▼           ▼  read-only login
 ┌───────────────────────────────────────────────────────────┐
 │ PostgreSQL: appointments, members, audit log, agent memory │
 └───────────────────────────────────────────────────────────┘
```

## The web page

![Week view with the assistant beside it](docs/calendar.png)

The page at `/` is a calendar with the assistant next to it. It is plain HTML, CSS and JavaScript modules served by the same container: no build step, and nothing loaded from other sites.

- **Calendar.** Week, day and agenda views, always in the service's timezone, whatever the browser's. Solid teal is what you organize, tinted teal what you attend, grey what others do. Drag an appointment to move it (with undo), click an empty time to book it, and look at anyone's calendar.
- **Who is free.** Booking and moving draw each person's day as a row, with the proposed time across all of them. A clash is marked and the nearest free times are one click away. If someone books that time first, the server's answer appears with its own suggestions, because the database has the last word.
- **Assistant.** The agent's chat. Answers link to the appointments they mention, offer the likely next step ("Book 9:15 AM", "Move it to 4pm") and fold the tool calls underneath. In read-only mode it cannot change anything.
- **History.** Each appointment lists what changed, when, and through which interface: this page, the assistant, REST or an MCP client. For changes made by the assistant it can show the steps and reasons behind the change.
- **Details.** Light and dark themes, a phone layout, use by keyboard, and a prompt for the API key when the server has one. axe-core finds no WCAG 2.2 AA problems on the main screens in either theme.

| Booking, with a clash and the nearest free times | An appointment's history, with the assistant's steps |
| --- | --- |
| ![Booking dialog](docs/booking.png) | ![Appointment panel](docs/appointment.png) |

## Run it

You need Docker. No API key is required.

```bash
docker compose up --build
```

| What | Where |
| --- | --- |
| Web page: calendar and assistant | http://localhost:8000 |
| REST API documentation | http://localhost:8000/docs |
| MCP server (Streamable HTTP) | http://localhost:8001/mcp |

If those ports are taken, set `API_PORT` and `MCP_PORT`.

**Use a real LLM.** Without a key, the agent uses an offline planner that understands plainly worded requests only. For free-form language, copy `.env.example` to `.env` and set `GROQ_API_KEY` or `GEMINI_API_KEY`, or point `LLM_BASE_URL`, `LLM_API_KEY` and `LLM_MODEL` at any OpenAI-compatible server. If several are set, the agent falls back from one to the next, and to the offline planner last. `GROQ_MODELS` (comma-separated) chooses the Groq models and their order, because Groq limits each model separately.

**Talk to the agent over HTTP:**

```bash
curl -s localhost:8000/api/v1/agent/chat -H 'Content-Type: application/json' \
  -d '{"user_email": "demo@example.com", "message": "Book a design review with priya@example.com tomorrow at 12pm"}'
```

The response contains the reply, a `conversation_id` to continue with ("move it to 3pm"), and every step the agent took.

**Connect an MCP client**, for example Claude Code:

```bash
claude mcp add --transport http scheduler http://localhost:8001/mcp
```

## Tests and evaluation

```bash
# 138 tests: rules, races, SQL guard, both interfaces, the agent loop, the page's files and headers.
# They need a PostgreSQL server.
docker run -d --name scheduler-test-db -p 55432:5432 \
  -e POSTGRES_USER=scheduler -e POSTGRES_PASSWORD=scheduler -e POSTGRES_DB=scheduler postgres:16-alpine
python -m venv .venv && . .venv/bin/activate     # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
pytest

# 12 end-to-end scenarios against the running Compose stack (or a hosted copy with --api and --mcp).
python evals/run.py --report evals/report.json
```

The evaluation talks to the agent in plain language and then checks which tools it chose, what they returned, and what is stored. It covers multi-step tool use, guarded database queries, and error paths: conflicts, simultaneous bookings, read-only mode and bad arguments. The same scenarios run with an LLM or with the offline planner.

## How it works

### Nobody can be double-booked

A check followed by an insert fails when two requests arrive together. Here the database enforces the rule with an exclusion constraint: for one person, no two scheduled time ranges may overlap.

The constraint has to be on `appointment_members`, but the times belong to `appointments`. So the member rows hold copies of the start, end and status, and a composite foreign key with `ON UPDATE CASCADE` keeps them in sync. Rescheduling or cancelling is one `UPDATE` on the appointment; PostgreSQL updates the copies and checks every member. There are no triggers and no application locks. The tests send 20 bookings for one person at once, and exactly one succeeds.

When a booking conflicts, the error names who is busy and suggests the next free times, which the agent passes on to the user.

### The agent loop

1. Load the recent messages and the conversation's state from PostgreSQL.
2. Connect to the MCP server and ask which tools it has. The agent has no tool list of its own.
3. Ask the planner for the next move: tool calls or an answer.
4. Run the calls over MCP and give the results back to the planner, errors included, so it can correct itself.
5. Repeat until there is an answer, for at most 8 steps.

**Memory.** Each conversation stores its messages and a small state, such as the appointment being discussed. The state goes into every prompt, so "move it to 4pm" still works after old messages have left the window. A conversation handles one message at a time.

**Reasoning log.** Every step is stored with the planner, the reason, the tool, its arguments, the result and the duration. To get a reason from any model, the agent adds a required `reasoning` argument to each tool before showing it to the LLM and removes it before the call. See `GET /api/v1/agent/conversations/{id}/steps`.

**Audit trail.** Each change to an appointment is written to `audit_log` in the same transaction, with the state before and after, the interface it came through, and the conversation that caused it. See `GET /api/v1/appointments/{id}/audit`.

### Database guardrails

The scheduling tools never build SQL; they go through SQLAlchemy with bound parameters. One tool, `query_database`, accepts a free-form `SELECT` for questions such as totals. It has three independent layers:

1. **Parsing.** The query is parsed into a syntax tree and checked against an allow-list: one `SELECT`, three tables, known functions, values passed as named parameters. The executed SQL is generated from that tree, so what was checked is what runs. Table names are resolved by scope, because in `WITH messages AS (SELECT * FROM messages) ...` the inner name is the real, hidden table.
2. **A read-only transaction** with a 2-second timeout and at most 100 rows.
3. **A separate login** that can only `SELECT` from those three tables. Both the Compose setup and the live copy use one. Without `READONLY_DATABASE_URL`, only the first two layers apply.

A conversation can also be started in `read_only` mode. The MCP server marks each tool as reading or writing; in this mode the agent does not offer the writing tools to the LLM and refuses them if it asks anyway.

Connections come from two small pools with limits on size, waiting time, statement time and idle transactions.

## Layout

```
src/scheduler/
  service.py        scheduling rules, one transaction per operation
  sqlguard.py       checks and runs free-form queries
  models.py, db.py  tables, connection pools
  api.py            REST API, chat endpoint, serves the web page
  static/           the web page: index.html, app.css and js/ modules (one per part of the screen)
  mcp_server.py     the same service as MCP tools
  agent/
    runtime.py      the loop
    planner.py      LLM planner and provider fallback
    rules.py        offline planner
    toolbox.py      MCP client
    memory.py       messages, state, reasoning log
migrations/         schema, including the exclusion constraint
evals/run.py        end-to-end scenarios
tests/
```

## Deployment

`render.yaml` deploys one container that serves everything on one port: the API at `/api/v1`, the MCP server at `/mcp`. It needs `DATABASE_URL` from any PostgreSQL provider whose user may create the `btree_gist` extension, and takes an optional `READONLY_DATABASE_URL`; `docker/init-db.sh` shows how to create that login. The container applies the migrations and adds demo appointments when none are upcoming.

Render's own firewall answers some obvious attack strings, such as `; DROP TABLE`, with a 403 page before they reach the service. The tests cover those cases directly.

## Limits

- There are no user accounts. The caller states whom it acts for in `user_email`, and an optional `API_KEY` protects the whole service. A real deployment would take the user from a verified token.
- Each person has one set of working hours, 9:00 to 18:00 in one timezone. Free-time suggestions follow them; bookings may be outside them.
- There are no recurring appointments, invitations by email or calendar sync.
- The chat rate limit is kept in memory, so each process counts separately.
- The page has no automated browser tests in the repository. While building it I checked its behaviour with a scripted browser and an accessibility scanner; the tests here cover only the files and headers it is served with.

## Use of AI

I built this with Claude Code as a coding assistant, for the design, the code, the tests and this README. The tests and the evaluation above are how the result was checked.
