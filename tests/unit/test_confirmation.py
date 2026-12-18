"""Two-phase confirmation for create_booking and cancel_booking (D-026, DEBUGLOG #26).

Phase one (no confirmation_token) writes nothing: it reads the quote / booking back and issues a signed token
bound to the operation, its exact parameters and the session. Phase two needs that token (old enough, not
expired, unchanged parameters) and caller_confirmed true; only then does the ledger write run.
"""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from function.staymate.auth import AuthContext
from function.staymate.flags import FlagReader, HotelInfoReader
from function.staymate.kv import MemoryKV
from function.staymate.ledger_client import LedgerUnavailable
from function.staymate.security import ConfirmationError, mint_confirmation, verify_confirmation
from function.staymate.service import StayMateService
from tests.conftest import iso_in, make_settings

QID = "q_" + "Z" * 22
QID2 = "q_" + "Y" * 22
STATIC = AuthContext(mode="static", trace_id="t-unit", session_ref=None, caller_ref=None)
CALL_A = AuthContext(mode="per_call", trace_id="t-a", session_ref="call:a", caller_ref="call:a", call_ref="a")
CALL_B = AuthContext(mode="per_call", trace_id="t-b", session_ref="call:b", caller_ref="call:b", call_ref="b")
REF, CODE = "SMK7P3AX", "482913"
QUOTE = {"room_type": "deluxe", "check_in": iso_in(7), "check_out": iso_in(9), "guests": 2,
         "total_paise": 800_000, "expires_at": 0}
BOOKING = {"reference": REF, "room_type": "deluxe", "check_in": iso_in(7), "check_out": iso_in(9), "nights": 2,
           "guests": 2, "guest_name": "Priya Sharma", "total_paise": 800_000, "status": "confirmed"}


class Clock:
    def __init__(self) -> None:
        self.t = datetime.now(timezone.utc)

    def __call__(self) -> datetime:
        return self.t

    def advance(self, s: float) -> None:
        self.t += timedelta(seconds=s)


class Ledger:
    def __init__(self, **responses: Any) -> None:
        self.calls: list[tuple[str, dict, Any]] = []
        self.responses = {"preview_quote": {"status": "ok", "quote": QUOTE},
                          "book": {"status": "confirmed", "booking": BOOKING, "code_index": 0},
                          "lookup": {"status": "found", "booking": BOOKING},
                          "cancel": {"status": "cancelled", "booking": {**BOOKING, "status": "cancelled"}},
                          "decline": {"status": "declined"},
                          **responses}

    async def _r(self, name: str, body: dict, timeout_s: Any = None) -> dict:
        self.calls.append((name, body, timeout_s))
        r = self.responses[name]
        if isinstance(r, Exception):
            raise r
        return r(body) if callable(r) else r

    async def quote(self, body, trace_id, timeout_s=None):
        return await self._r("quote", body, timeout_s)

    async def preview_quote(self, body, trace_id):
        return await self._r("preview_quote", body)

    async def book(self, body, trace_id, timeout_s=None):
        return await self._r("book", body, timeout_s)

    async def lookup(self, body, trace_id):
        return await self._r("lookup", body)

    async def cancel(self, body, trace_id, timeout_s=None):
        return await self._r("cancel", body, timeout_s)

    async def decline(self, body, trace_id, timeout_s=None):
        return await self._r("decline", body, timeout_s)

    def names(self) -> list[str]:
        return [c[0] for c in self.calls]


def make(ledger: Ledger, enabled: bool = True, clock: Clock | None = None, **settings: Any):
    clock = clock or Clock()
    kv = MemoryKV({"config/flags": {"booking_enabled": enabled}})
    svc = StayMateService(make_settings(**settings), ledger, FlagReader(kv), HotelInfoReader(kv),  # type: ignore[arg-type]
                          now=clock)
    return svc, clock, kv


BOOK = {"quote_id": QID, "guest_name": "Priya Sharma"}
CANCEL = {"reference": REF, "verification_code": CODE}


