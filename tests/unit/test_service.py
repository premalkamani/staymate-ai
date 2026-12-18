from __future__ import annotations

from typing import Any

import pytest

from function.staymate.auth import AuthContext
from function.staymate.flags import FlagReader, HotelInfoReader
from function.staymate.kv import MemoryKV
from function.staymate.ledger_client import LedgerUnavailable
from function.staymate.security import derive_verification_code
from function.staymate.service import StayMateService
from tests.conftest import iso_in, make_settings, phase2

QID = "q_" + "Z" * 22
STATIC = AuthContext(mode="static", trace_id="t-unit", session_ref=None, caller_ref=None)
PER_CALL = AuthContext(mode="per_call", trace_id="t-call", session_ref="call:c1", caller_ref="call:c1", call_ref="c1")


class FakeLedger:
    def __init__(self, responses: dict[str, Any] | None = None) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.responses = responses or {}

    async def _respond(self, name: str, body: dict) -> dict:
        self.calls.append((name, body))
        r = self.responses.get(name)
        if isinstance(r, Exception):
            raise r
        if callable(r):
            return r(body)
        return r or {"status": "ok"}

    async def quote(self, body, trace_id, timeout_s=None):
        return await self._respond("quote", body)

    async def preview_quote(self, body, trace_id):
        return await self._respond("preview_quote", body)

    async def book(self, body, trace_id, timeout_s=None):
        return await self._respond("book", body)

    async def lookup(self, body, trace_id):
        return await self._respond("lookup", body)

    async def cancel(self, body, trace_id, timeout_s=None):
        return await self._respond("cancel", body)

    async def decline(self, body, trace_id, timeout_s=None):
        return await self._respond("decline", body)


def service(ledger: FakeLedger, enabled: bool | None = True) -> StayMateService:
    data = {} if enabled is None else {"config/flags": {"booking_enabled": enabled}}
    kv = MemoryKV(data)
    return StayMateService(make_settings(), ledger, FlagReader(kv), HotelInfoReader(kv))  # type: ignore[arg-type]


def quote_ok(body):
    return {"status": "ok", "nights": 2, "options": [
        {"room_type": o["room_type"], "available": True, "remaining": 1, "quote_id": QID,
         "total_paise": o["nightly_rate_paise"] * 2, "expires_at": 0} for o in body["options"]]}


AVAIL = {"check_in": iso_in(7), "check_out": iso_in(9), "guests": 2}
BOOKING = {"reference": "SMK7P3AX", "room_type": "deluxe", "check_in": iso_in(7), "check_out": iso_in(9),
           "nights": 2, "guests": 2, "guest_name": "Priya Sharma", "total_paise": 800_000, "status": "confirmed"}


# ---------------------------------------------------------------- availability

async def test_availability_lists_options_with_quotes():
    ledger = FakeLedger({"quote": quote_ok})
    r = await service(ledger).check_room_availability(AVAIL, STATIC)
    assert r["status"] == "available" and r["ok"]
    assert [o["room_type"] for o in r["data"]["options"]] == ["standard", "deluxe", "suite"]
    assert r["data"]["options"][1]["total_spoken"] == "8,000 rupees"
    assert ledger.calls[0][1]["session_ref"] is None


async def test_availability_filters_rooms_by_party_size():
    ledger = FakeLedger({"quote": quote_ok})
    await service(ledger).check_room_availability({**AVAIL, "guests": 3}, PER_CALL)
    sent = ledger.calls[0][1]
    assert [o["room_type"] for o in sent["options"]] == ["deluxe", "suite"]
    assert sent["session_ref"] == "call:c1"
    r = await service(FakeLedger()).check_room_availability({**AVAIL, "guests": 3, "room_type": "standard"}, STATIC)
    assert r["status"] == "unavailable" and "sleeps up to 2" in r["message"]


@pytest.mark.parametrize("enabled", [False, None])
async def test_availability_fails_closed(enabled):
    ledger = FakeLedger({"quote": quote_ok})
    r = await service(ledger, enabled).check_room_availability(AVAIL, STATIC)
    # D1: the quote runs in parallel with the flag read, but a disabled/unreadable flag still decides and no
    # option (quote id) reaches the caller.
    assert r["status"] == "booking_disabled" and "options" not in r["data"]
    assert [c[0] for c in ledger.calls] in ([], ["quote"])


