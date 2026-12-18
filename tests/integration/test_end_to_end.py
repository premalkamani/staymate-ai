"""Python app ⇄ real ledger bridge/core over localhost HTTP. [Local-HTTP]/[Sim]."""

from __future__ import annotations

import asyncio
import json

import httpx

from function.staymate.security import decrypt_from_telnyx
from tests.conftest import ENC_KEY, assert_no_secrets, iso_in
from tests.integration.conftest import admin_headers

CI, CO = iso_in(10), iso_in(12)


async def quote(h, room="suite", guests=2, headers=None, ci=CI, co=CO) -> str:
    r = await h.tool("check_room_availability", {"check_in": ci, "check_out": co, "guests": guests, "room_type": room}, headers)
    assert r["status"] == "available", r
    return r["data"]["options"][0]["quote_id"]


async def book(h, qid, name="Priya Sharma", headers=None):
    return await h.tool("create_booking", {"quote_id": qid, "guest_name": name, "caller_confirmed": True}, headers)


async def test_mcp_discovery(harness):
    r = await harness.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                         "clientInfo": {"name": "it", "version": "1"}})
    assert r.status_code == 200 and r.headers["content-type"].startswith("application/json")
    tools = (await harness.rpc("tools/list")).json()["result"]["tools"]
    assert {t["name"] for t in tools} == {"check_room_availability", "create_booking", "get_booking_details",
                                          "cancel_booking", "get_hotel_information"}
    schema = next(t for t in tools if t["name"] == "create_booking")["inputSchema"]
    assert set(schema["properties"]) == {"quote_id", "guest_name", "caller_confirmed", "confirmation_token",
                                         "wants_changes"}                    # no identity
    assert schema["required"] == ["quote_id", "guest_name"]                  # token + confirmation: phase two only


async def test_full_guest_journey(harness, logs):
    qid = await quote(harness)
    booked = await book(harness, qid)
    assert booked["status"] == "confirmed" and booked["data"]["replayed"] is False
    ref, code = booked["data"]["reference"], booked["data"]["verification_code"]

    # lost response: retrying the same quote returns the same reference and the same code
    again = await book(harness, qid, name="priya  sharma")
    assert (again["status"], again["data"]["reference"], again["data"]["verification_code"], again["data"]["replayed"]) == \
        ("confirmed", ref, code, True)
    assert (await book(harness, qid, name="Someone Else"))["status"] == "conflict"

    found = await harness.tool("get_booking_details", {"reference": ref.lower(), "verification_code": code})
    assert found["status"] == "found" and found["data"]["booking_status"] == "confirmed"

    cancelled = await harness.tool("cancel_booking", {"reference": ref, "verification_code": code, "caller_confirmed": True})
    assert cancelled["status"] == "cancelled" and cancelled["data"]["already_cancelled"] is False
    twice = await harness.tool("cancel_booking", {"reference": ref, "verification_code": code, "caller_confirmed": True})
    assert twice["data"]["already_cancelled"] is True
    # the cancelled quote can never be "confirmed" again
    assert (await book(harness, qid))["status"] == "conflict"
    avail = await harness.tool("check_room_availability", {"check_in": CI, "check_out": CO, "guests": 2, "room_type": "suite"})
    assert avail["data"]["options"][0]["rooms_left"] == 2

    text = json.dumps(logs)
    assert_no_secrets(text, code, qid, "Priya", "static-token-for-unit-tests-0123456789", "integration-bridge-key")
    assert {"tool_call", "ledger_call"} <= {line["event"] for line in logs}
    assert all(line.get("trace_id") for line in logs if line["event"] in ("tool_call", "ledger_call"))


async def test_race_for_last_room_through_mcp(harness):
    await book(harness, await quote(harness))  # one of two suites left
    quotes = [await quote(harness) for _ in range(10)]
    results = await asyncio.gather(*(book(harness, q, name=f"Guest {chr(65 + i)}") for i, q in enumerate(quotes)))
    statuses = sorted(r["status"] for r in results)
    assert statuses == sorted(["confirmed"] + ["sold_out"] * 9)
    r = await harness.tool("check_room_availability", {"check_in": CI, "check_out": CO, "guests": 2, "room_type": "suite"})
    assert r["status"] == "unavailable"


async def test_duplicate_confirmations_make_one_reservation(harness):
    qid = await quote(harness)
    results = await asyncio.gather(*(book(harness, qid) for _ in range(10)))
    assert {r["status"] for r in results} == {"confirmed"}
    assert len({r["data"]["reference"] for r in results}) == 1
    assert sum(1 for r in results if not r["data"]["replayed"]) == 1


async def test_flag_off_blocks_new_bookings_but_allows_recovery(harness):
    qid_done = await quote(harness)
    done = await book(harness, qid_done)
    qid_new = await quote(harness, room="deluxe")
    harness.kv.data["config/flags"] = {"booking_enabled": False}
    assert (await book(harness, qid_new))["status"] == "booking_disabled"
    recovered = await book(harness, qid_done)
    assert recovered["status"] == "confirmed" and recovered["data"]["reference"] == done["data"]["reference"]
    r = await harness.tool("check_room_availability", {"check_in": CI, "check_out": CO, "guests": 2})
    assert r["status"] == "booking_disabled"
    harness.kv.fail = True  # KV outage → still closed, but reported as temporary (#32), never as booked
    harness.kv.data["config/flags"] = {"booking_enabled": True}            # the stored value can't be read
    outage = await book(harness, qid_new)
    assert outage["status"] == "temporarily_unavailable" and "reference" not in outage["data"]
    replay = await book(harness, qid_done)                                  # recovery still works (replay_only)
    assert replay["status"] == "confirmed" and replay["data"]["reference"] == done["data"]["reference"]