async def prepare_booking(svc, auth=STATIC, args=BOOK):
    r = await svc.create_booking(dict(args), auth)
    assert r["status"] == "needs_confirmation", r
    return r["data"]["confirmation_token"]


async def prepare_cancel(svc, auth=STATIC, args=CANCEL):
    r = await svc.cancel_booking(dict(args), auth)
    assert r["status"] == "needs_confirmation", r
    return r["data"]["confirmation_token"]


# ================================================================= booking: phase one

async def test_booking_phase_one_reads_back_and_writes_nothing(logs):
    ledger = Ledger()
    svc, _, kv = make(ledger)
    before = dict(kv.data)
    r = await svc.create_booking(dict(BOOK), STATIC)
    assert r["status"] == "needs_confirmation" and r["ok"] is False      # nothing has been done yet
    d = r["data"]
    assert d["readback"].startswith("a Deluxe Room for 2 guests, ") and "8,000 rupees" in d["readback"]
    assert d["readback"].endswith("payable at the hotel, in the name of Priya Sharma, spelled P, R, I, Y, A; "
                                  "S, H, A, R, M, A.")
    # #33: the model speaks right after this result, so the result carries the exact read-back and question
    assert f'Say exactly: "Here are the booking details: {d["readback"]} Would you like me to confirm this booking?"' \
        in r["message"]
    assert d["quote_id"] == QID and d["guest_name"] == "Priya Sharma" and d["token_valid_seconds"] == 180
    assert d["confirmation_token"].startswith("c1.")
    assert "Nothing is booked yet" in r["message"]
    assert ledger.names() == ["preview_quote"] and kv.data == before            # no write anywhere
    assert ledger.calls[0][1] == {"quote_id": QID, "session_ref": None}


async def test_caller_confirmed_without_a_token_is_still_only_phase_one():
    """The live bypass (DEBUGLOG #26): the model called create_booking with caller_confirmed true right after a
    spelling yes. Without a phase-one token that can only ever produce the read-back."""
    ledger = Ledger()
    svc, _, _ = make(ledger)
    r = await svc.create_booking({**BOOK, "caller_confirmed": True}, STATIC)
    assert r["status"] == "needs_confirmation" and "book" not in ledger.names()


@pytest.mark.parametrize("preview,status", [
    ({"status": "quote_expired"}, "quote_expired"),
    ({"status": "quote_not_found"}, "quote_not_found"),
    ({"status": "ok", "quote": {**QUOTE, "total_paise": 1}}, "error"),            # price mismatch
    ({"status": "ok", "quote": {**QUOTE, "room_type": "penthouse"}}, "error"),
    ({"status": "weird"}, "error"),
])
async def test_booking_phase_one_failures_issue_no_token(preview, status):
    ledger = Ledger(preview_quote=preview)
    svc, _, _ = make(ledger)
    r = await svc.create_booking(dict(BOOK), STATIC)
    assert r["status"] == status and "confirmation_token" not in r.get("data", {})
    assert ledger.names() == ["preview_quote"]


async def test_booking_phase_one_ledger_cold_start_fails_safe():
    ledger = Ledger(preview_quote=LedgerUnavailable("ReadTimeout", ambiguous=True))
    svc, _, _ = make(ledger)
    r = await svc.create_booking(dict(BOOK), STATIC)
    assert r["status"] == "error" and r["retryable"] and "Nothing has been booked" in r["message"]


async def test_booking_phase_one_with_booking_off_issues_no_token():
    ledger = Ledger()
    svc, _, _ = make(ledger, enabled=False)
    r = await svc.create_booking(dict(BOOK), STATIC)
    assert r["status"] == "booking_disabled" and "confirmation_token" not in r.get("data", {})


# ================================================================= booking: phase two

async def test_booking_confirmed_after_read_back_and_explicit_yes():
    ledger = Ledger()
    svc, clock, _ = make(ledger)
    token = await prepare_booking(svc)
    clock.advance(6)
    r = await svc.create_booking({**BOOK, "confirmation_token": token, "caller_confirmed": True}, STATIC)
    assert r["status"] == "confirmed" and ledger.names() == ["preview_quote", "book"]
    body = ledger.calls[1][1]
    assert body["quote_id"] == QID and body["guest_name"] == "Priya Sharma" and body["replay_only"] is False