@pytest.mark.parametrize("args,reason", [
    ({**AVAIL, "check_in": iso_in(-1)}, "past_date"),
    ({**AVAIL, "check_out": AVAIL["check_in"]}, "bad_range"),
    ({**AVAIL, "check_out": iso_in(30)}, "too_long"),
    ({**AVAIL, "check_in": iso_in(366), "check_out": iso_in(367)}, "too_far"),
])
async def test_availability_rejects_bad_stays(args, reason):
    ledger = FakeLedger({"quote": quote_ok})
    r = await service(ledger).check_room_availability(args, STATIC)
    assert r["status"] == "invalid_request" and r["data"]["reason"] == reason and not ledger.calls


async def test_availability_invalid_types_and_ledger_errors():
    assert (await service(FakeLedger()).check_room_availability({"guests": "many"}, STATIC))["status"] == "invalid_request"
    r = await service(FakeLedger({"quote": LedgerUnavailable("ConnectError")})).check_room_availability(AVAIL, STATIC)
    assert r["status"] == "error" and r["retryable"]
    bad_price = FakeLedger({"quote": lambda b: {"status": "ok", "options": [
        {"room_type": "suite", "available": True, "quote_id": QID, "total_paise": 1}]}})
    assert (await service(bad_price).check_room_availability(AVAIL, STATIC))["status"] == "error"
    sold = FakeLedger({"quote": lambda b: {"status": "ok", "options": [
        {"room_type": o["room_type"], "available": False} for o in b["options"]]}})
    assert (await service(sold).check_room_availability(AVAIL, STATIC))["status"] == "unavailable"


# ---------------------------------------------------------------- create_booking

async def test_create_booking_confirmed_and_code_derived():
    ledger = FakeLedger({"book": {"status": "confirmed", "replayed": False, "code_index": 0, "booking": BOOKING}})
    r = await service(ledger).create_booking(phase2({"quote_id": QID, "guest_name": "Priya Sharma", "caller_confirmed": True}), STATIC)
    assert r["status"] == "confirmed"
    sent = ledger.calls[0][1]
    assert sent["verification_code"] == derive_verification_code(b"code-key", QID) == r["data"]["verification_code"]
    assert sent["replay_only"] is False
    assert r["data"]["reference_spoken"] == "S, M, K as in Kilo, seven, P as in Papa, three, A as in Alpha, X as in X-ray"
    assert len(r["data"]["verification_code"]) == 4 and "pen ready" in r["message"]
    assert r["data"]["verification_code"] not in r["message"]          # credentials only from the speak node
    assert "payable at the hotel" in r["data"]["summary"]


async def test_create_booking_requires_confirmation():
    """caller_confirmed false with a token is the caller's no (D-028): revoke, never book."""
    ledger = FakeLedger({"decline": {"status": "declined"}})
    r = await service(ledger).create_booking(phase2({"quote_id": QID, "guest_name": "Ann Lee", "caller_confirmed": False}), STATIC)
    assert r["status"] == "declined" and [c[0] for c in ledger.calls] == ["decline"]


@pytest.mark.parametrize("enabled", [False, None])
async def test_create_booking_disabled_sends_replay_only(enabled):
    ledger = FakeLedger({"book": {"status": "booking_disabled"}})
    r = await service(ledger, enabled).create_booking(phase2({"quote_id": QID, "guest_name": "Ann Lee", "caller_confirmed": True}), STATIC)
    assert ledger.calls[0][1]["replay_only"] is True
    assert r["status"] == "booking_disabled"


@pytest.mark.parametrize("status", ["quote_expired", "quote_not_found", "conflict", "sold_out"])
async def test_create_booking_status_mapping(status):
    r = await service(FakeLedger({"book": {"status": status}})).create_booking(
        phase2({"quote_id": QID, "guest_name": "Ann Lee", "caller_confirmed": True}), STATIC)
    assert r["status"] == status and not r["ok"]


