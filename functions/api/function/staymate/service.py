"""Business logic for the five MCP tools. Every method returns the SPEC §6 envelope and never raises
for business outcomes. Inputs arrive as raw dicts and are validated here, so validation failures
become speakable `invalid_request` results instead of protocol errors."""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timezone
from typing import Any, Callable

from pydantic import ValidationError

from .auth import AuthContext
from .catalog import HOTEL_INFO_TOPICS, ROOM_TYPES
from .config import Settings
from .dates import Stay, StayError, hotel_today, speak_date, speak_stay, validate_stay
from .flags import FlagReader, HotelInfoReader
from .ledger_client import LedgerClient, LedgerUnavailable
from .models import (AvailabilityInput, BookingAccessInput, CancelBookingInput, CreateBookingInput,
                     HotelInfoInput, envelope)
from .obs import log
from .pricing import speak_inr, stay_total_paise
from .security import ConfirmationError, derive_verification_code, mint_confirmation, verify_confirmation
from .speech import spell_digits, spell_name, spell_reference

TROUBLE = "I'm having trouble reaching our reservation system right now."
RESET = "none"


def _with_reset(result: dict[str, Any]) -> dict[str, Any]:
    """Tool-status variables persist for the whole call. The workflow maps `data.reset_status` of the tool
    that must run first (availability before booking, lookup before cancellation) onto the later tool's
    status variable, so a status left over from an earlier booking/cancellation can't fire an edge."""
    result["data"]["reset_status"] = RESET
    return result
BOOKING_OFF = "I'm sorry, I can't take new bookings by phone right now."
TEMP_UNAVAILABLE = "I'm sorry, I couldn't reach our booking system just now"
# Results routed to a prompt step on the caller's next turn (#33): the sentence still ends with a question, so the
# caller's answer is what moves the call on, never a silent wait.
BOOK_RECONFIRM = ('Not booked: this confirmation can no longer be used (it expired or was withdrawn). Say exactly: '
                  '"Before I book it, I need to read the details to you again. Shall I do that now?"' + " Say nothing "
                  "else and do not use another tool now: the caller's answer is handled next.")
CANCEL_RECONFIRM = ('Not cancelled: this confirmation can no longer be used (it expired or was withdrawn). Say exactly: '
                    '"Before I cancel it, I need to read the booking to you again. Shall I do that now?"' + " Say "
                    "nothing else and do not use another tool now: the caller's answer is handled next.")
# Live behaviour (2026-12-18, DEBUGLOG #33): after an MCP tool result the model always speaks once more in the SAME
# node; an expression edge on the result fires only before the caller's next turn. So the result's message gives
# the exact sentence for that moment ("Say exactly"), and it always ends with a question, so the caller's answer
# moves the call on: read-backs are spoken here and the answer goes straight to the confirm step; results that a
# speak node announces (credentials, unknown outcome, trouble) get a short bridge question instead, so nothing is
# said twice.
_ONLY = " Say nothing else and do not use another tool now: the caller's answer is handled next."
BOOK_PREPARED = 'Nothing is booked yet. Say exactly: "Here are the booking details: {readback} {question}"' + _ONLY
CANCEL_PREPARED = 'Nothing is cancelled yet. Say exactly: "Just to confirm, that\'s {readback} {question}"' + _ONLY
BOOK_QUESTION = "Would you like me to confirm this booking?"
CANCEL_QUESTION = "Would you like me to cancel this booking now?"
BOOK_DONE = ('The booking is confirmed. Say exactly: "Your booking is confirmed. Do you have a pen ready for your '
             'booking reference and verification code?"' + _ONLY)
BOOK_DONE_NO_CODE = ('The booking is confirmed, but the verification code cannot be given on this call. Say exactly: '
                     '"Your booking is confirmed. Do you have a pen ready for your booking reference?"' + _ONLY)
BOOK_UNKNOWN = ('The outcome is not known yet. Say exactly: "I\'m still waiting for our reservation system to '
                'answer. Could you stay on the line for a moment?"' + _ONLY)
BOOK_TROUBLE = ('Not booked. Say exactly: "Your booking has not been confirmed. Would you like our front desk to help '
                'with it?"' + _ONLY)
