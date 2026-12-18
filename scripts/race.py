"""Concurrency demo: N independent booking requests compete for the last available room.

Against the API's MCP endpoint (static bearer) — the real two-phase flow, as in smoke.py: every booking
does phase one (no confirmation_token) to obtain a read-back token, waits --confirm-wait seconds (above the
service's 6 s minimum token age), then sends phase two with the same quote and guest name:
    python scripts/race.py --api-url https://staymate-cc-api-….telnyxcompute.com   # STAYMATE_CC_MCP_STATIC_TOKEN from env
Against the ledger bridge directly (HMAC) — local simulator only (functions/ledger/dev); the bridge books
inventory in one call with no confirmation flow, so a non-local URL is refused to prevent live writes:
    python scripts/race.py --ledger-url http://127.0.0.1:8787            # STAYMATE_CC_LEDGER_HMAC_KEY from env

Exit code 0 only if exactly one request was confirmed and the other n-1 were sold_out. Against a deployed
API the race books real (demo) inventory: owner approval required. The target line labels local simulator
runs as [Sim] so they are never mistaken for platform evidence.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "functions" / "api"))
from function.staymate.catalog import HOTEL_TZ, ROOM_TYPES  # noqa: E402
from function.staymate.security import bridge_headers, derive_verification_code  # noqa: E402

# Above the service's 6 s minimum confirmation age (CONFIRM_MIN_AGE_S); smoke.py waits the same.
DEFAULT_CONFIRM_WAIT_S = 7.0
# Fillers only ever shrink inventory; if it has not shrunk after this many bookings, stop instead of looping.
MAX_FILLERS = 16
LOCAL_LEDGER_HOSTS = {"localhost", "127.0.0.1", "::1"}


def stay(days_ahead: int) -> tuple[str, str]:
    today = datetime.now(timezone.utc).astimezone(HOTEL_TZ).date()
    return (today + timedelta(days=days_ahead)).isoformat(), (today + timedelta(days=days_ahead + 1)).isoformat()


def ledger_url_error(url: str) -> str | None:
    """The bridge books inventory directly with no confirmation flow, so only the local simulator is allowed."""
    host = httpx.URL(url).host
    if host not in LOCAL_LEDGER_HOSTS:
        return (f"--ledger-url targets the local simulator only (localhost/127.0.0.1/::1), got {host!r}; "
                "use --api-url to test the deployed API through MCP")
    return None


class LedgerTarget:
    def __init__(self, url: str, key: bytes, client: httpx.AsyncClient) -> None:
        self.url, self.key, self.c = url.rstrip("/"), key, client

    async def _post(self, path: str, body: dict) -> dict:
        raw = json.dumps(body).encode()
        r = await self.c.post(self.url + path, content=raw, headers=bridge_headers(self.key, "POST", path, raw, "t-race"))
        return r.json()

    async def quote(self, room: str, ci: str, co: str) -> tuple[str | None, int]:
        r = await self._post("/v1/quote", {"check_in": ci, "check_out": co, "guests": 1, "options": [
            {"room_type": room, "nightly_rate_paise": ROOM_TYPES[room].nightly_rate_paise}]})
        o = r["options"][0]
        return (o.get("quote_id"), o["remaining"]) if o.get("available") else (None, 0)

    async def book(self, qid: str, name: str) -> str:
        code = derive_verification_code(b"race-demo", qid)
        return (await self._post("/v1/book", {"quote_id": qid, "guest_name": name, "verification_code": code}))["status"]


class McpTarget:
    def __init__(self, url: str, token: str, client: httpx.AsyncClient, wait: float = DEFAULT_CONFIRM_WAIT_S) -> None:
        self.url, self.c, self.wait = url.rstrip("/") + "/mcp", client, wait
        self.h = {"authorization": f"Bearer {token}", "accept": "application/json, text/event-stream"}

    async def _tool(self, name: str, args: dict) -> dict:
        r = await self.c.post(self.url, headers=self.h, json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                                               "params": {"name": name, "arguments": args}})
        try:
            body = r.json()
        except ValueError:
            return {"status": "error_malformed_response"}
        if isinstance(body, dict) and "error" in body:
            return {"status": f"error_{body['error'].get('code', 'unknown') if isinstance(body['error'], dict) else 'unknown'}"}
        result = body.get("result") if isinstance(body, dict) else None
        content = result.get("structuredContent") if isinstance(result, dict) else None
        return content if isinstance(content, dict) else {"status": "error_malformed_response"}

    async def quote(self, room: str, ci: str, co: str) -> tuple[str | None, int]:
        r = await self._tool("check_room_availability", {"check_in": ci, "check_out": co, "guests": 1, "room_type": room})
        if r["status"] != "available":
            return None, 0
        o = r["data"]["options"][0]
        return o["quote_id"], o["rooms_left"]

    async def book(self, qid: str, name: str) -> str:
        args = {"quote_id": qid, "guest_name": name}
        p1 = await self._tool("create_booking", args)
        data = p1.get("data")
        token = data.get("confirmation_token") if isinstance(data, dict) else None
        if p1.get("status") != "needs_confirmation" or not token:
            return p1.get("status", "error")  # phase one refused; nothing was booked and there is nothing to confirm
        await asyncio.sleep(self.wait)  # a younger phase two is refused as too_soon by the service
        p2 = await self._tool("create_booking", {**args, "confirmation_token": token, "caller_confirmed": True})
        return p2.get("status", "error")


async def run(target, room: str, n: int, days_ahead: int) -> int:
    ci, co = stay(days_ahead)
    names = [f"Race Guest {chr(65 + i % 26)}" for i in range(n)]
    # Fill the room type down to exactly one remaining. Quotes never hold inventory, so the ledger's
    # `remaining` count is the only reliable signal (two quotes can both be "available").
    qid, remaining = await target.quote(room, ci, co)
    fillers = 0
    while qid is not None and remaining > 1:
        if fillers >= MAX_FILLERS:
            print(f"stopped: {MAX_FILLERS} filler bookings left {remaining} {room} rooms; aborting before the race")
            return 2
        status = await target.book(qid, "Filler Guest")
        if status != "confirmed":
            print(f"stopped: filler booking returned {status!r}; aborting before the race (nothing raced)")
            return 2
        fillers += 1
        qid, remaining = await target.quote(room, ci, co)
    if qid is None:
        print(f"no {room} left for {ci}; choose another --days-ahead")
        return 2
    quotes = [qid] + [(await target.quote(room, ci, co))[0] for _ in range(n - 1)]
    start = time.perf_counter()
    statuses = await asyncio.gather(*(target.book(q, nm) for q, nm in zip(quotes, names)))
    elapsed = int((time.perf_counter() - start) * 1000)
    for i, s in enumerate(statuses, 1):
        print(f"request {i:2d}: {s}")
    confirmed, sold = statuses.count("confirmed"), statuses.count("sold_out")
    print(f"summary: {confirmed} confirmed, {sold} sold_out, {n} concurrent requests, "
          f"{room} {ci}→{co}, {elapsed} ms")
    if (confirmed, sold) != (1, n - 1):
        print(f"race failed: need exactly 1 confirmed and {n - 1} sold_out")
        return 1
    return 0


async def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--ledger-url", help="local simulator bridge only; non-local URLs are refused")
    g.add_argument("--api-url", help="API base; /mcp is used with the static bearer token")
    ap.add_argument("--room", default="suite", choices=list(ROOM_TYPES))
    ap.add_argument("-n", type=int, default=10)
    ap.add_argument("--days-ahead", type=int, default=30)
    ap.add_argument("--confirm-wait", type=float, default=DEFAULT_CONFIRM_WAIT_S,
                    help="seconds between booking phases; must exceed the 6 s minimum token age (MCP target)")
    a = ap.parse_args()
    if a.ledger_url:
        err = ledger_url_error(a.ledger_url)
        if err:
            print(f"usage error: {err}", file=sys.stderr)
            return 2
        key = os.environ.get("STAYMATE_CC_LEDGER_HMAC_KEY")
        if not key:
            print("usage error: STAYMATE_CC_LEDGER_HMAC_KEY is not set", file=sys.stderr)
            return 2
    else:
        token = os.environ.get("STAYMATE_CC_MCP_STATIC_TOKEN")
        if not token:
            print("usage error: STAYMATE_CC_MCP_STATIC_TOKEN is not set", file=sys.stderr)
            return 2
    async with httpx.AsyncClient(timeout=20) as c:
        if a.ledger_url:
            print(f"target: ledger bridge {a.ledger_url} [Sim, local] — books directly, no confirmation phase")
            target = LedgerTarget(a.ledger_url, key.encode(), c)
        else:
            print(f"target: MCP {a.api_url} — two-phase create_booking, {a.confirm_wait:g} s token wait")
            target = McpTarget(a.api_url, token, c, wait=a.confirm_wait)
        return await run(target, a.room, a.n, a.days_ahead)


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