async def test_premature_phase_two_is_rejected_too_soon(logs):
    ledger = Ledger()
    svc, clock, _ = make(ledger)
    token = await prepare_booking(svc)
    clock.advance(1)                                   # less than confirm_min_age_s (6 s): no full read-back yet
    r = await svc.create_booking({**BOOK, "confirmation_token": token, "caller_confirmed": True}, STATIC)
    # D-028: stays in the confirmation step ("read it back again"), never a booking, never a restart
    assert r["status"] == "needs_confirmation" and r["data"]["reason"] == "too_soon"
    assert "Read the full booking details back again" in r["message"] and "readback" not in r["data"]
    assert "book" not in ledger.names()
    assert any(l["event"] == "confirmation_rejected" and l["error_code"] == "too_soon" for l in logs)
    assert token not in str(logs)                      # tokens are never logged


async def test_token_without_caller_confirmed_is_a_decline_that_revokes_it(logs):
    """D-028: caller_confirmed false with the token = the caller said no. The token is revoked at the ledger
    (watermark = its signed issue time), the confirmation variables are cleared, nothing is booked, and no
    minimum age applies."""
    ledger = Ledger()
    svc, clock, _ = make(ledger)
    token = await prepare_booking(svc)
    clock.advance(0.5)                                  # a decline does not wait for the minimum age
    r = await svc.create_booking({**BOOK, "confirmation_token": token}, STATIC)
    assert r["status"] == "declined" and r["data"]["revoked"] is True
    assert {k: r["data"][k] for k in ("readback", "confirmation_token", "quote_id", "guest_name")} == {
        "readback": "none", "confirmation_token": "none", "quote_id": "none", "guest_name": "none"}
    assert "book" not in ledger.names()
    (body,) = [b for n, b, _ in ledger.calls if n == "decline"]
    assert body == {"op": "book", "quote_id": QID, "session_ref": STATIC.session_ref,
                    "token_issued_ms": int(token.split(".")[1], 16)}
    assert token not in str(logs)


async def test_change_request_revokes_and_returns_to_collection():
    ledger = Ledger()
    svc, clock, _ = make(ledger)
    token = await prepare_booking(svc)
    r = await svc.create_booking({**BOOK, "confirmation_token": token, "wants_changes": True}, STATIC)
    assert r["status"] == "change_requested" and r["data"]["confirmation_token"] == "none"
    assert "check availability again" in r["message"] and "book" not in ledger.names()


async def test_phase_two_sends_the_token_time_and_a_revoked_token_cannot_book():
    ledger = Ledger(book={"status": "confirmation_revoked"})
    svc, clock, _ = make(ledger)
    token = await prepare_booking(svc)
    clock.advance(7)
    r = await svc.create_booking({**BOOK, "confirmation_token": token, "caller_confirmed": True}, STATIC)
    assert r["status"] == "confirmation_invalid" and r["data"]["reason"] == "revoked"
    (body,) = [b for n, b, _ in ledger.calls if n == "book"]
    assert body["token_issued_ms"] == int(token.split(".")[1], 16)


async def test_decline_with_an_unusable_token_still_declines_without_a_ledger_write():
    ledger = Ledger()
    svc, _, _ = make(ledger)
    r = await svc.create_booking({**BOOK, "confirmation_token": "none"}, STATIC)        # stale placeholder
    assert r["status"] == "declined" and r["data"]["revoked"] is False
    assert "decline" not in ledger.names() and "book" not in ledger.names()


async def test_decline_when_the_ledger_is_down_still_declines(logs):
    ledger = Ledger(decline=LedgerUnavailable("ConnectTimeout", ambiguous=False))
    svc, _, _ = make(ledger)
    token = await prepare_booking(svc)
    r = await svc.create_booking({**BOOK, "confirmation_token": token}, STATIC)
    assert r["status"] == "declined" and r["data"]["revoked"] is False
    assert any(l["event"] == "decline_not_revoked" for l in logs)