async def test_create_booking_never_claims_success_on_errors():
    for resp in (LedgerUnavailable("ConnectError"), {"status": "weird"}):  # definite failures (never sent / unknown status)
        r = await service(FakeLedger({"book": resp})).create_booking(
            phase2({"quote_id": QID, "guest_name": "Ann Lee", "caller_confirmed": True}), STATIC)
        assert r["status"] == "error" and "not been confirmed" in r["message"]


async def test_create_booking_rejects_bad_input():
    for args in ({"quote_id": "q_bad", "guest_name": "Ann Lee", "caller_confirmed": True},
                 {"quote_id": QID, "guest_name": "1234", "caller_confirmed": True},
                 {"quote_id": QID, "guest_name": "Ann Lee", "caller_confirmed": True, "caller_phone": "+1555"}):
        ledger = FakeLedger()
        assert (await service(ledger).create_booking(args, STATIC))["status"] == "invalid_request"
        assert not ledger.calls


# ---------------------------------------------------------------- lookup / cancel

async def test_lookup_and_cancel_pass_caller_ref():
    ledger = FakeLedger({"lookup": {"status": "found", "booking": BOOKING},
                         "cancel": {"status": "cancelled", "already_cancelled": False, "booking": BOOKING}})
    svc = service(ledger)
    r = await svc.get_booking_details({"reference": "sm k7p 3ax", "verification_code": "12 34 56"}, PER_CALL)
    assert r["status"] == "found" and r["data"]["guest_name"] == "Priya Sharma"
    assert ledger.calls[0][1] == {"reference": "SMK7P3AX", "verification_code": "123456", "caller_ref": "call:c1"}
    r = await svc.cancel_booking(phase2({"reference": "SMK7P3AX", "verification_code": "123456", "caller_confirmed": True}), STATIC)
    assert r["status"] == "cancelled" and ledger.calls[1][1]["caller_ref"] is None


async def test_cancel_requires_confirmation_and_maps_statuses():
    ledger = FakeLedger()
    r = await service(ledger).cancel_booking(phase2({"reference": "SMK7P3AX", "verification_code": "123456", "caller_confirmed": False}), STATIC)
    assert r["status"] == "declined" and [c[0] for c in ledger.calls] == ["decline"]
    for status in ("not_found", "locked", "not_cancellable"):
        r = await service(FakeLedger({"cancel": {"status": status}})).cancel_booking(
            phase2({"reference": "SMK7P3AX", "verification_code": "123456", "caller_confirmed": True}), STATIC)
        assert r["status"] == status
    already = FakeLedger({"cancel": {"status": "cancelled", "already_cancelled": True, "booking": BOOKING}})
    r = await service(already).cancel_booking(phase2({"reference": "SMK7P3AX", "verification_code": "123456", "caller_confirmed": True}), STATIC)
    assert r["status"] == "cancelled" and r["data"]["already_cancelled"] and "already" in r["message"]


async def test_lookup_rejects_malformed_without_ledger_call():
    ledger = FakeLedger()
    for args in ({"reference": "SM0000", "verification_code": "123456"}, {"reference": "SMK7P3AX", "verification_code": "12"}):
        assert (await service(ledger).get_booking_details(args, STATIC))["status"] == "invalid_request"
    assert not ledger.calls


# ---------------------------------------------------------------- hotel information

async def test_hotel_information():
    svc = service(FakeLedger())
    r = await svc.get_hotel_information({"topic": "Check In Out"}, STATIC)
    assert r["status"] == "ok" and "2 PM" in r["message"]
    r = await svc.get_hotel_information({"topic": "casino"}, STATIC)
    assert r["status"] == "unknown_topic" and "parking" in r["data"]["topics"]


def test_tool_messages_never_claim_a_transfer():
    """The no-transfer deployment has no transfer tool: a tool message saying "let me connect you" would make the
    model announce a transfer that never happens. The handoff step decides (transfer or front desk number)."""
    import inspect

    import function.staymate.service as svc_mod
    src = inspect.getsource(svc_mod).lower()
    assert "connect you" not in src and "transferring" not in src
