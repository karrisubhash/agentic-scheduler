"""Initial schema."""

from alembic import op

revision = "0001"
down_revision = None

STATEMENTS = [
    # Lets a GiST index combine "same person" (=) with "overlapping time" (&&).
    "CREATE EXTENSION IF NOT EXISTS btree_gist",
    """
    CREATE TABLE people (
        id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        email      varchar(254) NOT NULL UNIQUE CHECK (email = lower(email)),
        name       text NOT NULL,
        created_at timestamptz NOT NULL DEFAULT now()
    )
    """,
    """
    CREATE TABLE appointments (
        id            uuid PRIMARY KEY,
        title         varchar(200) NOT NULL,
        description   text,
        location      varchar(200),
        starts_at     timestamptz NOT NULL,
        ends_at       timestamptz NOT NULL,
        status        varchar(16) NOT NULL CHECK (status IN ('scheduled', 'cancelled')),
        cancel_reason text,
        created_at    timestamptz NOT NULL DEFAULT now(),
        updated_at    timestamptz NOT NULL DEFAULT now(),
        CHECK (ends_at > starts_at),
        -- Target of the composite foreign key below.
        UNIQUE (id, starts_at, ends_at, status)
    )
    """,
    "CREATE INDEX ix_appointments_starts_at ON appointments (starts_at)",
    """
    CREATE TABLE appointment_members (
        appointment_id uuid NOT NULL,
        person_id      bigint NOT NULL REFERENCES people (id),
        role           varchar(16) NOT NULL CHECK (role IN ('organizer', 'attendee')),
        starts_at      timestamptz NOT NULL,
        ends_at        timestamptz NOT NULL,
        status         varchar(16) NOT NULL,
        PRIMARY KEY (appointment_id, person_id),
        -- Rescheduling or cancelling an appointment updates these copies automatically.
        FOREIGN KEY (appointment_id, starts_at, ends_at, status)
            REFERENCES appointments (id, starts_at, ends_at, status)
            ON UPDATE CASCADE ON DELETE CASCADE,
        -- One person cannot be in two overlapping scheduled appointments. Back-to-back is fine,
        -- because tstzrange excludes its upper bound.
        CONSTRAINT no_double_booking EXCLUDE USING gist (
            person_id WITH =, tstzrange(starts_at, ends_at) WITH &&
        ) WHERE (status = 'scheduled')
    )
    """,
    """
    CREATE TABLE audit_log (
        id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        appointment_id  uuid NOT NULL REFERENCES appointments (id) ON DELETE CASCADE,
        action          varchar(32) NOT NULL,
        source          varchar(16) NOT NULL,
        conversation_id uuid,
        before          jsonb,
        after           jsonb,
        created_at      timestamptz NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX ix_audit_log_appointment_id ON audit_log (appointment_id)",
    """
    CREATE TABLE conversations (
        id         uuid PRIMARY KEY,
        user_email varchar(254) NOT NULL,
        mode       varchar(16) NOT NULL CHECK (mode IN ('read_write', 'read_only')),
        state      jsonb NOT NULL,
        turns      integer NOT NULL,
        busy_until timestamptz,
        created_at timestamptz NOT NULL DEFAULT now()
    )
    """,
    """
    CREATE TABLE messages (
        id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        conversation_id uuid NOT NULL REFERENCES conversations (id) ON DELETE CASCADE,
        turn            integer NOT NULL,
        payload         jsonb NOT NULL,
        created_at      timestamptz NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX ix_messages_conversation_id ON messages (conversation_id, id)",
    """
    CREATE TABLE agent_steps (
        id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        conversation_id uuid NOT NULL REFERENCES conversations (id) ON DELETE CASCADE,
        turn            integer NOT NULL,
        step            integer NOT NULL,
        kind            varchar(16) NOT NULL,
        planner         varchar(100) NOT NULL,
        reasoning       text,
        tool_name       varchar(64),
        arguments       jsonb,
        result          text,
        is_error        boolean NOT NULL,
        duration_ms     integer NOT NULL,
        created_at      timestamptz NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX ix_agent_steps_conversation_id ON agent_steps (conversation_id, id)",
    # The SQL tool's login (created by docker/init-db.sh) may read these three tables and nothing else.
    """
    DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'scheduler_readonly') THEN
            GRANT USAGE ON SCHEMA public TO scheduler_readonly;
            GRANT SELECT ON people, appointments, appointment_members TO scheduler_readonly;
        END IF;
    END $$
    """,
]


def upgrade() -> None:
    for statement in STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    op.execute(
        "DROP TABLE agent_steps, messages, conversations, audit_log, "
        "appointment_members, appointments, people"
    )