async def test_decline_after_a_committed_booking_never_says_not_booked():
    ledger = Ledger(decline={"status": "consumed"})
    svc, _, _ = make(ledger)
    token = await prepare_booking(svc)
    r = await svc.create_booking({**BOOK, "confirmation_token": token}, STATIC)
    assert r["status"] == "confirmation_invalid" and r["data"]["reason"] == "already_confirmed"


@pytest.mark.parametrize("change", [
    {"quote_id": QID2},                                # another option
    {"guest_name": "Priya Shah"},                      # another name
])
async def test_changed_booking_parameters_are_rejected(change):
    ledger = Ledger()
    svc, clock, _ = make(ledger)
    token = await prepare_booking(svc)
    clock.advance(6)
    r = await svc.create_booking({**BOOK, **change, "confirmation_token": token, "caller_confirmed": True}, STATIC)
    assert r["status"] == "confirmation_invalid" and r["data"]["reason"] == "mismatch"
    assert "book" not in ledger.names()


async def test_name_case_and_spacing_do_not_count_as_a_change():
    ledger = Ledger()
    svc, clock, _ = make(ledger)
    token = await prepare_booking(svc)
    clock.advance(6)
    r = await svc.create_booking({"quote_id": QID, "guest_name": "  priya   SHARMA ", "confirmation_token": token,
                                  "caller_confirmed": True}, STATIC)
    assert r["status"] == "confirmed"


@pytest.mark.parametrize("token", ["", "c1.zz.abc", "c2.18c0.AAAA", "c1.18c0", "x" * 64,
                                   "c1.18c0d4e5f00.AAAAAAAAAAAAAAAAAAAAAA"])
async def test_malformed_or_forged_tokens_are_rejected(token):
    ledger = Ledger()
    svc, _, _ = make(ledger)
    r = await svc.create_booking({**BOOK, "confirmation_token": token, "caller_confirmed": True}, STATIC)
    if token == "":
        assert r["status"] == "needs_confirmation"     # an empty token is no token: phase one again
    else:
        assert r["status"] == "confirmation_invalid" and r["data"]["reason"] in ("malformed", "mismatch")
    assert "book" not in ledger.names()


async def test_overlong_token_is_invalid_request():
    svc, _, _ = make(Ledger())
    r = await svc.create_booking({**BOOK, "confirmation_token": "c1." + "a" * 80, "caller_confirmed": True}, STATIC)
    assert r["status"] == "invalid_request"


async def test_expired_booking_token_is_rejected():
    ledger = Ledger()
    svc, clock, _ = make(ledger)
    token = await prepare_booking(svc)
    clock.advance(601)
    r = await svc.create_booking({**BOOK, "confirmation_token": token, "caller_confirmed": True}, STATIC)
    assert r["status"] == "confirmation_invalid" and r["data"]["reason"] == "expired"
    assert "book" not in ledger.names()


async def test_a_cancel_token_cannot_confirm_a_booking():
    ledger = Ledger()
    svc, clock, _ = make(ledger)
    cancel_token = await prepare_cancel(svc)
    clock.advance(6)
    r = await svc.create_booking({**BOOK, "confirmation_token": cancel_token, "caller_confirmed": True}, STATIC)
    assert r["status"] == "confirmation_invalid" and "book" not in ledger.names()


async def test_per_call_token_is_bound_to_its_session():
    ledger = Ledger()
    svc, clock, _ = make(ledger)
    token = await prepare_booking(svc, CALL_A)
    clock.advance(6)
    r = await svc.create_booking({**BOOK, "confirmation_token": token, "caller_confirmed": True}, CALL_B)
    assert r["status"] == "confirmation_invalid" and r["data"]["reason"] == "mismatch"
    r = await svc.create_booking({**BOOK, "confirmation_token": token, "caller_confirmed": True}, CALL_A)
    assert r["status"] == "confirmed"


