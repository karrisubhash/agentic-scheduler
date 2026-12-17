"""The scheduling rules. REST, MCP and the agent all end up here, so they cannot disagree.

Each public method is one database transaction. Double-booking is prevented by the
no_double_booking exclusion constraint, not by a check-then-insert, so it also holds when two
requests arrive at the same moment.
"""

import asyncio
import uuid
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import TypeVar

from sqlalchemy import Select, func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from scheduler.config import Settings
from scheduler.db import Database
from scheduler.errors import InvalidRequestError, InvalidStateError, NotFoundError, ScheduleConflictError
from scheduler.models import CANCELLED, SCHEDULED, Appointment, AppointmentMember, AuditLog, Person
from scheduler.schemas import AppointmentOut, AuditOut, BookRequest, MemberOut, PersonOut, Slot

T = TypeVar("T")

EXCLUSION_VIOLATION = "23P01"
RETRYABLE = {"40001", "40P01"}  # serialization failure, deadlock
MAX_ATTEMPTS = 3
SLOT_STEP = timedelta(minutes=15)
MAX_SEARCH_DAYS = 31


@dataclass(frozen=True)
class Caller:
    """Where a change came from. Stored in the audit log."""

    source: str
    conversation_id: uuid.UUID | None = None


class SchedulingService:
    def __init__(self, db: Database, settings: Settings) -> None:
        self._db = db
        self._settings = settings
        self._tz = settings.tz

    # ------------------------------------------------------------------ writes

    async def book(self, request: BookRequest, caller: Caller) -> AppointmentOut:
        starts_at = self._future(request.starts_at)
        ends_at = starts_at + timedelta(minutes=request.duration_minutes)
        organizer = request.organizer_email
        emails = _unique([organizer, *request.member_emails])

        async def work(session: AsyncSession) -> AppointmentOut:
            people = await self._ensure_people(session, emails)
            appointment = Appointment(
                id=uuid.uuid4(),
                title=request.title,
                description=request.description,
                location=request.location,
                starts_at=starts_at,
                ends_at=ends_at,
                status=SCHEDULED,
                members=[],
            )
            session.add(appointment)
            await session.flush()
            self._attach(session, appointment, people, organizer=organizer)
            await session.flush()
            return await self._finish(session, appointment.id, "booked", caller, before=None)

        return await self._write(work, emails, starts_at, ends_at)

    async def reschedule(
        self, appointment_id: uuid.UUID, starts_at: datetime, duration_minutes: int | None, caller: Caller
    ) -> AppointmentOut:
        starts_at = self._future(starts_at)
        current = await self.get(appointment_id)
        ends_at = starts_at + timedelta(minutes=duration_minutes or current.duration_minutes)

        async def work(session: AsyncSession) -> AppointmentOut:
            appointment = await self._lock(session, appointment_id)
            before = self._to_out(appointment)
            appointment.starts_at = starts_at
            appointment.ends_at = starts_at + timedelta(minutes=duration_minutes or before.duration_minutes)
            await session.flush()  # the new times cascade to appointment_members, which checks for overlaps
            return await self._finish(session, appointment_id, "rescheduled", caller, before)

        emails = [member.email for member in current.members]
        return await self._write(work, emails, starts_at, ends_at, ignore=appointment_id)

    async def cancel(self, appointment_id: uuid.UUID, reason: str | None, caller: Caller) -> AppointmentOut:
        async def work(session: AsyncSession) -> AppointmentOut:
            appointment = await self._lock(session, appointment_id)
            before = self._to_out(appointment)
            appointment.status = CANCELLED
            appointment.cancel_reason = reason
            await session.flush()
            return await self._finish(session, appointment_id, "cancelled", caller, before)

        return await self._write(work)

    async def add_members(
        self, appointment_id: uuid.UUID, emails: list[str], caller: Caller
    ) -> AppointmentOut:
        emails = _unique(emails)
        current = await self.get(appointment_id)

        async def work(session: AsyncSession) -> AppointmentOut:
            appointment = await self._lock(session, appointment_id)
            before = self._to_out(appointment)
            already = {member.email for member in before.members}
            new = [email for email in emails if email not in already]
            if not new:
                raise InvalidRequestError("Everyone listed is already a member of this appointment.")
            self._attach(session, appointment, await self._ensure_people(session, new))
            await session.flush()
            return await self._finish(session, appointment_id, "members_added", caller, before)

        return await self._write(work, emails, current.starts_at, current.ends_at, ignore=appointment_id)

    async def remove_members(
        self, appointment_id: uuid.UUID, emails: list[str], caller: Caller
    ) -> AppointmentOut:
        emails = _unique(emails)

        async def work(session: AsyncSession) -> AppointmentOut:
            appointment = await self._lock(session, appointment_id)
            before = self._to_out(appointment)
            by_email = {member.person.email: member for member in appointment.members}
            missing = [email for email in emails if email not in by_email]
            if missing:
                raise NotFoundError(f"Not a member of this appointment: {', '.join(missing)}", emails=missing)
            for email in emails:
                if by_email[email].role == "organizer":
                    raise InvalidRequestError(
                        "The organizer cannot be removed. Cancel the appointment instead."
                    )
                await session.delete(by_email[email])
            await session.flush()
            return await self._finish(session, appointment_id, "members_removed", caller, before)

        return await self._write(work)

    # ------------------------------------------------------------------- reads

    async def get(self, appointment_id: uuid.UUID) -> AppointmentOut:
        async with self._db.transaction() as session:
            return self._to_out(await self._load(session, appointment_id))

    async def list_appointments(
        self,
        *,
        member_email: str | None = None,
        starts_from: datetime | None = None,
        starts_before: datetime | None = None,
        include_cancelled: bool = False,
        limit: int = 20,
    ) -> list[AppointmentOut]:
        query = (
            _with_members(select(Appointment)).order_by(Appointment.starts_at, Appointment.id).limit(limit)
        )
        if member_email:
            attends = (
                select(AppointmentMember.appointment_id)
                .join(Person)
                .where(Person.email == member_email.strip().lower())
            )
            query = query.where(Appointment.id.in_(attends))
        if starts_from:
            query = query.where(Appointment.starts_at >= self._aware(starts_from))
        if starts_before:
            query = query.where(Appointment.starts_at < self._aware(starts_before))
        if not include_cancelled:
            query = query.where(Appointment.status == SCHEDULED)
        async with self._db.transaction() as session:
            return [self._to_out(row) for row in await session.scalars(query)]

    async def find_free_slots(
        self,
        emails: list[str],
        date_from: date,
        date_to: date,
        duration_minutes: int,
        *,
        earliest: time | None = None,
        latest: time | None = None,
        limit: int = 10,
        ignore: uuid.UUID | None = None,
    ) -> list[Slot]:
        """Times when everyone listed is free. People we don't know count as free.

        Each day is searched from `earliest` to `latest`, which default to working hours. Only the
        first `limit` slots are returned, so a caller who cares about the afternoon must ask for it.
        """
        earliest = earliest or time(self._settings.workday_start_hour)
        latest = latest or time(self._settings.workday_end_hour)
        if latest <= earliest:
            raise InvalidRequestError("latest_time must be after earliest_time.")
        if date_to < date_from:
            raise InvalidRequestError("date_to is before date_from.")
        if (date_to - date_from).days >= MAX_SEARCH_DAYS:
            raise InvalidRequestError(f"Search at most {MAX_SEARCH_DAYS} days at a time.")

        window_start = datetime.combine(date_from, time.min, self._tz)
        window_end = datetime.combine(date_to + timedelta(days=1), time.min, self._tz)
        busy_query = (
            select(AppointmentMember.starts_at, AppointmentMember.ends_at)
            .join(Person)
            .where(
                Person.email.in_(_unique(emails)),
                AppointmentMember.status == SCHEDULED,
                AppointmentMember.starts_at < window_end,
                AppointmentMember.ends_at > window_start,
            )
        )
        if ignore:
            busy_query = busy_query.where(AppointmentMember.appointment_id != ignore)
        async with self._db.transaction() as session:
            busy = [(row.starts_at, row.ends_at) for row in await session.execute(busy_query)]

        now = datetime.now(UTC)
        duration = timedelta(minutes=duration_minutes)
        slots: list[Slot] = []
        day = date_from
        while day <= date_to:
            start = datetime.combine(day, earliest, self._tz)
            day_end = datetime.combine(day, latest, self._tz)
            while start + duration <= day_end:
                end = start + duration
                clash_end = max(
                    (b_end for b_start, b_end in busy if b_start < end and b_end > start), default=None
                )
                if clash_end is not None:
                    # Jump past the clash, staying on the 15-minute grid.
                    start += SLOT_STEP * max(1, -(-(clash_end - start) // SLOT_STEP))
                    continue
                if start > now:
                    slots.append(Slot(starts_at=start, ends_at=end))
                    if len(slots) == limit:
                        return slots
                start += SLOT_STEP
            day += timedelta(days=1)
        return slots

    async def find_people(self, query: str, limit: int = 10) -> list[PersonOut]:
        needle = query.strip().lower()
        async with self._db.transaction() as session:
            rows = await session.scalars(
                select(Person)
                .where(
                    or_(
                        func.lower(Person.name).contains(needle, autoescape=True),
                        Person.email.contains(needle, autoescape=True),
                    )
                )
                .order_by(Person.name, Person.email)
                .limit(limit)
            )
            return [PersonOut.model_validate(row) for row in rows]

    async def audit_trail(self, appointment_id: uuid.UUID) -> list[AuditOut]:
        async with self._db.transaction() as session:
            await self._load(session, appointment_id)
            rows = await session.scalars(
                select(AuditLog).where(AuditLog.appointment_id == appointment_id).order_by(AuditLog.id)
            )
            return [AuditOut.model_validate(row) for row in rows]

    # --------------------------------------------------------------- internals

    async def _write(
        self,
        work: Callable[[AsyncSession], Awaitable[T]],
        emails: list[str] | None = None,
        starts_at: datetime | None = None,
        ends_at: datetime | None = None,
        ignore: uuid.UUID | None = None,
    ) -> T:
        """Run one transaction. Retries deadlocks and turns an overlap into a helpful conflict error."""
        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                async with self._db.transaction() as session:
                    return await work(session)
            except DBAPIError as exc:
                code = getattr(exc.orig, "sqlstate", None)
                if code == EXCLUSION_VIOLATION and emails and starts_at and ends_at:
                    raise await self._conflict(emails, starts_at, ends_at, ignore) from exc
                if code not in RETRYABLE or attempt == MAX_ATTEMPTS:
                    raise
                await asyncio.sleep(0.05 * attempt)
        raise AssertionError("unreachable")

    async def _conflict(
        self, emails: list[str], starts_at: datetime, ends_at: datetime, ignore: uuid.UUID | None
    ) -> ScheduleConflictError:
        query = (
            select(Person.email, AppointmentMember.starts_at, AppointmentMember.ends_at)
            .join(Person)
            .where(
                Person.email.in_(emails),
                AppointmentMember.status == SCHEDULED,
                AppointmentMember.starts_at < ends_at,
                AppointmentMember.ends_at > starts_at,
            )
            .order_by(Person.email)
        )
        if ignore:
            query = query.where(AppointmentMember.appointment_id != ignore)
        async with self._db.transaction() as session:
            busy = [
                {
                    "email": row.email,
                    "busy_from": self._iso(row.starts_at),
                    "busy_until": self._iso(row.ends_at),
                }
                for row in await session.execute(query)
            ]
        day = starts_at.astimezone(self._tz).date()
        minutes = int((ends_at - starts_at).total_seconds() // 60)
        free = await self.find_free_slots(
            emails, day, day + timedelta(days=6), minutes, limit=3, ignore=ignore
        )
        who = ", ".join(sorted({item["email"] for item in busy})) or "Someone"
        return ScheduleConflictError(
            f"{who} already has an appointment at that time.",
            busy=busy,
            suggested_starts=[self._iso(slot.starts_at) for slot in free],
        )

    async def _ensure_people(self, session: AsyncSession, emails: Iterable[str]) -> list[Person]:
        """Return the people with these addresses, creating any that are new."""
        emails = sorted(emails)  # a fixed order keeps concurrent bookings from deadlocking
        rows = [{"email": email, "name": _name_from_email(email)} for email in emails]
        await session.execute(insert(Person).values(rows).on_conflict_do_nothing(index_elements=["email"]))
        people = await session.scalars(select(Person).where(Person.email.in_(emails)).order_by(Person.email))
        return list(people)

    @staticmethod
    def _attach(
        session: AsyncSession, appointment: Appointment, people: list[Person], organizer: str | None = None
    ) -> None:
        session.add_all(
            AppointmentMember(
                appointment_id=appointment.id,
                person_id=person.id,
                role="organizer" if person.email == organizer else "attendee",
                starts_at=appointment.starts_at,
                ends_at=appointment.ends_at,
                status=appointment.status,
            )
            for person in people
        )

    async def _load(
        self, session: AsyncSession, appointment_id: uuid.UUID, *, lock: bool = False
    ) -> Appointment:
        query = _with_members(select(Appointment)).where(Appointment.id == appointment_id)
        if lock:
            query = query.with_for_update()
        appointment = await session.scalar(query.execution_options(populate_existing=True))
        if appointment is None:
            raise NotFoundError(f"No appointment with id {appointment_id}.")
        return appointment

    async def _lock(self, session: AsyncSession, appointment_id: uuid.UUID) -> Appointment:
        """Load a row for update. Only scheduled appointments may change."""
        appointment = await self._load(session, appointment_id, lock=True)
        if appointment.status != SCHEDULED:
            raise InvalidStateError("This appointment is cancelled and cannot be changed.")
        return appointment

    async def _finish(
        self,
        session: AsyncSession,
        appointment_id: uuid.UUID,
        action: str,
        caller: Caller,
        before: AppointmentOut | None,
    ) -> AppointmentOut:
        """Re-read the appointment and record the change in the same transaction."""
        session.expire_all()
        after = self._to_out(await self._load(session, appointment_id))
        session.add(
            AuditLog(
                appointment_id=appointment_id,
                action=action,
                source=caller.source,
                conversation_id=caller.conversation_id,
                before=before.model_dump(mode="json") if before else None,
                after=after.model_dump(mode="json"),
            )
        )
        return after

    def _to_out(self, appointment: Appointment) -> AppointmentOut:
        members = sorted(appointment.members, key=lambda m: (m.role != "organizer", m.person.email))
        return AppointmentOut(
            id=appointment.id,
            title=appointment.title,
            description=appointment.description,
            location=appointment.location,
            starts_at=appointment.starts_at.astimezone(self._tz),
            ends_at=appointment.ends_at.astimezone(self._tz),
            duration_minutes=int((appointment.ends_at - appointment.starts_at).total_seconds() // 60),
            status=appointment.status,
            cancel_reason=appointment.cancel_reason,
            members=[MemberOut(email=m.person.email, name=m.person.name, role=m.role) for m in members],
        )

    def _aware(self, value: datetime) -> datetime:
        return value if value.tzinfo else value.replace(tzinfo=self._tz)

    def _future(self, value: datetime) -> datetime:
        value = self._aware(value)
        if value <= datetime.now(UTC):
            raise InvalidRequestError(f"{self._iso(value)} is in the past. Choose a future time.")
        return value

    def _iso(self, value: datetime) -> str:
        return value.astimezone(self._tz).isoformat()


def _with_members(query: Select) -> Select:
    return query.options(selectinload(Appointment.members).selectinload(AppointmentMember.person))


def _unique(emails: Iterable[str]) -> list[str]:
    return list(dict.fromkeys(email.strip().lower() for email in emails))


def _name_from_email(email: str) -> str:
    return " ".join(part.capitalize() for part in email.split("@")[0].replace("_", ".").split(".") if part)
