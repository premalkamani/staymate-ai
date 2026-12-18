"""Acceptance: caller-level journeys across /dv → /mcp → ledger, mapped to challenge requirements R1–R5.

Each test plays one phone call (or two) the way the assistant would: /dv first, then MCP tools with the
per-call bearer from `encrypted_dynamic_variables`. Runs against the real ledger bridge/core on localhost
(simulated actor runtime). Evidence class: [Local-HTTP]/[Sim] — not platform evidence (SPEC §13).
"""

from __future__ import annotations

import asyncio
import json

import pytest

from function.staymate.security import decrypt_from_telnyx
from tests.conftest import ENC_KEY, assert_no_secrets, iso_in
from tests.integration.conftest import harness, ledger_url  # noqa: F401  (fixtures)

CALLER = "+919812345678"
CI, CO = iso_in(20), iso_in(22)


async def start_call(h, ccid: str, phone: str | None = CALLER, verified: bool = True) -> tuple[dict, dict]:
    """Run /dv for a new call; return (dynamic_variables, MCP headers carrying the per-call token)."""
    payload = {"call_control_id": ccid, "telnyx_end_user_target_verified": verified}
    if phone:
        payload["telnyx_end_user_target"] = phone
    out = await h.dv(payload)
    token = decrypt_from_telnyx(ENC_KEY, out["encrypted_dynamic_variables"]["mcp_token"])
    return out["dynamic_variables"], {"authorization": f"Bearer {token}", "accept": "application/json, text/event-stream"}


async def avail(h, headers, room="deluxe", guests=2, ci=CI, co=CO) -> dict:
    return await h.tool("check_room_availability",
                        {"check_in": ci, "check_out": co, "guests": guests, "room_type": room}, headers)


# R1/R2/R3/R4b/R5 — first call books, second call is recognised as returning and manages the booking.
async def test_book_then_return_and_cancel(harness, logs):
    dv1, h1 = await start_call(harness, "v3:call-first")
    assert (dv1["is_returning"], dv1["booking_enabled"], dv1["caller_verified"]) == ("false", "true", "true")

    a = await avail(harness, h1)
    assert a["status"] == "available" and a["data"]["reset_status"] == "none"
    opt = a["data"]["options"][0]
    assert opt["room_type"] == "deluxe" and "8,000" in json.dumps(a)  # 2 nights × ₹4,000, Indian grouping
    booked = await harness.tool("create_booking", {"quote_id": opt["quote_id"], "guest_name": "Arjun Mehta",
                                                   "caller_confirmed": True}, h1)
    assert booked["status"] == "confirmed"
    ref, code = booked["data"]["reference"], booked["data"]["verification_code"]

    dv2, h2 = await start_call(harness, "v3:call-second")
    assert dv2["is_returning"] == "true"
    # generic personalization only: nothing about the booking or the guest reaches the assistant from /dv
    assert_no_secrets(json.dumps(dv2), ref, code, "Arjun", CI)

    found = await harness.tool("get_booking_details", {"reference": ref, "verification_code": code}, h2)
    assert found["status"] == "found" and found["data"]["reset_status"] == "none"
    cancelled = await harness.tool("cancel_booking", {"reference": ref, "verification_code": code,
                                                      "caller_confirmed": True}, h2)
    assert cancelled["status"] == "cancelled"
    assert (await avail(harness, h2))["data"]["options"][0]["rooms_left"] == 3

    # R5: no raw identifiers in any log line; /dv and tool calls of one call share a trace id
    text = json.dumps(logs)
    assert_no_secrets(text, CALLER, "9812345678", code, opt["quote_id"], "Arjun")
    dv_traces = {l["call_ref"]: l["trace_id"] for l in logs if l["event"] == "dv_request"}
    assert len(dv_traces) == 2
    for line in (l for l in logs if l["event"] == "tool_call"):
        assert line["trace_id"] == dv_traces[line["call_ref"]], line
    assert {l["tool"] for l in logs if l["event"] == "tool_call"} >= {
        "check_room_availability", "create_booking", "get_booking_details", "cancel_booking"}


# R3 — an unverified caller ID is not trusted for anything beyond generic wording.
async def test_unverified_caller_gets_call_scoped_identity(harness, logs):
    await start_call(harness, "v3:seed", verified=True)  # number has history
    dv, h = await start_call(harness, "v3:spoofed", verified=False)
    assert dv["caller_verified"] == "false"
    # the quote is bound to this call only: a later verified call from the same number can't book it
    qid = (await avail(harness, h))["data"]["options"][0]["quote_id"]
    _, h_other = await start_call(harness, "v3:later", verified=True)
    other = await harness.tool("create_booking", {"quote_id": qid, "guest_name": "Arjun Mehta", "caller_confirmed": True},
                               h_other)
    assert other["status"] == "quote_not_found"
    ok = await harness.tool("create_booking", {"quote_id": qid, "guest_name": "Arjun Mehta", "caller_confirmed": True}, h)
    assert ok["status"] == "confirmed"