async def test_retry_with_the_same_token_is_idempotent():
    """A lost response: the model repeats phase two with the same token. The ledger replays the reservation for
    the same quote (idempotent book), so the caller gets the same booking, never a second one."""
    replayed = {"status": "confirmed", "booking": BOOKING, "code_index": 0, "replayed": True}
    answers = iter([{"status": "confirmed", "booking": BOOKING, "code_index": 0}, replayed])
    ledger = Ledger(book=lambda b: next(answers))
    svc, clock, _ = make(ledger)
    token = await prepare_booking(svc)
    clock.advance(6)
    args = {**BOOK, "confirmation_token": token, "caller_confirmed": True}
    first = await svc.create_booking(dict(args), STATIC)
    second = await svc.create_booking(dict(args), STATIC)
    assert first["status"] == second["status"] == "confirmed"
    assert first["data"]["reference"] == second["data"]["reference"] and second["data"]["replayed"]
    books = [c[1] for c in ledger.calls if c[0] == "book"]
    assert len(books) == 2 and books[0]["quote_id"] == books[1]["quote_id"]
    assert books[0]["verification_code"] == books[1]["verification_code"]


async def test_consumed_quote_with_booking_off_can_still_be_recovered():
    """Booking switched off after a booking whose response was lost: phase one still issues a token for the
    consumed quote, and phase two asks the ledger for replay only (never a new reservation)."""
    ledger = Ledger(preview_quote={"status": "consumed", "quote": QUOTE},
                    book={"status": "confirmed", "booking": BOOKING, "code_index": 0, "replayed": True})
    svc, clock, _ = make(ledger, enabled=False)
    token = await prepare_booking(svc)
    clock.advance(6)
    r = await svc.create_booking({**BOOK, "confirmation_token": token, "caller_confirmed": True}, STATIC)
    assert r["status"] == "confirmed" and r["data"]["replayed"]
    assert ledger.calls[-1][1]["replay_only"] is True


async def test_booking_switched_off_between_phases_blocks_new_reservations():
    ledger = Ledger(book=lambda b: {"status": "booking_disabled"} if b["replay_only"] else
                    {"status": "confirmed", "booking": BOOKING, "code_index": 0})
    svc, clock, kv = make(ledger)
    token = await prepare_booking(svc)
    kv.data["config/flags"] = {"booking_enabled": False}        # phase two reads the flag fresh
    clock.advance(6)
    r = await svc.create_booking({**BOOK, "confirmation_token": token, "caller_confirmed": True}, STATIC)
    assert r["status"] == "booking_disabled" and ledger.calls[-1][1]["replay_only"] is True


async def test_declined_booking_never_reaches_the_ledger_write():
    ledger = Ledger()
    svc, clock, _ = make(ledger)
    await prepare_booking(svc)
    clock.advance(30)                                  # the caller says no: the workflow makes no second call
    assert ledger.names() == ["preview_quote"]


async def test_token_from_previous_code_key_is_accepted_during_rotation():
    ledger = Ledger()
    old, clock, _ = make(ledger, code_derivation_key=b"old-key")
    token = await prepare_booking(old)
    new, _, _ = make(ledger, clock=clock, code_derivation_key=b"new-key", code_derivation_key_previous=b"old-key")
    clock.advance(6)
    r = await new.create_booking({**BOOK, "confirmation_token": token, "caller_confirmed": True}, STATIC)
    assert r["status"] == "confirmed"
    gone, _, _ = make(ledger, clock=clock, code_derivation_key=b"new-key")
    r = await gone.create_booking({**BOOK, "confirmation_token": token, "caller_confirmed": True}, STATIC)
    assert r["status"] == "confirmation_invalid"


async def test_booking_unknown_outcome_still_reported_after_confirmation():
    ledger = Ledger(book=LedgerUnavailable("ReadTimeout", ambiguous=True))
    svc, clock, _ = make(ledger, write_budget_s=0.6, write_attempt_timeout_s=0.1)
    token = await prepare_booking(svc)
    clock.advance(6)
    r = await svc.create_booking({**BOOK, "confirmation_token": token, "caller_confirmed": True}, STATIC)
    assert r["status"] == "unknown_outcome"


