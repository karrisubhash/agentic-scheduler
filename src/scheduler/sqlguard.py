"""Checks a free-form query before it reaches the database.

The query is parsed into a syntax tree and must pass an allow-list: one SELECT statement, three
known tables, known functions. The SQL that runs is generated from that tree, so the text that was
checked and the text that is executed cannot differ.

This is the first of three layers. The second is a READ ONLY transaction with a statement timeout
(db.py). The third is a database login that can only SELECT from these tables (docker/init-db.sh).
"""

import re
from dataclasses import dataclass
from typing import Any

import sqlglot
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlglot import exp
from sqlglot.optimizer.scope import Scope, traverse_scope

from scheduler.config import Settings
from scheduler.db import Database
from scheduler.errors import UnsafeQueryError

ALLOWED_TABLES = {"people", "appointments", "appointment_members"}

# Anything that writes, locks, or that sqlglot could not fully parse (exp.Command).
FORBIDDEN_NODES = (exp.DML, exp.DDL, exp.Command, exp.Into, exp.Lock, exp.Set, exp.Copy, exp.Transaction)

ALLOWED_FUNCTIONS = (
    exp.Count, exp.Sum, exp.Avg, exp.Min, exp.Max, exp.ArrayAgg, exp.GroupConcat,
    exp.Coalesce, exp.Nullif, exp.Greatest, exp.Least, exp.Case, exp.If, exp.Cast,
    exp.Lower, exp.Upper, exp.Length, exp.Trim, exp.Concat, exp.Substring,
    exp.Abs, exp.Round, exp.Floor, exp.Ceil,
    exp.CurrentTimestamp, exp.CurrentDate, exp.TimestampTrunc, exp.DateTrunc, exp.Extract, exp.TimeToStr,
    exp.RowNumber, exp.Rank, exp.DenseRank,
    exp.And, exp.Or, exp.Exists, exp.AtTimeZone,
)  # fmt: skip

SCHEMA_DESCRIPTION = """\
people(id, email, name, created_at)
appointments(id, title, description, location, starts_at, ends_at, status, cancel_reason)
appointment_members(appointment_id, person_id, role, starts_at, ends_at, status)
status is 'scheduled' or 'cancelled'; role is 'organizer' or 'attendee'; times are timestamptz."""


@dataclass(frozen=True)
class SafeQuery:
    sql: str
    params: dict[str, Any]


def check_query(sql: str, params: dict[str, Any] | None = None) -> SafeQuery:
    """Return an executable version of the query, or raise UnsafeQueryError saying what is wrong."""
    params = params or {}
    try:
        statements = [statement for statement in sqlglot.parse(sql, read="postgres") if statement]
    except sqlglot.errors.SqlglotError as exc:
        raise UnsafeQueryError("The query could not be parsed as PostgreSQL.") from exc
    if len(statements) != 1:
        raise UnsafeQueryError("Send exactly one statement.")
    tree = statements[0]
    if not isinstance(tree, exp.Query):
        raise UnsafeQueryError("Only SELECT queries are allowed.")

    cte_references = _cte_references(tree)
    for node in tree.walk():
        if isinstance(node, FORBIDDEN_NODES):
            raise UnsafeQueryError(f"{node.key.upper()} is not allowed. The query must only read data.")
        if isinstance(node, exp.With) and node.recursive:
            raise UnsafeQueryError("Recursive queries are not allowed.")
        if isinstance(node, exp.Table):
            if id(node) not in cte_references:
                _check_table(node)
        elif isinstance(node, exp.Func) and not isinstance(node, ALLOWED_FUNCTIONS):
            name = node.name if isinstance(node, exp.Anonymous) else node.sql_name()
            raise UnsafeQueryError(f"The function {name.lower()} is not allowed.")

    names = {placeholder.name for placeholder in tree.find_all(exp.Placeholder)}
    if names != set(params):
        raise UnsafeQueryError(
            "The :placeholders in the query and the keys in params must match.",
            placeholders=sorted(names),
            params=sorted(params),
        )
    return SafeQuery(sql=_render(tree), params=params)


def _cte_references(tree: exp.Query) -> set[int]:
    """Ids of the table nodes that refer to a CTE rather than to a real table.

    Comparing names is not enough: in WITH audit_log AS (SELECT * FROM audit_log) ... the inner
    name is the real table. Anything this function does not recognise is checked as a real table.
    """
    return {
        id(table)
        for scope in traverse_scope(tree)
        for table in scope.tables
        if isinstance(scope.sources.get(table.alias_or_name), Scope)
    }


def _check_table(table: exp.Table) -> None:
    if not isinstance(table.this, exp.Identifier):
        raise UnsafeQueryError("Functions cannot be used as tables.")
    name = table.name.lower()
    if table.db or table.catalog:
        raise UnsafeQueryError("Use table names without a schema.")
    if name not in ALLOWED_TABLES:
        raise UnsafeQueryError(f"The table {name} is not available.", available_tables=sorted(ALLOWED_TABLES))


def _render(tree: exp.Expression) -> str:
    """Generate SQL for sqlalchemy.text(), where only our placeholders may look like :name."""
    marker = "__bind_{}__"
    tree = tree.transform(
        lambda node: (
            exp.to_identifier(marker.format(node.name)) if isinstance(node, exp.Placeholder) else node
        )
    )
    sql = tree.sql(dialect="postgres", comments=False).replace(":", r"\:")
    return re.sub(r'"?__bind_(\w+?)__"?', r":\1", sql)


async def run_query(
    db: Database, settings: Settings, sql: str, params: dict[str, Any] | None = None
) -> dict[str, Any]:
    query = check_query(sql, params)
    limit = settings.query_max_rows
    try:
        async with db.read_only() as connection:
            result = await connection.execute(
                text(f"SELECT * FROM ({query.sql}) AS q LIMIT {limit + 1:d}"), query.params
            )
            rows = [dict(row) for row in result.mappings()]
    except DBAPIError as exc:
        # The message names the faulty column or type, which lets an agent correct its own query.
        reason = str(exc.orig).split(">: ", 1)[-1]
        raise UnsafeQueryError(f"The database rejected the query: {reason}") from exc
    return {"rows": rows[:limit], "row_count": min(len(rows), limit), "truncated": len(rows) > limit}
