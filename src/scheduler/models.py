"""Tables. The DDL that creates them, including the exclusion constraint, is in migrations/."""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Identity,
    Index,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

SCHEDULED = "scheduled"
CANCELLED = "cancelled"


class Base(DeclarativeBase):
    type_annotation_map = {datetime: DateTime(timezone=True), dict[str, Any]: JSONB, str: Text}


class Person(Base):
    __tablename__ = "people"

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    email: Mapped[str] = mapped_column(String(254), unique=True)
    name: Mapped[str]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class Appointment(Base):
    __tablename__ = "appointments"
    __table_args__ = (
        UniqueConstraint("id", "starts_at", "ends_at", "status"),
        Index("ix_appointments_starts_at", "starts_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    title: Mapped[str] = mapped_column(String(200))
    description: Mapped[str | None]
    location: Mapped[str | None] = mapped_column(String(200))
    starts_at: Mapped[datetime]
    ends_at: Mapped[datetime]
    status: Mapped[str] = mapped_column(String(16), default=SCHEDULED)
    cancel_reason: Mapped[str | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now(), onupdate=func.now())

    members: Mapped[list["AppointmentMember"]] = relationship(
        back_populates="appointment", cascade="all, delete-orphan", passive_updates=True
    )


class AppointmentMember(Base):
    """Who attends what.

    starts_at, ends_at and status are copies of the appointment's columns. PostgreSQL keeps them in
    sync through the composite foreign key (ON UPDATE CASCADE). They are here so that an exclusion
    constraint on this table can guarantee that nobody is double-booked.
    """

    __tablename__ = "appointment_members"
    __table_args__ = (
        ForeignKeyConstraint(
            ["appointment_id", "starts_at", "ends_at", "status"],
            ["appointments.id", "appointments.starts_at", "appointments.ends_at", "appointments.status"],
            onupdate="CASCADE",
            ondelete="CASCADE",
        ),
    )

    appointment_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    person_id: Mapped[int] = mapped_column(ForeignKey("people.id"), primary_key=True)
    role: Mapped[str] = mapped_column(String(16))
    starts_at: Mapped[datetime]
    ends_at: Mapped[datetime]
    status: Mapped[str] = mapped_column(String(16))

    appointment: Mapped[Appointment] = relationship(back_populates="members")
    person: Mapped[Person] = relationship()


class AuditLog(Base):
    """One row per change to an appointment, written in the same transaction as the change."""

    __tablename__ = "audit_log"
    __table_args__ = (Index("ix_audit_log_appointment_id", "appointment_id"),)

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    appointment_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("appointments.id", ondelete="CASCADE"))
    action: Mapped[str] = mapped_column(String(32))
    source: Mapped[str] = mapped_column(String(16))  # rest | mcp | agent | seed
    conversation_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    before: Mapped[dict[str, Any] | None]
    after: Mapped[dict[str, Any] | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class Conversation(Base):
    __tablename__ = "conversations"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_email: Mapped[str] = mapped_column(String(254))
    mode: Mapped[str] = mapped_column(String(16))  # read_write | read_only
    state: Mapped[dict[str, Any]] = mapped_column(default=dict)
    turns: Mapped[int] = mapped_column(default=0)
    busy_until: Mapped[datetime | None]  # lease that stops two requests running one conversation at once
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class Message(Base):
    __tablename__ = "messages"
    __table_args__ = (Index("ix_messages_conversation_id", "conversation_id", "id"),)

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    conversation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("conversations.id", ondelete="CASCADE"))
    turn: Mapped[int]
    payload: Mapped[dict[str, Any]]  # the message in chat-completions format
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class AgentStep(Base):
    """The agent's reasoning log: one row per decision, tool call or final answer."""

    __tablename__ = "agent_steps"
    __table_args__ = (Index("ix_agent_steps_conversation_id", "conversation_id", "id"),)

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    conversation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("conversations.id", ondelete="CASCADE"))
    turn: Mapped[int]
    step: Mapped[int]
    kind: Mapped[str] = mapped_column(String(16))  # tool_call | blocked | final | error
    planner: Mapped[str] = mapped_column(String(100))
    reasoning: Mapped[str | None]
    tool_name: Mapped[str | None] = mapped_column(String(64))
    arguments: Mapped[dict[str, Any] | None]
    result: Mapped[str | None]
    is_error: Mapped[bool] = mapped_column(default=False)
    duration_ms: Mapped[int] = mapped_column(default=0)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