BOOK_OFF_CONFIRM = ('Not booked: new bookings by phone are switched off. Say exactly: "I wasn\'t able to complete this '
                    'booking. Would you like our front desk number?"' + _ONLY)
BOOK_TEMP = (f'Not booked: our booking system could not be reached just now, which is usually temporary. Say exactly: '
             f'"{TEMP_UNAVAILABLE}, so nothing has been booked yet. Would you like me to try again?" If the caller '
             f'says yes, use create_booking again with exactly the same values and caller_confirmed true. If they '
             f'say no, use create_booking with caller_confirmed false.')
CANCEL_DONE = ('The booking is cancelled. Say exactly: "Your booking {reference} is cancelled. Is there anything else '
               'I can help you with?"' + _ONLY)
CANCEL_ALREADY = ('Say exactly: "That booking was already cancelled. Shall I repeat its reference for your '
                  'records?"' + _ONLY)
CANCEL_UNKNOWN = ('The outcome is not known yet. Say exactly: "I\'m still waiting for our reservation system to '
                  'answer. Could you stay on the line for a moment?"' + _ONLY)
CANCEL_TROUBLE = ('Not cancelled. Say exactly: "The booking has not been cancelled. Would you like our front desk to '
                  'help with it?"' + _ONLY)
BOOK_TOO_SOON = ("Not booked: the caller cannot have heard the complete details yet. Read the full booking details "
                 "back again, exactly as given, then ask \"Would you like me to confirm this booking?\". Only after a "
                 "clear yes to that question, call create_booking again with the same values.")
CANCEL_TOO_SOON = ("Not cancelled: the caller cannot have heard the complete details yet. Read the booking back "
                   "again, then ask \"Would you like me to cancel this booking now?\". Only after a clear yes to that "
                   "question, call cancel_booking again with the same values.")
# Values written into the confirmation variables after a decline, so no later step can reuse them.
_CLEARED = {"readback": RESET, "confirmation_token": RESET, "quote_id": RESET, "guest_name": RESET}
_FORMAT_HELP = {
    "reference_format": ("The booking reference should be six digits (older references start with S M). Read back "
                         "what you heard and ask for the missing or unclear part."),
    "code_format": ("The verification code should be four digits (six for older bookings). Read back what you heard "
                    "and ask for the missing or unclear digits."),
}


def _access_input_error(e: Exception, tid: str) -> dict[str, Any]:
    """invalid_request for a malformed reference or code, saying which part and what it should look like."""
    reasons = {str(err.get("ctx", {}).get("error", "")) for err in e.errors()} if isinstance(e, ValidationError) else set()
    for reason in ("reference_format", "code_format"):
        if reason in reasons:
            return envelope("invalid_request", _FORMAT_HELP[reason], {"reason": reason}, trace_id=tid)
    return envelope("invalid_request", "I need both the booking reference and the verification code.",
                    {"reason": "missing_credentials"}, trace_id=tid)


def _stay_of(b: dict[str, Any]) -> Stay:
    return Stay(date.fromisoformat(b["check_in"]), date.fromisoformat(b["check_out"]))


def _room_name(code: str) -> str:
    room = ROOM_TYPES.get(code)
    return room.name if room else code