async def test_wrong_codes_lock_the_reference(harness):
    booked = await book(harness, await quote(harness))
    ref = booked["data"]["reference"]
    statuses = [(await harness.tool("get_booking_details", {"reference": ref, "verification_code": "000000"}))["status"]
                for _ in range(5)]
    assert statuses == ["not_found"] * 4 + ["locked"]
    right = await harness.tool("get_booking_details", {"reference": ref, "verification_code": booked["data"]["verification_code"]})
    assert right["status"] == "locked"


async def test_per_call_token_binds_quotes_to_the_call(harness):
    payload = {"telnyx_end_user_target": "+919812345678", "telnyx_end_user_target_verified": True,
               "call_control_id": "v3:call-A"}
    token_a = decrypt_from_telnyx(ENC_KEY, (await harness.dv(payload))["encrypted_dynamic_variables"]["mcp_token"])
    token_b = decrypt_from_telnyx(ENC_KEY, (await harness.dv({**payload, "call_control_id": "v3:call-B"}))
                                  ["encrypted_dynamic_variables"]["mcp_token"])
    ha = {"authorization": f"Bearer {token_a}", "accept": "application/json, text/event-stream"}
    hb = {"authorization": f"Bearer {token_b}", "accept": "application/json, text/event-stream"}
    qid = await quote(harness, headers=ha)
    assert (await book(harness, qid, headers=hb))["status"] == "quote_not_found"           # other call
    assert (await book(harness, qid))["status"] == "quote_not_found"                       # static integration
    assert (await book(harness, qid, headers=ha))["status"] == "confirmed"


async def test_ready_and_dependency_failures(harness, ledger_url):
    r = await harness.client.get("/ready")
    body = r.json()
    assert r.status_code == 200 and body["checks"]["ledger"]["ok"] and body["checks"]["kv"]["ok"]
    harness.kv.fail = True
    r = await harness.client.get("/ready")
    assert r.status_code == 503 and not r.json()["checks"]["kv"]["ok"] and r.json()["checks"]["ledger"]["ok"]


async def test_wrong_bridge_key_never_confirms(ledger_url):
    from function.staymate.app import App
    from function.staymate.kv import MemoryKV
    from tests.conftest import make_settings, static_headers

    app = App(settings=make_settings(ledger_url=ledger_url, ledger_hmac_key=b"wrong", flags_cache_s=0.0),
              kv=MemoryKV({"config/flags": {"booking_enabled": True}}))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        r = await c.post("/mcp", headers=static_headers(), json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "check_room_availability", "arguments": {"check_in": CI, "check_out": CO, "guests": 2}}})
        result = r.json()["result"]["structuredContent"]
        assert result["status"] == "error" and result["retryable"]
        ready = await c.get("/ready")
        assert ready.status_code == 503 and ready.json()["checks"]["ledger"]["reason"] == "http_401"
    await app.shutdown()


async def test_admin_export_hides_secrets(harness, ledger_url):
    booked = await book(harness, await quote(harness))
    async with httpx.AsyncClient() as c:
        r = await c.get(f"{ledger_url}/admin/export", headers=admin_headers("GET", "/admin/export"))
        assert r.status_code == 200
        text = r.text
        assert booked["data"]["reference"] in text
        assert_no_secrets(text, booked["data"]["verification_code"], "code_hash", "code_salt")
        body = b'{"confirm":"RESET"}'
        r = await c.post(f"{ledger_url}/admin/reset", content=body, headers=admin_headers("POST", "/admin/reset", body))
        assert r.json()["status"] == "ok"


async def test_ready_reports_kv_401_reason_and_binding_presence_without_values(ledger_url, monkeypatch):
    """Live 2026-12-15: KV REST from the function returned 401 (DEBUGLOG #22). /ready must name the cause
    (http_401) and say whether the [telnyx] binding injected its settings, without exposing any value."""
    from function.staymate.app import App
    from function.staymate.kv import TelnyxKV
    from tests.conftest import make_settings
    from tests.integration.conftest import HMAC_KEY

    monkeypatch.setenv("TELNYX_API_BASE_URL", "http://binding-proxy.internal:8080/v2")
    key = "injected-binding-key-value-0123456789"
    seen = []

    def kv_api(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(401, json={"errors": [{"code": "10009"}]})

    kv_http = httpx.AsyncClient(transport=httpx.MockTransport(kv_api))
    settings = make_settings(ledger_url=ledger_url, ledger_hmac_key=HMAC_KEY.encode(), telnyx_api_key=key)
    app = App(settings=settings, kv=TelnyxKV(kv_http, settings.kv_base_url, "ns-1", key))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        r = await c.get("/ready")
    body = r.json()
    assert r.status_code == 503 and body["checks"]["kv"]["reason"] == "http_401" and body["checks"]["ledger"]["ok"]
    assert body["checks"]["telnyx_binding"] == {"api_key": True, "api_base_url": True}
    assert key not in r.text and "binding-proxy" not in r.text                    # presence only, no values
    assert seen and seen[0].headers["authorization"] == f"Bearer {key}"
    await kv_http.aclose()
    await app.shutdown()