# ================================================================= cancellation

async def test_cancel_phase_one_verifies_reads_back_and_cancels_nothing():
    ledger = Ledger()
    svc, _, _ = make(ledger)
    r = await svc.cancel_booking(dict(CANCEL), STATIC)
    assert r["status"] == "needs_confirmation"
    assert r["data"]["readback"].startswith("booking S M K 7 P 3 A X: a Deluxe Room for 2 guests, ") or \
        "Deluxe Room for 2 guests" in r["data"]["readback"]
    assert "Priya" not in r["data"]["readback"] and r["data"]["token_valid_seconds"] == 180
    assert ledger.names() == ["lookup"]
    assert "Nothing is cancelled yet" in r["message"]


@pytest.mark.parametrize("lookup,status", [({"status": "not_found"}, "not_found"),
                                           ({"status": "locked"}, "locked"),
                                           (LedgerUnavailable("ReadTimeout", ambiguous=True), "error")])
async def test_cancel_phase_one_failures_issue_no_token(lookup, status):
    ledger = Ledger(lookup=lookup)
    svc, _, _ = make(ledger)
    r = await svc.cancel_booking(dict(CANCEL), STATIC)
    assert r["status"] == status and "confirmation_token" not in r.get("data", {})
    assert "cancel" not in ledger.names()


async def test_cancel_phase_one_on_an_already_cancelled_booking():
    ledger = Ledger(lookup={"status": "found", "booking": {**BOOKING, "status": "cancelled"}})
    svc, _, _ = make(ledger)
    r = await svc.cancel_booking(dict(CANCEL), STATIC)
    assert r["status"] == "cancelled" and r["data"]["already_cancelled"] and "cancel" not in ledger.names()


async def test_cancel_after_read_back_and_explicit_yes():
    ledger = Ledger()
    svc, clock, _ = make(ledger)
    token = await prepare_cancel(svc)
    clock.advance(6)
    r = await svc.cancel_booking({**CANCEL, "confirmation_token": token, "caller_confirmed": True}, STATIC)
    assert r["status"] == "cancelled" and ledger.names() == ["lookup", "cancel"]


async def test_cancel_with_spoken_spacing_matches_the_token():
    ledger = Ledger()
    svc, clock, _ = make(ledger)
    token = await prepare_cancel(svc)
    clock.advance(6)
    r = await svc.cancel_booking({"reference": "smk 7p3-ax", "verification_code": "482 913",
                                  "confirmation_token": token, "caller_confirmed": True}, STATIC)
    assert r["status"] == "cancelled"


@pytest.mark.parametrize("args,advance,reason", [
    ({**CANCEL, "caller_confirmed": True}, 181, "expired"),
    ({**CANCEL, "reference": "SMK7P3AY", "caller_confirmed": True}, 6, "mismatch"),
    ({**CANCEL, "verification_code": "482914", "caller_confirmed": True}, 6, "mismatch"),
])
async def test_invalid_cancel_confirmations_cancel_nothing(args, advance, reason):
    ledger = Ledger()
    svc, clock, _ = make(ledger)
    token = await prepare_cancel(svc)
    clock.advance(advance)
    r = await svc.cancel_booking({**args, "confirmation_token": token}, STATIC)
    assert r["status"] == "confirmation_invalid" and r["data"]["reason"] == reason
    assert "cancel" not in ledger.names()


async def test_cancel_too_soon_stays_in_confirmation():
    ledger = Ledger()
    svc, clock, _ = make(ledger)
    token = await prepare_cancel(svc)
    clock.advance(1)
    r = await svc.cancel_booking({**CANCEL, "confirmation_token": token, "caller_confirmed": True}, STATIC)
    assert r["status"] == "needs_confirmation" and r["data"]["reason"] == "too_soon"
    assert "cancel" not in ledger.names()


