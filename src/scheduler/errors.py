"""Domain errors. Each interface (REST, MCP) translates them into its own format."""

from typing import Any


class SchedulingError(Exception):
    code = "scheduling_error"
    http_status = 400

    def __init__(self, message: str, **details: Any) -> None:
        super().__init__(message)
        self.message = message
        self.details = details

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, "details": self.details}


class NotFoundError(SchedulingError):
    code = "not_found"
    http_status = 404


class InvalidRequestError(SchedulingError):
    code = "invalid_request"
    http_status = 422


class ScheduleConflictError(SchedulingError):
    """A member already has an overlapping appointment."""

    code = "schedule_conflict"
    http_status = 409


class InvalidStateError(SchedulingError):
    """The appointment exists but is in the wrong state, e.g. rescheduling a cancelled one."""

    code = "invalid_state"
    http_status = 409


class UnsafeQueryError(SchedulingError):
    """The SQL guard rejected a free-form query."""

    code = "unsafe_query"
    http_status = 422
