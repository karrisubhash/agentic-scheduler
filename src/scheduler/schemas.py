"""Input and output shapes shared by the REST API and the MCP tools."""

from datetime import datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

EMAIL_PATTERN = r"^[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]+$"

Email = Annotated[
    str, StringConstraints(strip_whitespace=True, to_lower=True, max_length=254, pattern=EMAIL_PATTERN)
]
Title = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
Duration = Annotated[int, Field(ge=5, le=480, description="Length in minutes, 5 to 480")]
Members = Annotated[list[Email], Field(max_length=50)]


class MemberOut(BaseModel):
    email: str
    name: str
    role: Literal["organizer", "attendee"]


class AppointmentOut(BaseModel):
    id: UUID
    title: str
    description: str | None
    location: str | None
    starts_at: datetime
    ends_at: datetime
    duration_minutes: int
    status: Literal["scheduled", "cancelled"]
    cancel_reason: str | None
    members: list[MemberOut]


class PersonOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    email: str
    name: str


class Slot(BaseModel):
    starts_at: datetime
    ends_at: datetime


class AuditOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    action: str
    source: str
    conversation_id: UUID | None
    before: dict[str, Any] | None
    after: dict[str, Any] | None
    created_at: datetime


class BookRequest(BaseModel):
    title: Title
    starts_at: datetime = Field(description="ISO 8601. Without an offset it is read in the service timezone.")
    duration_minutes: Duration = 30
    organizer_email: Email
    member_emails: Members = []
    description: str | None = Field(default=None, max_length=2000)
    location: str | None = Field(default=None, max_length=200)


class RescheduleRequest(BaseModel):
    starts_at: datetime
    duration_minutes: Duration | None = Field(default=None, description="Omit to keep the current length")


class CancelRequest(BaseModel):
    reason: str | None = Field(default=None, max_length=500)


class AddMembersRequest(BaseModel):
    member_emails: Members = Field(min_length=1)


class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=2000)
    user_email: Email = Field(description="Who the agent acts for. Becomes the organizer of what it books.")
    conversation_id: UUID | None = Field(default=None, description="Omit to start a new conversation")
    mode: Literal["read_write", "read_only"] | None = Field(
        default=None,
        description="Fixed when the conversation starts. Default read_write. read_only blocks every change.",
    )


class StepOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    turn: int
    step: int
    kind: Literal["tool_call", "blocked", "final", "error"]
    planner: str
    reasoning: str | None
    tool_name: str | None
    arguments: dict[str, Any] | None
    result: str | None
    is_error: bool
    duration_ms: int
    created_at: datetime


class ChatResponse(BaseModel):
    conversation_id: UUID
    turn: int
    reply: str
    planner: str
    steps: list[StepOut]


class ServiceInfo(BaseModel):
    """What a client needs to know to show times correctly and to connect."""

    timezone: str
    workday_start_hour: int
    workday_end_hour: int
    planners: list[str] = Field(description="Tried in this order. 'rules' is the offline planner.")
    mcp_url: str | None = Field(description="May be relative to this server. Null when it is not known.")


class ConversationOut(BaseModel):
    id: UUID
    user_email: str
    mode: str
    state: dict[str, Any]
    messages: list[dict[str, Any]]