async def test_cancel_token_without_caller_confirmed_is_a_decline_that_revokes_it():
    ledger = Ledger()
    svc, clock, _ = make(ledger)
    token = await prepare_cancel(svc)
    r = await svc.cancel_booking({**CANCEL, "confirmation_token": token}, STATIC)
    assert r["status"] == "declined" and r["data"]["revoked"] is True
    assert r["data"]["confirmation_token"] == "none" and r["data"]["readback"] == "none"
    assert "cancel" not in ledger.names()
    (body,) = [b for n, b, _ in ledger.calls if n == "decline"]
    assert body == {"op": "cancel", "reference": REF, "token_issued_ms": int(token.split(".")[1], 16)}
    clock.advance(7)
    ledger.responses["cancel"] = {"status": "confirmation_revoked"}
    r = await svc.cancel_booking({**CANCEL, "confirmation_token": token, "caller_confirmed": True}, STATIC)
    assert r["status"] == "confirmation_invalid" and r["data"]["reason"] == "revoked"


async def test_cancel_caller_confirmed_without_token_is_phase_one():
    ledger = Ledger()
    svc, _, _ = make(ledger)
    r = await svc.cancel_booking({**CANCEL, "caller_confirmed": True}, STATIC)
    assert r["status"] == "needs_confirmation" and "cancel" not in ledger.names()


async def test_a_booking_token_cannot_confirm_a_cancellation():
    ledger = Ledger()
    svc, clock, _ = make(ledger)
    token = await prepare_booking(svc)
    clock.advance(6)
    r = await svc.cancel_booking({**CANCEL, "confirmation_token": token, "caller_confirmed": True}, STATIC)
    assert r["status"] == "confirmation_invalid" and "cancel" not in ledger.names()


async def test_cancel_retry_with_the_same_token_is_idempotent():
    answers = iter([LedgerUnavailable("ReadTimeout", ambiguous=True),
                    {"status": "cancelled", "booking": {**BOOKING, "status": "cancelled"}, "already_cancelled": True}])

    def cancel(body):
        a = next(answers)
        if isinstance(a, Exception):
            raise a
        return a
    ledger = Ledger(cancel=cancel)
    svc, clock, _ = make(ledger)
    token = await prepare_cancel(svc)
    clock.advance(6)
    r = await svc.cancel_booking({**CANCEL, "confirmation_token": token, "caller_confirmed": True}, STATIC)
    # the first attempt may have committed: "already cancelled" after it is our own cancellation
    assert r["status"] == "cancelled" and r["data"]["already_cancelled"] is False
    assert ledger.names().count("cancel") == 2


async def test_declined_cancellation_never_reaches_the_ledger_write():
    ledger = Ledger()
    svc, clock, _ = make(ledger)
    await prepare_cancel(svc)
    clock.advance(30)
    assert ledger.names() == ["lookup"]


# ================================================================= token primitives

def test_token_verify_reasons():
    key, now = b"k", time.time()
    params = {"quote_id": QID, "guest_name": "Priya Sharma"}
    tok = mint_confirmation(key, "book", params, None, now)
    verify_confirmation([key], tok, "book", params, None, now + 5, 4, 600)
    for kwargs, reason in (({"now_s": now + 1}, "too_soon"), ({"now_s": now + 601}, "expired"),
                           ({"now_s": now - 10}, "expired"), ({"keys": [b"other"]}, "mismatch"),
                           ({"session": "call:x"}, "mismatch"),
                           ({"op": "cancel", "params": {"reference": QID, "verification_code": "Priya Sharma"}},
                            "mismatch")):
        args = {"keys": [key], "token": tok, "op": "book", "params": params, "session": None, "now_s": now + 5,
                "min_age_s": 4, "ttl_s": 600, **kwargs}
        with pytest.raises(ConfirmationError) as e:
            verify_confirmation(**args)
        assert e.value.reason == reason, kwargs


# ================================================================= availability: parallel flag + quote (D1)

class SlowKV(MemoryKV):
    def __init__(self, data, delay_s: float) -> None:
        super().__init__(data)
        self.delay_s = delay_s