class StayMateService:
    def __init__(self, settings: Settings, ledger: LedgerClient, flags: FlagReader, info: HotelInfoReader,
                 now: Callable[[], datetime] = lambda: datetime.now(timezone.utc)) -> None:
        self.settings = settings
        self.ledger = ledger
        self.flags = flags
        self.info = info
        self.now = now

    # ------------------------------------------------------------ availability

    async def check_room_availability(self, args: dict[str, Any], auth: AuthContext) -> dict[str, Any]:
        return _with_reset(await self._check_room_availability(args, auth))

    async def _check_room_availability(self, args: dict[str, Any], auth: AuthContext) -> dict[str, Any]:
        tid = auth.trace_id
        try:
            m = AvailabilityInput(**args)
        except (ValidationError, TypeError):
            return envelope("invalid_request", "I need the check-in date, check-out date and number of guests.",
                            trace_id=tid)
        try:
            stay = validate_stay(m.check_in, m.check_out, hotel_today(self.now()))
        except StayError as e:
            return envelope("invalid_request", e.message, {"reason": e.code}, trace_id=tid)

        codes = [m.room_type] if m.room_type else list(ROOM_TYPES)
        fitting = [c for c in codes if ROOM_TYPES[c].max_guests >= m.guests]
        if not fitting:
            if m.room_type:
                room = ROOM_TYPES[m.room_type]
                msg = f"The {room.name} sleeps up to {room.max_guests} guests. Would a larger room work?"
            else:
                msg = "Our largest room, the Suite, sleeps up to 4 guests."
            return envelope("unavailable", msg, {"reason": "too_many_guests"}, trace_id=tid)

        body = {
            "check_in": m.check_in, "check_out": m.check_out, "guests": m.guests,
            "session_ref": auth.session_ref,
            "options": [{"room_type": c, "nightly_rate_paise": ROOM_TYPES[c].nightly_rate_paise} for c in fitting],
        }
        # The booking flag (KV, ~1 s via the binding proxy) and the quote (ledger) run in parallel. The flag still
        # decides: disabled or unreadable → booking_disabled, whatever the quote says. A quote made while the
        # flag is off is harmless: it stores an offer and holds no inventory, and create_booking re-reads the
        # flag fresh before any reservation (DEBUGLOG #27, D1).
        flag, quoted = await asyncio.gather(self.flags.booking(),
                                            self.ledger.quote(body, tid, timeout_s=self.settings.quote_timeout_s),
                                            return_exceptions=True)
        if isinstance(flag, BaseException) or flag.source == "unavailable":
            # KV could not be read: a temporary fault, not the hotel switching booking off. No edge routes on it,
            # so the call stays here and the caller can try again (DEBUGLOG #32).
            return envelope("temporarily_unavailable", f"{TEMP_UNAVAILABLE}. Say that, then offer to check again; if "
                            "the caller agrees, use check_room_availability again with the same details.",
                            {"flag_source": "unavailable"}, trace_id=tid, retryable=True)
        if not flag.enabled:
            return envelope("booking_disabled", BOOKING_OFF, {"flag_source": flag.source}, trace_id=tid)
        if isinstance(quoted, LedgerUnavailable):
            return envelope("error", TROUBLE, trace_id=tid, retryable=True)
        if isinstance(quoted, BaseException):
            raise quoted
        res = quoted
        if res.get("status") == "rate_limited":
            log("ledger_rate_limited", "warn", tool="check_room_availability", trace_id=tid)
            return envelope("booking_disabled", BOOKING_OFF, {"reason": "rate_limited"}, trace_id=tid)
        if res.get("status") != "ok":
            log("ledger_rejected", "error", tool="check_room_availability", status=res.get("status"), trace_id=tid)
            return envelope("error", TROUBLE, trace_id=tid)

        options = []
        for o in res.get("options", []):
            if not o.get("available"):
                continue
            room = ROOM_TYPES[o["room_type"]]
            total = int(o["total_paise"])
            if total != stay_total_paise(room, stay.nights):
                log("price_mismatch", "error", tool="check_room_availability", trace_id=tid)
                return envelope("error", TROUBLE, trace_id=tid)
            options.append({
                "room_type": room.code, "room_name": room.name, "quote_id": o["quote_id"],
                "nightly_spoken": speak_inr(room.nightly_rate_paise), "total_spoken": speak_inr(total),
                "total_paise": total, "rooms_left": o.get("remaining"), "description": room.description,
            })
        when = speak_stay(stay)
        if not options:
            return envelope("unavailable", f"I'm sorry, we're fully booked for {when}.",
                            {"dates_spoken": when}, trace_id=tid)
        listing = "; ".join(f"{o['room_name']} at {o['total_spoken']} in total" for o in options)
        return envelope("available", f"For {m.guests} guest{'s' if m.guests > 1 else ''}, {when}, we have: {listing}.",
                        {"dates_spoken": when, "nights": stay.nights, "check_in": m.check_in,
                         "check_out": m.check_out, "guests": m.guests, "options": options,
                         "quote_valid_minutes": 10}, trace_id=tid)

    # ------------------------------------------------------------ booking

    async def create_booking(self, args: dict[str, Any], auth: AuthContext) -> dict[str, Any]:
        tid = auth.trace_id
        try:
            m = CreateBookingInput(**args)
        except (ValidationError, TypeError):
            return envelope("invalid_request", "I need the quote and the guest's full name to make the booking.",
                            trace_id=tid)
        params = {"quote_id": m.quote_id, "guest_name": m.guest_name}
        if not m.confirmation_token:
            return await self._prepare_booking(m.quote_id, m.guest_name, auth)
        if not m.caller_confirmed:
            return await self._decline("book", m.confirmation_token, params, auth, m.wants_changes)
        issued, rejected = self._check_token(m.confirmation_token, "book", params, auth,
                                             self.settings.confirm_book_ttl_s, "create_booking")
        if rejected:
            return rejected
        # Fresh read, not the 30 s cache: turning the flag off stops new reservations at the next attempt.
        # Unreadable flag → replay_only: a reservation already committed for this quote is still returned.
        flag = await self.flags.booking(fresh=True)
        code = derive_verification_code(self.settings.code_derivation_key, m.quote_id)
        previous = ([derive_verification_code(self.settings.code_derivation_key_previous, m.quote_id)]
                    if self.settings.code_derivation_key_previous else [])
        body = {"quote_id": m.quote_id, "guest_name": m.guest_name, "verification_code": code,
                "session_ref": auth.session_ref, "replay_only": not flag.enabled, "token_issued_ms": issued}
        if previous:
            body["previous_codes"] = previous
        res, ambiguous = await self._write(self.ledger.book, body, tid, "create_booking")
        if res is None:
            if ambiguous:
                return envelope("unknown_outcome", BOOK_UNKNOWN, {"reason": "ledger_timeout"}, trace_id=tid)
            return envelope("error", BOOK_TROUBLE, trace_id=tid, retryable=True)

        status = res.get("status")
        if status == "confirmed":
            b = res["booking"]
            stay = _stay_of(b)
            ref = b["reference"]
            summary = (f"{_room_name(b['room_type'])} for {b['guests']} guest{'s' if b['guests'] > 1 else ''}, "
                       f"{speak_stay(stay)}, total {speak_inr(int(b['total_paise']))}, payable at the hotel")
            common = {"reference": ref, "reference_spoken": spell_reference(ref), "summary": summary,
                      "room_type": b["room_type"], "check_in": b["check_in"], "check_out": b["check_out"],
                      "replayed": bool(res.get("replayed"))}
            idx = res.get("code_index")
            codes = [code, *previous]
            if not isinstance(idx, int) or not 0 <= idx < len(codes):
                # Committed, but no code we can derive matches the stored hash (key rotated without
                # CODE_DERIVATION_KEY_PREVIOUS). Never speak a code that would not work.
                log("verification_code_unrecoverable", "error", tool="create_booking", trace_id=tid)
                return envelope("confirmed_code_unavailable", BOOK_DONE_NO_CODE, common, trace_id=tid)
            vc = codes[idx]
            return envelope("confirmed", BOOK_DONE, {
                **common, "verification_code": vc, "verification_code_spoken": spell_digits(vc),
            }, trace_id=tid)
        if status == "rate_limited":
            log("ledger_rate_limited", "warn", tool="create_booking", trace_id=tid)
            return envelope("booking_disabled", BOOK_OFF_CONFIRM, {"reason": "rate_limited"}, trace_id=tid)
        if status == "booking_disabled" and flag.source == "unavailable":
            # replay_only was sent because the flag could not be read after retries, and the ledger has no booking
            # for this quote: nothing was written. Temporary, so offer a retry with the same token (fail closed).
            log("booking_flag_unavailable", "warn", tool="create_booking", trace_id=tid)
            return envelope("temporarily_unavailable", BOOK_TEMP, {"reason": "flag_unavailable"}, trace_id=tid,
                            retryable=True)
        if status == "confirmation_revoked":
            log("confirmation_rejected", "warn", tool="create_booking", error_code="revoked", trace_id=tid)
            return envelope("confirmation_invalid", BOOK_RECONFIRM, {"reason": "revoked"}, trace_id=tid)
        messages = {
            "booking_disabled": (BOOK_OFF_CONFIRM, False),
            "quote_expired": ('Not booked. Say exactly: "That price has expired. Shall I check availability again?"',
                              False),
            "quote_not_found": ('Not booked. Say exactly: "I couldn\'t use that price. Shall I check availability '
                                'again?"', False),
            "conflict": ('Not booked. Say exactly: "That price has already been used. Shall I check availability '
                         'again?"', False),
            "sold_out": ('Not booked. Say exactly: "I\'m sorry, that room was just taken. Shall I look for another '
                         'option?"', False),
        }
        if status in messages:
            msg, retry = messages[status]
            return envelope(status, msg, trace_id=tid, retryable=retry)
        log("ledger_rejected", "error", tool="create_booking", status=status, trace_id=tid)
        return envelope("error", BOOK_TROUBLE, trace_id=tid)

    # ------------------------------------------------------------ lookup / cancel

    async def get_booking_details(self, args: dict[str, Any], auth: AuthContext) -> dict[str, Any]:
        return _with_reset(await self._get_booking_details(args, auth))

    async def _get_booking_details(self, args: dict[str, Any], auth: AuthContext) -> dict[str, Any]:
        tid = auth.trace_id
        try:
            m = BookingAccessInput(**args)
        except (ValidationError, TypeError) as e:
            return _access_input_error(e, tid)
        try:
            res = await self.ledger.lookup({"reference": m.reference, "verification_code": m.verification_code,
                                            "caller_ref": auth.caller_ref}, tid)
        except LedgerUnavailable:
            return envelope("error", TROUBLE, trace_id=tid, retryable=True)
        status = res.get("status")
        if status == "found":
            b = res["booking"]
            stay = _stay_of(b)
            return envelope("found", "I found the booking.", {
                "reference_spoken": spell_reference(b["reference"]), "room_name": _room_name(b["room_type"]),
                "dates_spoken": speak_stay(stay), "guests": b["guests"], "guest_name": b["guest_name"],
                "booking_status": b["status"], "total_spoken": speak_inr(int(b["total_paise"])),
                "check_in_spoken": speak_date(stay.check_in),
            }, trace_id=tid)
        return self._access_failure(status, tid, "get_booking_details")

    async def cancel_booking(self, args: dict[str, Any], auth: AuthContext) -> dict[str, Any]:
        tid = auth.trace_id
        try:
            m = CancelBookingInput(**args)
        except (ValidationError, TypeError) as e:
            return _access_input_error(e, tid)
        params = {"reference": m.reference, "verification_code": m.verification_code}
        if not m.confirmation_token:
            return await self._prepare_cancel(params, auth)
        if not m.caller_confirmed:
            return await self._decline("cancel", m.confirmation_token, params, auth, False)
        issued, rejected = self._check_token(m.confirmation_token, "cancel", params, auth,
                                             self.settings.confirm_cancel_ttl_s, "cancel_booking")
        if rejected:
            return rejected
        res, ambiguous = await self._write(self.ledger.cancel, {
            "reference": m.reference, "verification_code": m.verification_code, "caller_ref": auth.caller_ref,
            "token_issued_ms": issued,
        }, tid, "cancel_booking")
        if res is None:
            if ambiguous:
                return envelope("unknown_outcome", CANCEL_UNKNOWN, {"reason": "ledger_timeout"}, trace_id=tid)
            return envelope("error", CANCEL_TROUBLE, trace_id=tid, retryable=True)
        status = res.get("status")
        if status == "cancelled":
            b = res["booking"]
            # After an ambiguous attempt, "already cancelled" most likely means our own lost attempt did it.
            already = bool(res.get("already_cancelled")) and not ambiguous
            spoken = spell_reference(b["reference"])
            msg = CANCEL_ALREADY if already else CANCEL_DONE.format(reference=spoken)
            return envelope("cancelled", msg, {"reference_spoken": spoken,
                                               "already_cancelled": already}, trace_id=tid)
        if status == "confirmation_revoked":
            log("confirmation_rejected", "warn", tool="cancel_booking", error_code="revoked", trace_id=tid)
            return envelope("confirmation_invalid", CANCEL_RECONFIRM, {"reason": "revoked"}, trace_id=tid)
        if status == "not_cancellable":
            return envelope("not_cancellable", "Bookings within 24 hours of check-in can only be cancelled by our "
                                               "front desk team, who can help with it.", trace_id=tid)
        return self._access_failure(status, tid, "cancel_booking")

    # ------------------------------------------------------------ two-phase confirmation (D-026)

    def _token_keys(self) -> list[bytes]:
        return [k for k in (self.settings.code_derivation_key, self.settings.code_derivation_key_previous) if k]

    def _mint(self, op: str, params: dict[str, str], auth: AuthContext) -> str:
        return mint_confirmation(self.settings.code_derivation_key, op, params, auth.session_ref,
                                 self.now().timestamp())

    def _check_token(self, token: str, op: str, params: dict[str, str], auth: AuthContext, ttl_s: float,
                     tool: str) -> tuple[int | None, dict[str, Any] | None]:
        """(issued_ms, None) if the token is valid for exactly this operation; otherwise (None, result). Nothing is
        written either way. Too soon after phase one → `needs_confirmation` ("read it back again"): the caller is
        still in the confirmation step, so the workflow stays there instead of restarting the booking."""
        try:
            return verify_confirmation(self._token_keys(), token, op, params, auth.session_ref,
                                       self.now().timestamp(), self.settings.confirm_min_age_s, ttl_s), None
        except ConfirmationError as e:
            log("confirmation_rejected", "warn", tool=tool, error_code=e.reason, trace_id=auth.trace_id)
            if e.reason == "too_soon":
                return None, envelope("needs_confirmation", BOOK_TOO_SOON if op == "book" else CANCEL_TOO_SOON,
                                      {"reason": "too_soon"}, trace_id=auth.trace_id)
            return None, envelope("confirmation_invalid", BOOK_RECONFIRM if op == "book" else CANCEL_RECONFIRM,
                                  {"reason": e.reason}, trace_id=auth.trace_id)

    async def _decline(self, op: str, token: str, params: dict[str, str], auth: AuthContext,
                       wants_changes: bool) -> dict[str, Any]:
        """The caller said no to the read-back (D-028). Revokes the token at the ledger (watermark = its signed issue
        time) and clears the confirmation variables. No minimum age. An unusable token (malformed, expired, wrong
        operation or session) cannot be replayed anyway, so it is simply not sent. If the ledger cannot be reached
        the decline still stands for the call; the token then expires by its TTL (logged)."""
        tid = auth.trace_id
        tool = "create_booking" if op == "book" else "cancel_booking"
        ttl = self.settings.confirm_book_ttl_s if op == "book" else self.settings.confirm_cancel_ttl_s
        revoked = False
        try:
            issued: int | None = verify_confirmation(self._token_keys(), token, op, params, auth.session_ref,
                                                     self.now().timestamp(), 0.0, ttl)
        except ConfirmationError as e:
            issued = None
            log("decline_token_unusable", "info", tool=tool, error_code=e.reason, trace_id=tid)
        if issued is not None:
            target = ({"quote_id": params["quote_id"], "session_ref": auth.session_ref} if op == "book"
                      else {"reference": params["reference"]})
            try:
                res = await self.ledger.decline({"op": op, "token_issued_ms": issued, **target}, tid,
                                                timeout_s=self.settings.decline_timeout_s)
                status = res.get("status")
                revoked = status == "declined"
                if op == "book" and status == "consumed":
                    # Phase two already committed this quote: a no now changes nothing. Say so, never "not booked".
                    log("decline_after_commit", "warn", tool=tool, trace_id=tid)
                    return envelope("confirmation_invalid", "That booking was already confirmed earlier, so nothing "
                                    "was changed.", {"reason": "already_confirmed"}, trace_id=tid)
                if op == "cancel" and status == "cancelled":
                    return envelope("cancelled", "That booking was already cancelled.",
                                    {"reference_spoken": spell_reference(params["reference"]),
                                     "already_cancelled": True}, trace_id=tid)
            except LedgerUnavailable as e:
                log("decline_not_revoked", "warn", tool=tool, error_code=e.reason, trace_id=tid)
        log("confirmation_declined", tool=tool, revoked=revoked, wants_changes=wants_changes, trace_id=tid)
        data = {**_CLEARED, "revoked": revoked} if op == "book" else {
            "readback": RESET, "confirmation_token": RESET, "revoked": revoked}
        if op == "book" and wants_changes:
            return envelope("change_requested", "Nothing was booked. Ask what the caller would like to change, then "
                            "check availability again before offering an option.", data, trace_id=tid)
        if op == "book":
            return envelope("declined", 'Nothing was booked. Say exactly: "No problem, nothing has been booked. Is '
                            'there anything else I can help you with?"', data, trace_id=tid)
        return envelope("declined", 'The booking was not cancelled. Say exactly: "No problem, your booking stays as '
                        'it is. Is there anything else I can help you with?"', data, trace_id=tid)

    async def _prepare_booking(self, quote_id: str, guest_name: str, auth: AuthContext) -> dict[str, Any]:
        """Phase one: read the quote back and issue a token. Books nothing, writes nothing."""
        tid = auth.trace_id
        flag, preview = await asyncio.gather(
            self.flags.booking(), self.ledger.preview_quote({"quote_id": quote_id, "session_ref": auth.session_ref},
                                                            tid), return_exceptions=True)
        if isinstance(preview, LedgerUnavailable):
            return envelope("error", TROUBLE + " Nothing has been booked.", trace_id=tid, retryable=True)
        if isinstance(preview, BaseException):
            raise preview
        status = preview.get("status")
        # A consumed quote may be this caller's own booking whose response was lost: phase two lets the ledger
        # replay it (same name) or report a conflict, and it may do so even while booking is switched off
        # (recovery only, replay_only). Anything else needs the flag on.
        if status != "consumed" and (isinstance(flag, BaseException) or flag.source == "unavailable"):
            return envelope("temporarily_unavailable", f"Nothing is booked. {TEMP_UNAVAILABLE}. Say that, then offer "
                            "to try again; if the caller agrees, use create_booking again with the same quote and "
                            "name.", {"flag_source": "unavailable"}, trace_id=tid, retryable=True)
        if status != "consumed" and not flag.enabled:
            return envelope("booking_disabled", BOOKING_OFF, trace_id=tid)
        if status in ("quote_expired", "quote_not_found"):
            return envelope(status, "That price quote is no longer valid. Let me check availability again.",
                            trace_id=tid)
        q = preview.get("quote")
        if status not in ("ok", "consumed") or not isinstance(q, dict) or q.get("room_type") not in ROOM_TYPES:
            log("ledger_rejected", "error", tool="create_booking", status=status, trace_id=tid)
            return envelope("error", TROUBLE + " Nothing has been booked.", trace_id=tid)
        room = ROOM_TYPES[q["room_type"]]
        stay = _stay_of(q)
        total = int(q["total_paise"])
        if total != stay_total_paise(room, stay.nights):
            log("price_mismatch", "error", tool="create_booking", trace_id=tid)
            return envelope("error", TROUBLE + " Nothing has been booked.", trace_id=tid)
        guests = int(q["guests"])
        readback = (f"a {room.name} for {guests} guest{'s' if guests > 1 else ''}, {speak_stay(stay)}, total "
                    f"{speak_inr(total)}, payable at the hotel, in the name of {guest_name}, spelled "
                    f"{spell_name(guest_name)}.")
        return envelope("needs_confirmation", BOOK_PREPARED.format(readback=readback, question=BOOK_QUESTION), {
                            "readback": readback, "confirmation_token": self._mint("book", {
                                "quote_id": quote_id, "guest_name": guest_name}, auth),
                            "quote_id": quote_id, "guest_name": guest_name,
                            "token_valid_seconds": int(self.settings.confirm_book_ttl_s)}, trace_id=tid)

    async def _prepare_cancel(self, params: dict[str, str], auth: AuthContext) -> dict[str, Any]:
        """Phase one: verify the reference and code (same lookup and lockout as get_booking_details), read the
        booking back and issue a token. Cancels nothing."""
        tid = auth.trace_id
        try:
            res = await self.ledger.lookup({**params, "caller_ref": auth.caller_ref}, tid)
        except LedgerUnavailable:
            return envelope("error", CANCEL_TROUBLE, trace_id=tid, retryable=True)
        if res.get("status") != "found":
            return self._access_failure(res.get("status"), tid, "cancel_booking")
        b = res["booking"]
        if b.get("status") == "cancelled":
            return envelope("cancelled", CANCEL_ALREADY,
                            {"reference_spoken": spell_reference(b["reference"]), "already_cancelled": True},
                            trace_id=tid)
        guests = int(b["guests"])
        readback = (f"booking {spell_reference(b['reference'])}: a {_room_name(b['room_type'])} for {guests} "
                    f"guest{'s' if guests > 1 else ''}, {speak_stay(_stay_of(b))}.")
        return envelope("needs_confirmation", CANCEL_PREPARED.format(readback=readback, question=CANCEL_QUESTION), {
                            "readback": readback, "confirmation_token": self._mint("cancel", params, auth),
                            "token_valid_seconds": int(self.settings.confirm_cancel_ttl_s)}, trace_id=tid)

    async def _write(self, call: Callable[..., Any], body: dict[str, Any], tid: str,
                     tool: str) -> tuple[dict[str, Any] | None, bool]:
        """Run an idempotent ledger write (book with the same quote, cancel of the same reference) with
        bounded retries inside `write_budget_s`. Returns (result, ambiguous). result None → no definite
        answer; ambiguous True → an attempt may have committed, so the outcome is unknown, not "failed"."""
        s = self.settings
        loop = asyncio.get_running_loop()
        deadline = loop.time() + s.write_budget_s
        ambiguous = False
        for attempt in range(1, s.write_attempts + 1):
            remaining = deadline - loop.time()
            if remaining < 0.25:
                break
            try:
                res = await call(body, tid, timeout_s=min(s.write_attempt_timeout_s, remaining))
                if attempt > 1:
                    log("ledger_reconciled", "warn", tool=tool, attempt=attempt, status=res.get("status"),
                        after_ambiguous=ambiguous, trace_id=tid)
                return res, ambiguous
            except LedgerUnavailable as e:
                ambiguous = ambiguous or e.ambiguous
                log("ledger_retry", "warn", tool=tool, attempt=attempt, error_code=e.reason,
                    ambiguous=e.ambiguous, retryable=e.retryable, trace_id=tid)
                if not e.retryable:
                    break
                await asyncio.sleep(max(0.0, min(0.2 * attempt, deadline - loop.time() - 0.25)))
        log("ledger_write_unresolved", "error", tool=tool, ambiguous=ambiguous, trace_id=tid)
        return None, ambiguous

    def _access_failure(self, status: Any, tid: str, tool: str) -> dict[str, Any]:
        if status == "not_found":
            return envelope("not_found", "I couldn't find a booking with that reference and code.", trace_id=tid)
        if status == "locked":
            return envelope("locked", "For security, I can't access that booking right now. Our front desk "
                                      "team can help with it.", trace_id=tid)
        log("ledger_rejected", "error", tool=tool, status=status, trace_id=tid)
        return envelope("error", TROUBLE, trace_id=tid)

    # ------------------------------------------------------------ information

    async def get_hotel_information(self, args: dict[str, Any], auth: AuthContext) -> dict[str, Any]:
        tid = auth.trace_id
        try:
            m = HotelInfoInput(**args)
        except (ValidationError, TypeError):
            return envelope("invalid_request", "Which topic would you like to know about?", trace_id=tid)
        topic = m.topic.strip().lower().replace(" ", "_").replace("-", "_")
        if topic not in HOTEL_INFO_TOPICS:
            return envelope("unknown_topic", "I don't have details on that, but our front desk can help.",
                            {"topics": list(HOTEL_INFO_TOPICS)}, trace_id=tid)
        topics, source = await self.info.topics()
        return envelope("ok", topics[topic], {"topic": topic, "source": source}, trace_id=tid)
