"""Demo data: `python -m scheduler.seed`. Does nothing while there are upcoming appointments."""

import asyncio
from datetime import datetime, time, timedelta

from scheduler.config import get_settings
from scheduler.db import Database
from scheduler.schemas import BookRequest
from scheduler.service import Caller, SchedulingService

DEMO_USER = "demo@example.com"
APPOINTMENTS = [
    # title, hour, minutes, organizer, other members
    ("Sprint planning", 10, 60, DEMO_USER, ["priya@example.com", "rahul@example.com"]),
    ("Ride data review", 14, 30, "anita@example.com", ["priya@example.com"]),
    ("Design sync", 16, 45, DEMO_USER, ["anita@example.com"]),
]


async def main() -> None:
    settings = get_settings()
    db = Database(settings)
    service = SchedulingService(db, settings)
    now = datetime.now(settings.tz)
    if await service.list_appointments(starts_from=now, limit=1):
        print("Upcoming appointments exist. Nothing to seed.")
    else:
        day = now.date() + timedelta(days=1)
        while day.weekday() >= 5:
            day += timedelta(days=1)
        for title, hour, minutes, organizer, members in APPOINTMENTS:
            request = BookRequest(
                title=title,
                starts_at=datetime.combine(day, time(hour), settings.tz),
                duration_minutes=minutes,
                organizer_email=organizer,
                member_emails=members,
            )
            await service.book(request, Caller("seed"))
        print(f"Added {len(APPOINTMENTS)} demo appointments on {day}.")
    await db.close()


if __name__ == "__main__":
    asyncio.run(main())
