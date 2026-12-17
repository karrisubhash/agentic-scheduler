"""Scheduling rules, including what happens when requests race each other."""

import asyncio
import uuid
from datetime import datetime, time, timedelta

import pytest

from scheduler.errors import InvalidRequestError, InvalidStateError, NotFoundError, ScheduleConflictError
from scheduler.service import Caller

CALLER = Caller("rest")


async def test_booking_returns_the_organizer_first_and_each_member_once(book, person, at):
    boss, guest = person("boss"), person("asha.rao")
    booked = await book(boss, guest, guest.upper(), boss)
    assert [(m.email, m.role) for m in booked.members] == [(boss, "organizer"), (guest, "attendee")]
    assert booked.members[1].name.startswith("Asha Rao")
    assert (booked.starts_at, booked.duration_minutes, booked.status) == (at(10), 30, "scheduled")


async def test_conflict_names_the_busy_person_and_suggests_free_times(book, person, at):
    busy = person("busy")
    await book(busy, start=at(10), minutes=60)
    with pytest.raises(ScheduleConflictError) as caught:
        await book(person(), busy, start=at(10, 30))
    details = caught.value.details
    assert details["busy"] == [
        {"email": busy, "busy_from": at(10).isoformat(), "busy_until": at(11).isoformat()}
    ]
    assert details["suggested_starts"] == [at(9).isoformat(), at(9, 15).isoformat(), at(9, 30).isoformat()]


async def test_failed_booking_leaves_nothing_behind(book, person, at, service):
    busy, organizer = person("busy"), person("organizer")
    await book(busy)
    with pytest.raises(ScheduleConflictError):
        await book(organizer, busy)
    assert await service.list_appointments(member_email=organizer, include_cancelled=True) == []


async def test_back_to_back_appointments_are_allowed(book, person, at):
    someone = person()
    await book(someone, start=at(10), minutes=30)
    await book(someone, start=at(10, 30), minutes=30)
    await book(someone, start=at(9, 30), minutes=30)


async def test_simultaneous_bookings_for_one_person_produce_exactly_one(book, person, at):
    popular = person("popular")
    attempts = [book(person(), popular, start=at(10, i % 3 * 5)) for i in range(20)]
    results = await asyncio.gather(*attempts, return_exceptions=True)
    assert sum(not isinstance(r, Exception) for r in results) == 1
    assert sum(isinstance(r, ScheduleConflictError) for r in results) == 19


async def test_simultaneous_reschedules_into_one_slot_produce_exactly_one(book, person, at, service):
    shared = person("shared")
    meetings = [await book(person(), shared, start=at(9 + i)) for i in range(5)]
    moves = [service.reschedule(m.id, at(16), None, CALLER) for m in meetings]
    results = await asyncio.gather(*moves, return_exceptions=True)
    assert sum(not isinstance(r, Exception) for r in results) == 1
    assert sum(isinstance(r, ScheduleConflictError) for r in results) == 4


async def test_reschedule_keeps_the_length_and_may_overlap_its_own_old_time(book, person, at, service):
    booked = await book(person(), start=at(10), minutes=60)
    moved = await service.reschedule(booked.id, at(10, 30), None, CALLER)
    assert (moved.starts_at, moved.duration_minutes) == (at(10, 30), 60)
    longer = await service.reschedule(booked.id, at(10, 30), 90, CALLER)
    assert longer.duration_minutes == 90


async def test_reschedule_into_a_busy_time_changes_nothing(book, person, at, service):
    shared = person()
    await book(shared, start=at(14))
    other = await book(person(), shared, start=at(10))
    with pytest.raises(ScheduleConflictError):
        await service.reschedule(other.id, at(14, 15), None, CALLER)
    assert (await service.get(other.id)).starts_at == at(10)


async def test_cancelling_frees_the_time_and_is_final(book, person, at, service):
    someone = person()
    booked = await book(someone)
    cancelled = await service.cancel(booked.id, "ill", CALLER)
    assert (cancelled.status, cancelled.cancel_reason) == ("cancelled", "ill")
    await book(someone)  # the same time is free again
    for change in (
        service.cancel(booked.id, None, CALLER),
        service.reschedule(booked.id, at(15), None, CALLER),
        service.add_members(booked.id, [person()], CALLER),
    ):
        with pytest.raises(InvalidStateError):
            await change


