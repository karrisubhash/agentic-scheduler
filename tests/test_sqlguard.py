"""The free-form SQL tool: what the guard accepts, what it rejects, and what the database refuses anyway."""

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from scheduler.errors import UnsafeQueryError
from scheduler.sqlguard import check_query, run_query

ALLOWED = [
    "SELECT count(*) FROM appointments WHERE status = 'scheduled'",
    "SELECT * FROM people -- a comment",
    "WITH t AS (SELECT person_id, count(*) c FROM appointment_members GROUP BY 1) "
    "SELECT p.name, t.c FROM t JOIN people p ON p.id = t.person_id ORDER BY t.c DESC",
    "SELECT date_trunc('day', starts_at AT TIME ZONE 'Asia/Kolkata')::date, to_char(starts_at, 'HH24:MI') "
    "FROM appointments",
    "SELECT name, rank() OVER (ORDER BY id) FROM people UNION SELECT title, 1 FROM appointments",
    "SELECT avg(extract(epoch FROM (ends_at - starts_at)) / 60) FROM appointments "
    "WHERE starts_at > now() - interval '7 days'",
    "SELECT string_agg(name, ', ') FROM people WHERE email ILIKE '%@example.com'",
]

REJECTED = [
    # Not a single SELECT
    "",
    "not sql at all (",
    "DELETE FROM people",
    "UPDATE people SET name = 'x'",
    "SELECT 1; DROP TABLE people",
    "WITH gone AS (DELETE FROM people RETURNING *) SELECT * FROM gone",
    "SELECT * INTO copy FROM people",
    "SELECT * FROM people FOR UPDATE",
    "COPY people TO '/tmp/x'",
    "SET statement_timeout = 0",
    "EXPLAIN ANALYZE DELETE FROM people",
    "DO $$ BEGIN END $$",
    "CALL anything()",
    # Other tables, however they are reached
    "SELECT * FROM messages",
    "TABLE messages",
    "SELECT * FROM public.messages",
    "SELECT * FROM pg_catalog.pg_user",
    "SELECT * FROM pg_user",
    "SELECT (SELECT payload FROM messages LIMIT 1)",
    "SELECT * FROM people WHERE EXISTS (SELECT 1 FROM messages)",
    "SELECT * FROM people ORDER BY (SELECT 1 FROM conversations)",
    "SELECT * FROM people, LATERAL (SELECT * FROM messages) m",
    "SELECT name FROM people UNION SELECT payload::text FROM messages",
    # A CTE named like a hidden table must not make the real table readable
    "WITH messages AS (SELECT * FROM messages) SELECT * FROM messages",
    "WITH a AS (SELECT * FROM messages), messages AS (SELECT 1) SELECT * FROM a",
    # Functions with side effects, or that can exhaust the server
    "SELECT pg_sleep(10)",
    "SELECT pg_read_file('/etc/passwd')",
    "SELECT set_config('default_transaction_read_only', 'off', false)",
    "SELECT query_to_xml('DELETE FROM people', true, true, '')",
    "SELECT lo_import('/etc/passwd')",
    "SELECT dblink('host=evil', 'SELECT 1')",
    "SELECT * FROM generate_series(1, 1000000000)",
    "SELECT repeat('a', 1000000000)",
    "WITH RECURSIVE r AS (SELECT 1 UNION ALL SELECT 1 FROM r) SELECT * FROM r",
]


@pytest.mark.parametrize("sql", ALLOWED)
async def test_useful_queries_pass_and_run(db, settings, sql):
    result = await run_query(db, settings, sql)
    assert result["row_count"] == len(result["rows"])


@pytest.mark.parametrize("sql", REJECTED)
def test_unsafe_queries_are_rejected(sql):
    with pytest.raises(UnsafeQueryError):
        check_query(sql)


async def test_values_are_bound_and_never_become_sql(db, settings, book, person):
    email = person("bound")
    await book(email)
    sql = "SELECT email FROM people WHERE email = :email"
    assert (await run_query(db, settings, sql, {"email": email}))["rows"] == [{"email": email}]
    assert (await run_query(db, settings, sql, {"email": "x' OR '1'='1"}))["rows"] == []


async def test_text_that_looks_like_a_placeholder_stays_text(db, settings):
    result = await run_query(db, settings, "SELECT ' :name 10:30' AS a, :name AS b", {"name": "v"})
    assert result["rows"] == [{"a": " :name 10:30", "b": "v"}]


@pytest.mark.parametrize(
    ("sql", "params"), [("SELECT :a", {}), ("SELECT 1", {"a": 1}), ("SELECT :a", {"b": 1})]
)
def test_placeholders_and_params_must_match(sql, params):
    with pytest.raises(UnsafeQueryError, match="must match"):
        check_query(sql, params)


async def test_results_are_capped(db, settings, book, person, at):
    organizer = person()
    for hour in range(9, 13):
        await book(organizer, start=at(hour))
    small = settings.model_copy(update={"query_max_rows": 3})
    result = await run_query(db, small, "SELECT id FROM appointments ORDER BY id LIMIT 4")
    assert (result["row_count"], result["truncated"]) == (3, True)


async def test_database_errors_are_explained_to_the_caller(db, settings):
    with pytest.raises(UnsafeQueryError, match='column "nope" does not exist'):
        await run_query(db, settings, "SELECT nope FROM people")


async def test_the_database_refuses_writes_even_without_the_guard(db):
    with pytest.raises(DBAPIError, match="read-only transaction"):
        async with db.read_only() as connection:
            await connection.execute(text("DELETE FROM people"))


async def test_slow_queries_are_stopped(db):
    with pytest.raises(DBAPIError, match="statement timeout"):
        async with db.read_only() as connection:
            await connection.execute(text("SELECT pg_sleep(5)"))
