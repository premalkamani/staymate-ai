"""Two-phase confirmation and the dv warm-up against the real ledger bridge/core over localhost HTTP (D-026,
D-027). [Local-HTTP]/[Sim] — not live platform evidence."""

from __future__ import annotations

from tests.conftest import iso_in

CI, CO = iso_in(20), iso_in(23)


async def quote(h, room="deluxe"):
    r = await h.tool("check_room_availability", {"check_in": CI, "check_out": CO, "guests": 2, "room_type": room})
    assert r["status"] == "available", r
    return r["data"]["options"][0]["quote_id"]



async def test_booking_phase_one_uses_the_preview_route_and_reserves_nothing(harness):
    qid = await quote(harness, "suite")
    first = await harness.tool("create_booking", {"quote_id": qid, "guest_name": "Priya Sharma"}, two_phase=False)
    assert first["status"] == "needs_confirmation"
    assert first["data"]["readback"].startswith("a Suite for 2 guests, ")
    assert "payable at the hotel, in the name of Priya Sharma, spelled P, R, I, Y, A; S, H, A, R, M, A." \
        in first["data"]["readback"]
    # The quote is still unconsumed: phase one again gives a read-back, and phase two books exactly once.
    again = await harness.tool("create_booking", {"quote_id": qid, "guest_name": "Priya Sharma"}, two_phase=False)
    assert again["status"] == "needs_confirmation"
    done = await harness.tool("create_booking", {"quote_id": qid, "guest_name": "Priya Sharma",
                                                 "confirmation_token": first["data"]["confirmation_token"],
                                                 "caller_confirmed": True}, two_phase=False)
    assert done["status"] == "confirmed"
    replay = await harness.tool("create_booking", {"quote_id": qid, "guest_name": "Priya Sharma",
                                                   "confirmation_token": first["data"]["confirmation_token"],
                                                   "caller_confirmed": True}, two_phase=False)
    assert replay["status"] == "confirmed" and replay["data"]["replayed"]
    assert replay["data"]["reference"] == done["data"]["reference"]
    # After the booking the preview reports the quote consumed: phase one still reads it back (recovery path).
    after = await harness.tool("create_booking", {"quote_id": qid, "guest_name": "Priya Sharma"}, two_phase=False)
    assert after["status"] == "needs_confirmation"


async def test_changed_name_after_read_back_books_nothing(harness):
    qid = await quote(harness)
    first = await harness.tool("create_booking", {"quote_id": qid, "guest_name": "Priya Sharma"}, two_phase=False)
    bad = await harness.tool("create_booking", {"quote_id": qid, "guest_name": "Rahul Sharma",
                                                "confirmation_token": first["data"]["confirmation_token"],
                                                "caller_confirmed": True}, two_phase=False)
    assert bad["status"] == "confirmation_invalid"
    # the quote was not consumed: the right name still books
    ok = await harness.tool("create_booking", {"quote_id": qid, "guest_name": "Priya Sharma",
                                               "confirmation_token": first["data"]["confirmation_token"],
                                               "caller_confirmed": True}, two_phase=False)
    assert ok["status"] == "confirmed"


async def test_cancel_phase_one_cancels_nothing(harness):
    booked = await harness.tool("create_booking", {"quote_id": await quote(harness), "guest_name": "Priya Sharma",
                                                   "caller_confirmed": True})
    args = {"reference": booked["data"]["reference"], "verification_code": booked["data"]["verification_code"]}
    first = await harness.tool("cancel_booking", args, two_phase=False)
    assert first["status"] == "needs_confirmation" and "Deluxe Room for 2 guests" in first["data"]["readback"]
    still = await harness.tool("get_booking_details", args)
    assert still["status"] == "found" and still["data"]["booking_status"] == "confirmed"
    done = await harness.tool("cancel_booking", {**args, "confirmation_token": first["data"]["confirmation_token"],
                                                 "caller_confirmed": True}, two_phase=False)
    assert done["status"] == "cancelled" and not done["data"]["already_cancelled"]
    again = await harness.tool("cancel_booking", {**args, "confirmation_token": first["data"]["confirmation_token"],
                                                  "caller_confirmed": True}, two_phase=False)
    assert again["status"] == "cancelled" and again["data"]["already_cancelled"]


async def test_dv_pings_the_ledger_without_waiting_for_it(harness, logs):
    await harness.dv({"telnyx_end_user_target": "+919812345678", "call_control_id": "v3:warm-1"})
    (warm,) = [l for l in logs if l["event"] == "ledger_warm"]
    (dv,) = [l for l in logs if l["event"] == "dv_request"]
    assert warm["outcome"] in ("ok", "cancelled") and warm["trace_id"] == dv["trace_id"]