async def test_members_can_be_added_and_removed(book, person, at, service):
    organizer, first, second = person(), person(), person()
    booked = await book(organizer, first)
    added = await service.add_members(booked.id, [first, second], CALLER)  # one is already a member
    assert {m.email for m in added.members} == {organizer, first, second}
    removed = await service.remove_members(booked.id, [first], CALLER)
    assert {m.email for m in removed.members} == {organizer, second}
    await book(first)  # no longer busy


async def test_member_changes_that_make_no_sense_are_refused(book, person, at, service):
    organizer, busy = person(), person()
    booked = await book(organizer)
    await book(busy)
    with pytest.raises(ScheduleConflictError):
        await service.add_members(booked.id, [busy], CALLER)
    with pytest.raises(InvalidRequestError):
        await service.add_members(booked.id, [organizer], CALLER)
    with pytest.raises(InvalidRequestError):
        await service.remove_members(booked.id, [organizer], CALLER)
    with pytest.raises(NotFoundError):
        await service.remove_members(booked.id, [busy], CALLER)


async def test_past_times_and_unknown_ids_are_refused(book, person, at, service):
    with pytest.raises(InvalidRequestError):
        await book(person(), start=at(10) - timedelta(days=60))
    with pytest.raises(NotFoundError):
        await service.get(uuid.uuid4())
    with pytest.raises(NotFoundError):
        await service.cancel(uuid.uuid4(), None, CALLER)


async def test_times_without_an_offset_use_the_service_timezone(book, person, at):
    naive = at(10).replace(tzinfo=None)
    assert (await book(person(), start=naive)).starts_at == at(10)


async def test_free_slots_respect_everyone_and_working_hours(book, person, at, service):
    one, two = person(), person()
    day = at(0).date()
    await book(one, start=at(9), minutes=240)
    await book(two, start=at(13, 10), minutes=220)  # until 16:50
    slots = await service.find_free_slots([one, two], day, day, 60)
    assert [s.starts_at for s in slots] == [at(17)]
    assert await service.find_free_slots([one, two], day, day, 120) == []


async def test_free_slots_can_be_searched_in_a_part_of_the_day(book, person, at, service):
    someone = person()
    day = at(0).date()
    await book(someone, start=at(15), minutes=60)
    around_3pm = await service.find_free_slots(
        [someone], day, day, 45, earliest=time(14), latest=time(17), limit=3
    )
    # 14:00 and 14:15 end by 15:00; anything later clashes until 16:00, when the meeting ends.
    assert [s.starts_at for s in around_3pm] == [at(14), at(14, 15), at(16)]
    assert all(at(14) <= s.starts_at and s.ends_at <= at(17) for s in around_3pm)
    with pytest.raises(InvalidRequestError):
        await service.find_free_slots([someone], day, day, 30, earliest=time(17), latest=time(9))


async def test_free_slots_never_include_the_past(person, settings, service):
    now = datetime.now(settings.tz)
    slots = await service.find_free_slots([person()], now.date(), now.date() + timedelta(days=2), 30)
    assert slots and all(slot.starts_at > now for slot in slots)


async def test_free_slot_search_has_limits(person, at, service):
    day = at(0).date()
    with pytest.raises(InvalidRequestError):
        await service.find_free_slots([person()], day, day - timedelta(days=1), 30)
    with pytest.raises(InvalidRequestError):
        await service.find_free_slots([person()], day, day + timedelta(days=90), 30)


async def test_audit_trail_records_every_change_with_before_and_after(book, person, at, service):
    booked = await book(person())
    conversation = uuid.uuid4()
    await service.reschedule(booked.id, at(15), None, Caller("agent", conversation))
    await service.cancel(booked.id, None, Caller("mcp"))
    trail = await service.audit_trail(booked.id)
    assert [(e.action, e.source) for e in trail] == [
        ("booked", "rest"),
        ("rescheduled", "agent"),
        ("cancelled", "mcp"),
    ]
    assert trail[0].before is None
    assert trail[1].conversation_id == conversation
    assert trail[1].before["starts_at"] == at(10).isoformat()
    assert trail[1].after["starts_at"] == at(15).isoformat()


async def test_people_search_treats_wildcards_as_text(book, person, service):
    await book(person("percy"))
    assert await service.find_people("PERCY")
    assert await service.find_people("%") == []
