"""Against the real ledger bridge/core (local dev server, simulated actor runtime): fresh booking flag,
bounded write retries and ambiguous outcomes, key rotation, abuse caps. Local-HTTP/[Sim] — not platform evidence."""

from __future__ import annotations

import httpx

from function.staymate.app import App
from function.staymate.kv import MemoryKV
from tests.conftest import iso_in, make_settings, static_headers
from tests.integration.conftest import HMAC_KEY, Harness, admin_headers

CI, CO = iso_in(30), iso_in(32)


class LosesFirstBookResponse(httpx.AsyncBaseTransport):
    """Forwards every request to the real ledger, but for the first /v1/book it discards the response
    after the ledger has committed and raises ReadTimeout — exactly the ambiguous case."""

    def __init__(self) -> None:
        self.inner = httpx.AsyncHTTPTransport()
        self.lost = 0

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        response = await self.inner.handle_async_request(request)
        if request.url.path in ("/v1/book", "/v1/cancel") and self.lost < 1:
            await response.aread()
            self.lost += 1
            raise httpx.ReadTimeout("response lost after commit", request=request)
        return response


async def make_harness(ledger_url: str, http: httpx.AsyncClient | None = None, **over) -> Harness:
    kv = MemoryKV({"config/flags": {"booking_enabled": True}})
    settings = make_settings(ledger_url=ledger_url, ledger_hmac_key=HMAC_KEY.encode(), flags_cache_s=0.0, confirm_min_age_s=0.0,
                             write_budget_s=4.0, **over)
    app = App(settings=settings, kv=kv, http=http)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://staymate-api.test")
    return Harness(app, kv, client)


async def close(h: Harness) -> None:
    await h.client.aclose()
    await h.app.shutdown()


async def export(ledger_url: str) -> dict:
    async with httpx.AsyncClient() as c:
        r = await c.get(f"{ledger_url}/admin/export", headers=admin_headers("GET", "/admin/export"))
        return r.json()


async def first_quote(h: Harness, room: str = "deluxe") -> str:
    r = await h.tool("check_room_availability", {"check_in": CI, "check_out": CO, "guests": 2, "room_type": room})
    return r["data"]["options"][0]["quote_id"]


async def test_lost_booking_response_is_reconciled_to_one_reservation(ledger_url, logs):
    transport = LosesFirstBookResponse()
    h = await make_harness(ledger_url, http=httpx.AsyncClient(transport=transport))
    try:
        qid = await first_quote(h)
        r = await h.tool("create_booking", {"quote_id": qid, "guest_name": "Meera Iyer", "caller_confirmed": True})
        assert transport.lost == 1
        assert r["status"] == "confirmed" and r["data"]["replayed"] is True
        data = await export(ledger_url)
        assert len(data["bookings"]) == 1 and data["bookings"][0]["reference"] == r["data"]["reference"]
        assert sum(data["inventory"].values()) == 2          # two nights, one room — not double-counted
        # the code returned after reconciliation is the one that works
        found = await h.tool("get_booking_details", {"reference": r["data"]["reference"],
                                                      "verification_code": r["data"]["verification_code"]})
        assert found["status"] == "found"
        assert any(l["event"] == "ledger_reconciled" for l in logs)
    finally:
        await close(h)


async def test_lost_cancel_response_is_reconciled(ledger_url):
    h0 = await make_harness(ledger_url)
    try:
        booked = await h0.tool("create_booking", {"quote_id": await first_quote(h0), "guest_name": "Meera Iyer",
                                                  "caller_confirmed": True})
    finally:
        await close(h0)
    transport = LosesFirstBookResponse()
    h = await make_harness(ledger_url, http=httpx.AsyncClient(transport=transport))
    try:
        r = await h.tool("cancel_booking", {"reference": booked["data"]["reference"],
                                            "verification_code": booked["data"]["verification_code"],
                                            "caller_confirmed": True})
        assert transport.lost == 1
        assert r["status"] == "cancelled" and r["data"]["already_cancelled"] is False
        assert sum((await export(ledger_url))["inventory"].values()) == 0   # released exactly once
    finally:
        await close(h)


async def test_code_key_rotation_keeps_replayed_codes_valid(ledger_url):
    old = await make_harness(ledger_url, code_derivation_key=b"key-A")
    try:
        qid = await first_quote(old)
        booked = await old.tool("create_booking", {"quote_id": qid, "guest_name": "Meera Iyer", "caller_confirmed": True})
        code = booked["data"]["verification_code"]
    finally:
        await close(old)

    rotated = await make_harness(ledger_url, code_derivation_key=b"key-B", code_derivation_key_previous=b"key-A")
    try:
        again = await rotated.tool("create_booking", {"quote_id": qid, "guest_name": "Meera Iyer", "caller_confirmed": True})
        assert again["status"] == "confirmed" and again["data"]["verification_code"] == code
    finally:
        await close(rotated)

    forgot = await make_harness(ledger_url, code_derivation_key=b"key-B")
    try:
        lost = await forgot.tool("create_booking", {"quote_id": qid, "guest_name": "Meera Iyer", "caller_confirmed": True})
        assert lost["status"] == "confirmed_code_unavailable" and "verification_code" not in lost["data"]
        assert lost["data"]["reference"] == booked["data"]["reference"]
    finally:
        await close(forgot)
    assert len((await export(ledger_url))["bookings"]) == 1


async def test_static_token_quotes_are_bearer_capabilities_but_single_use(ledger_url):
    """Static mode: anyone holding the integration token AND an unguessable quote id can use it once;
    every further use replays the same reservation or is a conflict — never a second booking."""
    h = await make_harness(ledger_url)
    try:
        qid = await first_quote(h)
        assert qid.startswith("q_") and len(qid) == 24
        first = await h.tool("create_booking", {"quote_id": qid, "guest_name": "Meera Iyer", "caller_confirmed": True})
        other = await h.tool("create_booking", {"quote_id": qid, "guest_name": "Someone Else", "caller_confirmed": True})
        assert first["status"] == "confirmed" and other["status"] == "conflict"
        bogus = "q_" + "A" * 22
        assert (await h.tool("create_booking", {"quote_id": bogus, "guest_name": "Meera Iyer",
                                                "caller_confirmed": True}))["status"] == "quote_not_found"
        assert len((await export(ledger_url))["bookings"]) == 1
        r = await h.client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                                headers={**static_headers(), "authorization": "Bearer nope"})
        assert r.status_code == 401
    finally:
        await close(h)