# R1 negative paths — hotel policy is enforced server-side, whatever the LLM extracted.
@pytest.mark.parametrize(("ci", "co", "guests", "room", "expect"), [
    (iso_in(-1), iso_in(1), 2, "standard", "past_date"),
    (iso_in(366), iso_in(367), 2, "standard", "too_far"),
    (iso_in(5), iso_in(5), 2, "standard", "bad_range"),
    (iso_in(5), iso_in(20), 2, "standard", "too_long"),       # 15 nights
])
async def test_policy_rejections(harness, ci, co, guests, room, expect):
    _, h = await start_call(harness, "v3:policy")
    r = await avail(harness, h, room=room, guests=guests, ci=ci, co=co)
    assert r["status"] == "invalid_request" and r["data"]["reason"] == expect


async def test_capacity_and_boundaries(harness):
    _, h = await start_call(harness, "v3:capacity")
    assert (await avail(harness, h, room="standard", guests=3))["status"] != "available"   # standard sleeps 2
    suite4 = await avail(harness, h, room="suite", guests=4)
    assert suite4["status"] == "available"
    edge = await avail(harness, h, room="standard", ci=iso_in(1), co=iso_in(15))           # exactly 14 nights
    assert edge["status"] == "available"
    # checkout is exclusive: a stay ending on CI doesn't consume a room for a stay starting on CI
    before = await avail(harness, h, room="suite", ci=iso_in(18), co=CI)
    for _ in range(2):
        q = (await avail(harness, h, room="suite", ci=iso_in(18), co=CI))["data"]["options"][0]["quote_id"]
        r = await harness.tool("create_booking", {"quote_id": q, "guest_name": "Back To Back", "caller_confirmed": True}, h)
        assert r["status"] == "confirmed"
    assert before["data"]["options"][0]["rooms_left"] == 2
    assert (await avail(harness, h, room="suite", ci=iso_in(18), co=CI))["status"] == "unavailable"
    assert (await avail(harness, h, room="suite"))["data"]["options"][0]["rooms_left"] == 2


# R2 — hotel information tool, with schema-enforced topics.
async def test_hotel_information(harness):
    _, h = await start_call(harness, "v3:info")
    r = await harness.tool("get_hotel_information", {"topic": "check_in_out"}, h)
    assert r["status"] == "ok" and "check-out" in r["message"]
    # topics are an enum in the published schema, so an invented topic never reaches the service
    bad = await harness.rpc("tools/call", {"name": "get_hotel_information", "arguments": {"topic": "helipad"}}, h)
    assert bad.json()["result"]["isError"] is True


# R4c — last-room race through the full per-call path, with 10 distinct callers.
async def test_ten_callers_race_for_the_last_suite(harness):
    _, h0 = await start_call(harness, "v3:race-0")
    q = (await avail(harness, h0, room="suite"))["data"]["options"][0]["quote_id"]
    await harness.tool("create_booking", {"quote_id": q, "guest_name": "First Guest", "caller_confirmed": True}, h0)
    calls = [await start_call(harness, f"v3:race-{i}", phone=f"+9198000000{i:02d}") for i in range(1, 11)]
    quotes = [(await avail(harness, h, room="suite"))["data"]["options"][0]["quote_id"] for _, h in calls]
    results = await asyncio.gather(*(
        harness.tool("create_booking", {"quote_id": qid, "guest_name": f"Racer {chr(65 + i)}", "caller_confirmed": True}, h)
        for i, (qid, (_, h)) in enumerate(zip(quotes, calls))))
    assert sorted(r["status"] for r in results) == ["confirmed"] + ["sold_out"] * 9


# C3/R3 — slow KV: /dv still answers inside the budget with safe defaults; booking stays closed.
async def test_slow_kv_fails_closed_within_budget(harness, logs):
    harness.kv.delay_s = 4.5                            # slower than the whole 3500 ms deadline (D-028)
    loop = asyncio.get_running_loop()
    t = loop.time()
    out = await harness.dv({"call_control_id": "v3:slow", "telnyx_end_user_target": CALLER,
                            "telnyx_end_user_target_verified": True})
    elapsed = loop.time() - t
    assert elapsed < 3.8, elapsed                       # inside the assistant's 4000 ms webhook timeout
    assert out["dynamic_variables"]["booking_enabled"] == "false"
    assert out["dynamic_variables"]["is_returning"] == "false"
    assert any(l["event"] == "dv_request" and l["outcome"] == "deadline" for l in logs)
