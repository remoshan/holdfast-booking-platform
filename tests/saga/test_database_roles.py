"""Tests of the database roles that deploy/postgres gives each service.

The rest of the suite runs the API and the workers as the app role, which shows that it
suffices. These tests show what the role is refused. An SQL injection could therefore not
change the schema, reach the server's files or run a program.
"""

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine

from system import Infrastructure, Service

pytestmark = pytest.mark.anyio

# Statements that the app role must not be able to run, with part of Postgres's error message.
REFUSED = {
    "create a table": ("CREATE TABLE extra (id int)", "denied for schema public"),
    "create a temporary table": (
        "CREATE TEMPORARY TABLE extra (id int)",
        "denied to create temporary tables",
    ),
    "create a function": (
        "CREATE FUNCTION extra() RETURNS int LANGUAGE sql AS 'SELECT 1'",
        "denied for schema public",
    ),
    "create a large object": ("SELECT lo_create(0)", "denied for function lo_create"),
    "create a schema": ("CREATE SCHEMA extra", "denied for database"),
    "create an extension": ("CREATE EXTENSION pg_trgm", "denied to create extension"),
    "create a role": ("CREATE ROLE extra", "denied to create role"),
    "change a table": ("ALTER TABLE jobs ADD COLUMN extra int", "must be owner of table jobs"),
    "drop a table": ("DROP TABLE jobs", "must be owner of table jobs"),
    "truncate a table": ("TRUNCATE jobs", "denied for table jobs"),
    "switch off constraints": (
        "SET session_replication_role = 'replica'",
        "denied to set parameter",
    ),
    "become the owner": (
        "SELECT set_config('role', current_database() || '_owner', false)",
        "denied to set role",
    ),
    "read a file": ("SELECT pg_read_file('/etc/passwd')", "denied for function pg_read_file"),
    "load a file": ("COPY jobs FROM '/etc/passwd'", "denied to COPY from a file"),
    "write a file": ("COPY jobs TO '/tmp/extra'", "denied to COPY to a file"),
    "run a program": ("COPY (SELECT 1) TO PROGRAM 'true'", "external program"),
}
INSUFFICIENT_PRIVILEGE = "42501"
# Queries about the rights of a service's roles, with the expected answers.
RIGHTS = {
    "the role the service connects as": ("SELECT current_user::text", ["{service}_app"]),
    "its rights to tables": (
        "SELECT DISTINCT privilege_type FROM pg_class, aclexplode(relacl)"
        " WHERE relkind = 'r' AND relnamespace = 'public'::regnamespace"
        " AND grantee = current_user::regrole ORDER BY privilege_type",
        ["DELETE", "INSERT", "SELECT", "UPDATE"],
    ),
    "the server's own databases it may use": (
        "SELECT datname::text FROM pg_database WHERE datname IN ('postgres', 'template1')"
        " AND has_database_privilege(datname, 'CONNECT')",
        [],
    ),
    "who owns the tables": (
        "SELECT DISTINCT tableowner::text FROM pg_tables WHERE schemaname = 'public'",
        ["{service}_owner"],
    ),
    "which of its two roles have no power over the server, and belong to no other role": (
        "SELECT rolname::text FROM pg_roles WHERE starts_with(rolname, current_database())"
        " AND NOT (rolsuper OR rolcreaterole OR rolcreatedb OR rolreplication OR rolbypassrls)"
        " AND NOT EXISTS (SELECT FROM pg_auth_members WHERE member = pg_roles.oid)"
        " ORDER BY rolname",
        ["{service}_app", "{service}_owner"],
    ),
}


@pytest.mark.parametrize("service", list(Service))
async def test_a_services_role_may_do_nothing_but_read_and_write_rows(
    infrastructure: Infrastructure, service: Service
) -> None:
    engine = create_async_engine(infrastructure.database_urls[service])
    try:
        async with engine.connect() as connection:
            refusals = {
                attempt: await _refusal_of(connection, statement)
                for attempt, (statement, _) in REFUSED.items()
            }
    finally:
        await engine.dispose()

    for attempt, (_, reason) in REFUSED.items():
        sqlstate, message = refusals[attempt]
        assert sqlstate == INSUFFICIENT_PRIVILEGE, f"{attempt}: {message}"
        assert reason in message, attempt


@pytest.mark.parametrize("service", list(Service))
async def test_a_services_roles_have_the_rights_meant_for_them_and_no_more(
    infrastructure: Infrastructure, service: Service
) -> None:
    engine = create_async_engine(infrastructure.database_urls[service])
    try:
        async with engine.connect() as connection:
            answers = {
                question: list(await connection.scalars(text(query)))
                for question, (query, _) in RIGHTS.items()
            }
    finally:
        await engine.dispose()

    assert answers == {
        question: [answer.format(service=service) for answer in expected]
        for question, (_, expected) in RIGHTS.items()
    }


async def _refusal_of(connection: AsyncConnection, statement: str) -> tuple[str | None, str]:
    """Return the SQLSTATE and the message with which Postgres refuses a statement.

    The SQLSTATE is None if Postgres allowed the statement, which is then rolled back.
    """
    try:
        await connection.execute(text(statement))
    except DBAPIError as error:
        return getattr(error.orig, "sqlstate", None), str(error.orig)
    else:
        return None, "Postgres allowed it"
    finally:
        await connection.rollback()
