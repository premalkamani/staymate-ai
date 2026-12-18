"""Smoke test a running staymate-api (local or deployed): /health, /ready, MCP initialize + tools/list,
hotel information, and (with --book) availability → booking → lookup → cancellation.

Booking and cancellation are two-phase (D-026): phase one (no confirmation_token) returns needs_confirmation with
a read-back and a token and writes nothing; phase two sends the token with caller_confirmed true. The smoke test
also checks that an immediate phase two is refused (too_soon → "read it back again") before waiting
--confirm-wait seconds (> the service's 6 s minimum token age), and (D-028) that a declined cancellation token is
revoked: its replay is refused, the booking stays, and a fresh confirmation then cancels it. It checks the new
credential formats (six-digit reference, four-digit code) without printing the code.

The API URL comes from --api-url, STAYMATE_CC_API_URL or .deploy/state.json (scripts/api_url.py).

    STAYMATE_CC_MCP_STATIC_TOKEN=local-static-token-not-for-production python scripts/smoke.py --api-url http://127.0.0.1:8000 --book
--book against a deployed stack creates and cancels a real (demo) reservation: owner approval required.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from datetime import datetime, timedelta, timezone

import httpx

from api_url import ApiUrlError, resolve_api_url

IST = timezone(timedelta(hours=5, minutes=30))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--api-url")
    ap.add_argument("--book", action="store_true")
    ap.add_argument("--confirm-wait", type=float, default=7.0,
                    help="seconds between phase one and phase two (must exceed the 6 s minimum token age)")
    a = ap.parse_args()
    try:
        api = resolve_api_url(a.api_url)
    except ApiUrlError as e:
        print(f"usage error: {e}", file=sys.stderr)
        return 2
    if not os.environ.get("STAYMATE_CC_MCP_STATIC_TOKEN"):
        print("usage error: STAYMATE_CC_MCP_STATIC_TOKEN is not set", file=sys.stderr)
        return 2
    h = {"authorization": f"Bearer {os.environ['STAYMATE_CC_MCP_STATIC_TOKEN']}", "accept": "application/json, text/event-stream"}
    failures = 0

    def step(name: str, ok: bool, detail: str = "") -> None:
        nonlocal failures
        failures += 0 if ok else 1
        print(f"{'PASS' if ok else 'FAIL'} {name} {detail}")

    with httpx.Client(timeout=15) as c:
        r = c.get(f"{api}/health")
        step("health", r.status_code == 200)
        r = c.get(f"{api}/ready")
        step("ready", r.status_code == 200, r.text[:200])
        r = c.post(f"{api}/mcp", headers=h, json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "smoke", "version": "1"}}})
        step("mcp initialize", r.status_code == 200)
        r = c.post(f"{api}/mcp", headers=h, json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        tools = r.json().get("result", {}).get("tools", []) if r.status_code == 200 else []
        names = [t["name"] for t in tools]
        step("mcp tools/list", len(names) == 5, ",".join(names))
        # D-026: the deployed API has the two-phase schema (confirmation_token; caller_confirmed not required)
        for t in tools:
            if t["name"] in ("create_booking", "cancel_booking"):
                schema = t.get("inputSchema", {})
                props = schema.get("properties", {})
                step(f"{t['name']} two-phase schema", "confirmation_token" in props
                     and "caller_confirmed" not in schema.get("required", [])
                     and (t["name"] != "create_booking" or "wants_changes" in props))
        r = c.post(f"{api}/mcp", headers={**h, "authorization": "Bearer wrong"}, json={"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
        step("mcp rejects bad bearer", r.status_code == 401)

        def tool(name: str, args: dict) -> dict:
            resp = c.post(f"{api}/mcp", headers=h, json={"jsonrpc": "2.0", "id": 9, "method": "tools/call",
                                                         "params": {"name": name, "arguments": args}})
            return resp.json()["result"]["structuredContent"]

        info = tool("get_hotel_information", {"topic": "check_in_out"})
        step("hotel information", info["status"] == "ok", info["message"])
        if a.book:
            today = datetime.now(IST).date()
            ci, co = (today + timedelta(days=45)).isoformat(), (today + timedelta(days=47)).isoformat()
            av = tool("check_room_availability", {"check_in": ci, "check_out": co, "guests": 2})
            step("availability", av["status"] == "available", av["message"])
            if av["status"] == "available":
                qid = av["data"]["options"][0]["quote_id"]
                args = {"quote_id": qid, "guest_name": "Smoke Test"}
                p1 = tool("create_booking", args)
                step("create_booking phase one", p1["status"] == "needs_confirmation", p1["data"].get("readback", ""))
                token = p1["data"].get("confirmation_token")
                if token:
                    early = tool("create_booking", {**args, "confirmation_token": token, "caller_confirmed": True})
                    step("create_booking refuses an immediate phase two",
                         early["status"] == "needs_confirmation" and early["data"].get("reason") == "too_soon",
                         early["data"].get("reason", early["status"]))
                    time.sleep(a.confirm_wait)
                    bk = tool("create_booking", {**args, "confirmation_token": token, "caller_confirmed": True})
                    step("create_booking phase two", bk["status"] == "confirmed", bk["data"].get("reference", ""))
                    if bk["status"] == "confirmed":
                        ref, code = bk["data"]["reference"], bk["data"]["verification_code"]
                        step("numeric credentials (6-digit reference, 4-digit code)",
                             len(ref) == 6 and ref.isdigit() and len(code) == 4 and code.isdigit())
                        access = {"reference": ref, "verification_code": code}
                        step("get_booking_details", tool("get_booking_details", access)["status"] == "found")
                        c1 = tool("cancel_booking", access)
                        step("cancel_booking phase one", c1["status"] == "needs_confirmation",
                             c1["data"].get("readback", ""))
                        still = tool("get_booking_details", access)
                        step("phase one cancelled nothing", still["data"].get("booking_status") == "confirmed")
                        ctoken = c1["data"].get("confirmation_token")
                        if ctoken:
                            no = tool("cancel_booking", {**access, "confirmation_token": ctoken})
                            step("cancel_booking decline revokes the token",
                                 no["status"] == "declined" and no["data"].get("revoked") is True)
                            time.sleep(a.confirm_wait)
                            replay = tool("cancel_booking", {**access, "confirmation_token": ctoken,
                                                             "caller_confirmed": True})
                            step("declined token cannot cancel", replay["status"] == "confirmation_invalid",
                                 replay["data"].get("reason", replay["status"]))
                            kept = tool("get_booking_details", access)
                            step("decline kept the booking", kept["data"].get("booking_status") == "confirmed")
                            c2 = tool("cancel_booking", access)
                            time.sleep(a.confirm_wait)
                            cn = tool("cancel_booking", {**access, "confirmation_token":
                                                         c2["data"].get("confirmation_token"), "caller_confirmed": True})
                            step("cancel_booking phase two (fresh confirmation)", cn["status"] == "cancelled")
                            after = tool("get_booking_details", access)
                            step("synthetic booking is cancelled (lookup after the test)",
                                 after["data"].get("booking_status") == "cancelled",
                                 after["data"].get("booking_status", after["status"]))
    print(f"{'OK' if not failures else 'FAILED'}: {failures} failure(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
