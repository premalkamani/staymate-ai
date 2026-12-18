"""Strict tool input models and the common tool result envelope."""

from __future__ import annotations

import re
from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .catalog import MAX_GUESTS_ANY_ROOM, ROOM_TYPES
from .speech import CODE_PATTERN, REFERENCE_PATTERN, normalize_code, normalize_reference

RoomCode = Literal["standard", "deluxe", "suite"]

QUOTE_ID_PATTERN = re.compile(r"^q_[A-Za-z0-9_-]{22}$")
_NAME_PATTERN = re.compile(r"^[A-Za-z][A-Za-z .'\-]{0,58}[A-Za-z.]$")
_DATE_PATTERN = r"^\d{4}-\d{2}-\d{2}$"

assert set(ROOM_TYPES) == {"standard", "deluxe", "suite"}


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class AvailabilityInput(_Strict):
    check_in: str = Field(pattern=_DATE_PATTERN, description="Check-in date, YYYY-MM-DD")
    check_out: str = Field(pattern=_DATE_PATTERN, description="Check-out date, YYYY-MM-DD (exclusive)")
    guests: int = Field(ge=1, le=MAX_GUESTS_ANY_ROOM)
    room_type: Optional[RoomCode] = None


class CreateBookingInput(_Strict):
    quote_id: str
    guest_name: str = Field(min_length=2, max_length=60)
    caller_confirmed: bool = False
    confirmation_token: Optional[str] = Field(default=None, max_length=64)   # absent → phase one (read-back)
    # With a confirmation_token and caller_confirmed false: the caller declined (D-028). wants_changes true →
    # change_requested (collect new details) instead of declined.
    wants_changes: bool = False

    @field_validator("quote_id")
    @classmethod
    def _quote(cls, v: str) -> str:
        if not QUOTE_ID_PATTERN.match(v):
            raise ValueError("quote_id has an invalid format")
        return v

    @field_validator("guest_name")
    @classmethod
    def _name(cls, v: str) -> str:
        v = re.sub(r"\s+", " ", v)
        if not _NAME_PATTERN.match(v):
            raise ValueError("guest_name must contain letters, spaces, apostrophes, dots or hyphens")
        return v


class BookingAccessInput(_Strict):
    # Room for spoken forms ("five eight three seven two nine") before normalization to digits.
    reference: str = Field(max_length=120)
    verification_code: str = Field(max_length=80)

    @field_validator("reference")
    @classmethod
    def _ref(cls, v: str) -> str:
        v = normalize_reference(v)
        if not REFERENCE_PATTERN.match(v):
            raise ValueError("reference_format")
        return v

    @field_validator("verification_code")
    @classmethod
    def _code(cls, v: str) -> str:
        v = normalize_code(v)
        if not CODE_PATTERN.match(v):
            raise ValueError("code_format")
        return v


class CancelBookingInput(BookingAccessInput):
    caller_confirmed: bool = False
    confirmation_token: Optional[str] = Field(default=None, max_length=64)   # absent → phase one (read-back)


class HotelInfoInput(_Strict):
    topic: str = Field(max_length=40)


# ---------------------------------------------------------------- envelope

SUCCESS_STATUSES = frozenset({"available", "confirmed", "confirmed_code_unavailable", "found", "cancelled", "ok"})


def envelope(status: str, message: str, data: dict[str, Any] | None = None, *,
             trace_id: str, retryable: bool = False) -> dict[str, Any]:
    return {
        "ok": status in SUCCESS_STATUSES,
        "status": status,
        "message": message,
        "data": data or {},
        "retryable": retryable,
        "trace_id": trace_id,
    }


# Every status each tool can return (SPEC §6). The workflow's expression edges may only compare these.
TOOL_STATUSES: dict[str, frozenset[str]] = {
    "check_room_availability": frozenset({"available", "unavailable", "invalid_request", "booking_disabled",
                                          "temporarily_unavailable", "error"}),
    "create_booking": frozenset({"needs_confirmation", "confirmation_invalid", "declined", "change_requested", "confirmed",
                                 "confirmed_code_unavailable", "quote_expired", "quote_not_found", "conflict",
                                 "sold_out", "invalid_request", "booking_disabled", "temporarily_unavailable",
                                 "unknown_outcome", "error"}),
    "get_booking_details": frozenset({"found", "not_found", "locked", "invalid_request", "error"}),
    "cancel_booking": frozenset({"needs_confirmation", "confirmation_invalid", "declined", "cancelled", "not_cancellable",
                                 "not_found", "locked", "invalid_request", "unknown_outcome", "error"}),
    "get_hotel_information": frozenset({"ok", "unknown_topic", "invalid_request", "error"}),
}