async def test_availability_reads_flag_and_quotes_in_parallel():
    def quote_ok(body):
        return {"status": "ok", "options": [
            {"room_type": o["room_type"], "available": True, "remaining": 1, "quote_id": QID,
             "total_paise": o["nightly_rate_paise"] * 2} for o in body["options"]]}

    class SlowLedger(Ledger):
        async def quote(self, body, trace_id, timeout_s=None):
            await asyncio.sleep(0.3)
            return await self._r("quote", body, timeout_s)

    ledger = SlowLedger(quote=quote_ok)
    kv = SlowKV({"config/flags": {"booking_enabled": True}}, 0.3)
    svc = StayMateService(make_settings(), ledger, FlagReader(kv), HotelInfoReader(kv))  # type: ignore[arg-type]
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    r = await svc.check_room_availability({"check_in": iso_in(7), "check_out": iso_in(9), "guests": 2}, STATIC)
    took = loop.time() - t0
    assert r["status"] == "available"
    assert took < 0.5, f"flag and quote ran one after the other ({took:.2f} s)"     # sequential would be ≥ 0.6
    assert ledger.calls[0][2] == 8.0                                                 # C2: quote timeout


async def test_unreadable_flag_fails_closed_even_with_a_good_quote():
    ledger = Ledger(quote={"status": "ok", "options": []})
    kv = MemoryKV({"config/flags": {"booking_enabled": True}})
    kv.fail = True
    svc = StayMateService(make_settings(), ledger, FlagReader(kv), HotelInfoReader(kv))  # type: ignore[arg-type]
    r = await svc.check_room_availability({"check_in": iso_in(7), "check_out": iso_in(9), "guests": 2}, STATIC)
    # #32: an unreadable flag is a temporary fault, not "booking is off": no sticky edge, retry offered
    assert r["status"] == "temporarily_unavailable" and r["data"]["flag_source"] == "unavailable"
    assert r["retryable"] is True and "can't take new bookings" not in r["message"]


async def test_cold_ledger_quote_timeout_is_a_retryable_error_not_unavailable():
    ledger = Ledger(quote=LedgerUnavailable("ReadTimeout", ambiguous=True))
    svc, _, _ = make(ledger)
    r = await svc.check_room_availability({"check_in": iso_in(7), "check_out": iso_in(9), "guests": 2}, STATIC)
    assert r["status"] == "error" and r["retryable"] and "options" not in r.get("data", {})
    assert ledger.calls[0][2] == 8.0


async def test_invalid_stay_never_reaches_flag_or_ledger():
    ledger = Ledger()
    svc, _, _ = make(ledger)
    r = await svc.check_room_availability({"check_in": iso_in(-1), "check_out": iso_in(2), "guests": 2}, STATIC)
    assert r["status"] == "invalid_request" and ledger.calls == []


# ================================================================= timeout budget (C2)

def test_every_tool_worst_case_fits_the_mcp_tool_timeout():
    s = make_settings()
    kv = s.kv_timeout_s                                 # one KV call (hotel info)
    flag = s.flag_budget_s + 0.1                        # flag read with one retry and its backoff (#32)
    worst = {
        "check_room_availability": max(flag, s.quote_timeout_s),                # parallel (D1)
        "create_booking phase one": max(flag, s.ledger_timeout_s),              # flag ∥ preview
        "create_booking phase two": flag + s.write_budget_s,                    # fresh flag, then writes
        "get_booking_details": s.ledger_timeout_s,
        "cancel_booking phase one": s.ledger_timeout_s,
        "cancel_booking phase two": s.write_budget_s,
        "decline (book or cancel)": s.decline_timeout_s,
        "get_hotel_information": kv,
    }
    for tool, seconds in worst.items():
        assert seconds + 1.0 < s.mcp_tool_timeout_s, (tool, seconds)             # ≥ 1 s margin for transport
    assert s.mcp_tool_timeout_s == 15.0 and s.quote_timeout_s == 8.0
    assert s.write_attempt_timeout_s == 3.0 and s.write_budget_s == 8.0 and s.ledger_timeout_s == 4.0
    assert s.dv_deadline_ms == 3500
    assert s.confirm_book_ttl_s == s.confirm_cancel_ttl_s == 180.0 and s.confirm_min_age_s == 6.0
