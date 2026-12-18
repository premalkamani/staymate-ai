"""Static hotel catalog: rooms, rates, policies and default hotel information.

Rates are integer paise. KV `hotel/info` may override the information texts; the
values here are the bundled fallback.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta, timezone

HOTEL_NAME = "StayMate Grand Hotel"
HOTEL_ID = "staymate-grand"
# India has no daylight saving time; a fixed offset avoids depending on a tz database
# being present in the Edge container.
HOTEL_TZ = timezone(timedelta(hours=5, minutes=30), "IST")
CURRENCY = "INR"

MAX_NIGHTS = 14
MAX_ADVANCE_DAYS = 365
MAX_GUESTS_ANY_ROOM = 4
QUOTE_TTL_SECONDS = 600
CHECK_IN_TIME = "2 PM"
CHECK_OUT_TIME = "11 AM"


@dataclass(frozen=True)
class RoomType:
    code: str
    name: str
    capacity: int
    max_guests: int
    nightly_rate_paise: int
    description: str


ROOM_TYPES: dict[str, RoomType] = {
    "standard": RoomType(
        "standard", "Standard Room", 5, 2, 250_000,
        "a queen bed, work desk and city view",
    ),
    "deluxe": RoomType(
        "deluxe", "Deluxe Room", 3, 3, 400_000,
        "a king bed plus sofa bed and a garden view",
    ),
    "suite": RoomType(
        "suite", "Suite", 2, 4, 650_000,
        "a separate living room, two bedrooms and a balcony",
    ),
}

CANCELLATION_POLICY = (
    "Cancellation is free until 24 hours before check-in, which is 2 PM on your arrival date. "
    "After that, cancellations are handled by our front desk team."
)

HOTEL_INFO_TOPICS: tuple[str, ...] = (
    "check_in_out",
    "cancellation",
    "amenities",
    "dining",
    "parking",
    "wifi",
    "pets",
    "location",
    "contact",
    "accessibility",
    "rooms",
)

DEFAULT_HOTEL_INFO: dict[str, str] = {
    "check_in_out": f"Check-in is from {CHECK_IN_TIME} and check-out is by {CHECK_OUT_TIME}.",
    "cancellation": CANCELLATION_POLICY,
    "amenities": "We have an outdoor pool open 7 AM to 9 PM, a fitness centre open 24 hours, and a spa.",
    "dining": "Our restaurant serves breakfast 7 to 10:30 AM and dinner 7 to 11 PM. Room service runs 24 hours.",
    "parking": "Guest parking is free and available on site.",
    "wifi": "Wi-Fi is free throughout the hotel.",
    "pets": "We welcome small pets in Standard rooms for a fee; please tell the front desk in advance.",
    "location": "We are in the city centre, about 30 minutes from the airport.",
    "contact": "Our front desk is available 24 hours a day.",
    "accessibility": "We have step-free access and accessible rooms; please mention any needs when booking.",
    "rooms": (
        "We offer Standard rooms for up to 2 guests at 2,500 rupees a night, Deluxe rooms for up to 3 guests "
        "at 4,000 rupees a night, and Suites for up to 4 guests at 6,500 rupees a night."
    ),
}
