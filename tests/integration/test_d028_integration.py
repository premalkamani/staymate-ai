"""D-028 against the real ledger bridge/core over localhost HTTP: numeric credentials, decline revocation,
change requests, conversation-id log correlation. [Local-HTTP]/[Sim] — not live platform evidence."""

from __future__ import annotations

import re

from tests.conftest import iso_in

CI, CO = iso_in(30), iso_in(32)
NAME = "Asha Verma"                      # synthetic


async def quote(h, room="standard"):
    r = await h.tool("check_room_availability", {"check_in": CI, "check_out": CO, "guests": 2, "room_type": room})
    assert r["status"] == "available", r
    return r["data"]["options"][0]["quote_id"]


async def phase_one(h, qid, name=NAME):
    r = await h.tool("create_booking", {"quote_id": qid, "guest_name": name}, two_phase=False)
    assert r["status"] == "needs_confirmation", r
    return r["data"]["confirmation_token"]


async def test_new_bookings_get_six_digit_references_and_four_digit_codes(harness):
    done = await harness.tool("create_booking", {"quote_id": await quote(harness), "guest_name": NAME,
                                                 "caller_confirmed": True})
    assert done["status"] == "confirmed"
    ref, code = done["data"]["reference"], done["data"]["verification_code"]
    assert re.fullmatch(r"\d{6}", ref) and re.fullmatch(r"\d{4}", code)
    assert done["data"]["reference_spoken"] == ", ".join(
        ["zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine"][int(c)] for c in ref)
    # Spoken forms are accepted for lookup.
    words = " ".join(["zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine"][int(c)] for c in ref)
    found = await harness.tool("get_booking_details", {"reference": words, "verification_code": " ".join(code)})
    assert found["status"] == "found"
    wrong = await harness.tool("get_booking_details", {"reference": ref, "verification_code": f"{(int(code) + 1) % 10000:04d}"})
    assert wrong["status"] == "not_found"


async def test_malformed_credentials_say_which_part_is_wrong(harness):
    r = await harness.tool("get_booking_details", {"reference": "58372", "verification_code": "4826"})
    assert r["status"] == "invalid_request" and r["data"]["reason"] == "reference_format"
    r = await harness.tool("get_booking_details", {"reference": "583729", "verification_code": "482"})
    assert r["status"] == "invalid_request" and r["data"]["reason"] == "code_format"


async def test_declined_booking_token_is_revoked_and_a_fresh_phase_one_works(harness):
    qid = await quote(harness)
    token = await phase_one(harness, qid)
    no = await harness.tool("create_booking", {"quote_id": qid, "guest_name": NAME, "confirmation_token": token},
                            two_phase=False)
    assert no["status"] == "declined" and no["data"]["revoked"] is True and no["data"]["confirmation_token"] == "none"
    replay = await harness.tool("create_booking", {"quote_id": qid, "guest_name": NAME, "confirmation_token": token,
                                                   "caller_confirmed": True}, two_phase=False)
    assert replay["status"] == "confirmation_invalid" and replay["data"]["reason"] == "revoked"
    # Repeated decline of the same token: still declined, and a NEW phase one is not affected.
    again = await harness.tool("create_booking", {"quote_id": qid, "guest_name": NAME, "confirmation_token": token},
                               two_phase=False)
    assert again["status"] == "declined"
    fresh = await phase_one(harness, qid)
    ok = await harness.tool("create_booking", {"quote_id": qid, "guest_name": NAME, "confirmation_token": fresh,
                                               "caller_confirmed": True}, two_phase=False)
    assert ok["status"] == "confirmed"
    retry = await harness.tool("create_booking", {"quote_id": qid, "guest_name": NAME, "confirmation_token": fresh,
                                                  "caller_confirmed": True}, two_phase=False)
    assert retry["status"] == "confirmed" and retry["data"]["replayed"]          # idempotent retry still works


async def test_change_request_revokes_the_old_confirmation(harness):
    qid = await quote(harness)
    token = await phase_one(harness, qid)
    change = await harness.tool("create_booking", {"quote_id": qid, "guest_name": NAME, "confirmation_token": token,
                                                   "wants_changes": True}, two_phase=False)
    assert change["status"] == "change_requested"
    old = await harness.tool("create_booking", {"quote_id": qid, "guest_name": NAME, "confirmation_token": token,
                                                "caller_confirmed": True}, two_phase=False)
    assert old["status"] == "confirmation_invalid"                               # never authorizes the new booking


async def test_declined_cancellation_keeps_the_booking_and_revokes_the_token(harness):
    booked = await harness.tool("create_booking", {"quote_id": await quote(harness), "guest_name": NAME,
                                                   "caller_confirmed": True})
    args = {"reference": booked["data"]["reference"], "verification_code": booked["data"]["verification_code"]}
    first = await harness.tool("cancel_booking", args, two_phase=False)
    token = first["data"]["confirmation_token"]
    no = await harness.tool("cancel_booking", {**args, "confirmation_token": token}, two_phase=False)
    assert no["status"] == "declined" and no["data"]["revoked"] is True
    kept = await harness.tool("get_booking_details", args)
    assert kept["data"]["booking_status"] == "confirmed"
    replay = await harness.tool("cancel_booking", {**args, "confirmation_token": token, "caller_confirmed": True},
                                two_phase=False)
    assert replay["status"] == "confirmation_invalid" and replay["data"]["reason"] == "revoked"
    # A new request and an explicit yes cancel it.
    done = await harness.tool("cancel_booking", {**args, "caller_confirmed": True})
    assert done["status"] == "cancelled" and not done["data"]["already_cancelled"]


async def test_tool_logs_carry_the_telnyx_conversation_id(harness, logs):
    r = await harness.rpc("tools/call", {"name": "get_hotel_information", "arguments": {"topic": "wifi"},
                                         "_meta": {"telnyx_conversation_id": "conv-test-123"}})
    assert r.status_code == 200
    (line,) = [l for l in logs if l["event"] == "tool_call"]
    assert line["conversation_id"] == "conv-test-123"
