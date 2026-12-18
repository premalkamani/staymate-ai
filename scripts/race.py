"""C4 demo: N independent booking requests compete for the last available room.

Against the ledger bridge directly (HMAC) — works with the local dev server or a deployed ledger:
    python scripts/race.py --ledger-url http://127.0.0.1:8787            # STAYMATE_CC_LEDGER_HMAC_KEY from env
Against the public MCP endpoint (static bearer):
    python scripts/race.py --api-url https://staymate-cc-api-….telnyxcompute.com   # STAYMATE_CC_MCP_STATIC_TOKEN from env

Exit code 0 only if exactly one request was confirmed. A run against a deployed ledger books real
(demo) inventory: owner approval required (D-009). Output labels the target so local [Sim] runs are
never mistaken for platform evidence.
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


def stay(days_ahead: int) -> tuple[str, str]:
    today = datetime.now(timezone.utc).astimezone(HOTEL_TZ).date()
    return (today + timedelta(days=days_ahead)).isoformat(), (today + timedelta(days=days_ahead + 1)).isoformat()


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
    def __init__(self, url: str, token: str, client: httpx.AsyncClient) -> None:
        self.url, self.c = url.rstrip("/") + "/mcp", client
        self.h = {"authorization": f"Bearer {token}", "accept": "application/json, text/event-stream"}

    async def _tool(self, name: str, args: dict) -> dict:
        r = await self.c.post(self.url, headers=self.h, json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                                              "params": {"name": name, "arguments": args}})
        return r.json()["result"]["structuredContent"]

    async def quote(self, room: str, ci: str, co: str) -> tuple[str | None, int]:
        r = await self._tool("check_room_availability", {"check_in": ci, "check_out": co, "guests": 1, "room_type": room})
        if r["status"] != "available":
            return None, 0
        o = r["data"]["options"][0]
        return o["quote_id"], o["rooms_left"]

    async def book(self, qid: str, name: str) -> str:
        return (await self._tool("create_booking", {"quote_id": qid, "guest_name": name, "caller_confirmed": True}))["status"]


async def run(target, room: str, n: int, days_ahead: int) -> int:
    ci, co = stay(days_ahead)
    names = [f"Race Guest {chr(65 + i % 26)}" for i in range(n)]
    # Fill the room type down to exactly one remaining. Quotes never hold inventory, so the
    # ledger's `remaining` count is the only reliable signal (two quotes can both be "available").
    qid, remaining = await target.quote(room, ci, co)
    while qid is not None and remaining > 1:
        await target.book(qid, "Filler Guest")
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
    confirmed = statuses.count("confirmed")
    print(f"summary: {confirmed} confirmed, {statuses.count('sold_out')} sold_out, {n} concurrent requests, "
          f"{room} {ci}→{co}, {elapsed} ms")
    return 0 if confirmed == 1 else 1


async def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--ledger-url")
    g.add_argument("--api-url")
    ap.add_argument("--room", default="suite", choices=list(ROOM_TYPES))
    ap.add_argument("-n", type=int, default=10)
    ap.add_argument("--days-ahead", type=int, default=30)
    a = ap.parse_args()
    async with httpx.AsyncClient(timeout=20) as c:
        if a.ledger_url:
            print(f"target: ledger bridge {a.ledger_url}")
            target = LedgerTarget(a.ledger_url, os.environ["STAYMATE_CC_LEDGER_HMAC_KEY"].encode(), c)
        else:
            print(f"target: MCP {a.api_url}")
            target = McpTarget(a.api_url, os.environ["STAYMATE_CC_MCP_STATIC_TOKEN"], c)
        return await run(target, a.room, a.n, a.days_ahead)


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
