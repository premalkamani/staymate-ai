"""Stay-date validation and speech formatting in the hotel's timezone."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

from .catalog import HOTEL_TZ, MAX_ADVANCE_DAYS, MAX_NIGHTS

_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class StayError(ValueError):
    """A stay request that breaks a business rule. `message` is safe to speak."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class Stay:
    check_in: date
    check_out: date

    @property
    def nights(self) -> int:
        return (self.check_out - self.check_in).days


def hotel_today(now: datetime | None = None) -> date:
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    return now.astimezone(HOTEL_TZ).date()


def parse_date(value: str) -> date:
    if not isinstance(value, str) or not _ISO_DATE.match(value):
        raise StayError("invalid_date", "Please give dates as a day, month and year.")
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise StayError("invalid_date", "That date doesn't exist. Could you check it?") from None


def validate_stay(check_in: str, check_out: str, today: date) -> Stay:
    ci = parse_date(check_in)
    co = parse_date(check_out)
    if ci < today:
        raise StayError("past_date", "That check-in date is in the past.")
    if ci > today + timedelta(days=MAX_ADVANCE_DAYS):
        raise StayError("too_far", f"We take bookings up to {MAX_ADVANCE_DAYS} days ahead.")
    if co <= ci:
        raise StayError("bad_range", "The check-out date must be after the check-in date.")
    nights = (co - ci).days
    if nights > MAX_NIGHTS:
        raise StayError("too_long", f"Stays can be at most {MAX_NIGHTS} nights.")
    return Stay(ci, co)


def speak_date(d: date) -> str:
    """'Friday, 18 December 2026' — unambiguous when read aloud."""
    return f"{d.strftime('%A')}, {d.day} {d.strftime('%B %Y')}"


def speak_stay(stay: Stay) -> str:
    n = stay.nights
    return f"{n} night{'s' if n != 1 else ''}, from {speak_date(stay.check_in)} to {speak_date(stay.check_out)}"
