"""Phase 6 review corrections: fresh booking flag, bounded write retries and ambiguous outcomes,
verification-code key rotation, abuse caps, ledger failure classification, static MCP authentication."""

from __future__ import annotations

import json

import httpx
import pytest

from function.staymate.app import App
from function.staymate.flags import FlagReader, HotelInfoReader
from function.staymate.kv import MemoryKV
from function.staymate.ledger_client import LedgerClient, LedgerUnavailable
from function.staymate.security import derive_verification_code
from function.staymate.service import StayMateService
from tests.conftest import make_settings, phase2, static_headers
from tests.unit.test_service import AVAIL, BOOKING, QID, STATIC, FakeLedger, quote_ok

ARGS = phase2({"quote_id": QID, "guest_name": "Ann Lee", "caller_confirmed": True})
CANCEL = phase2({"reference": "SMK7P3AX", "verification_code": "123456", "caller_confirmed": True})
CONFIRMED = {"status": "confirmed", "replayed": False, "code_index": 0, "booking": BOOKING}


class Sequence:
    """Ledger responses in order: exceptions are raised, dicts returned."""

    def __init__(self, *items):
        self.items = list(items)

    def __call__(self, body):
        item = self.items.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class SeqLedger(FakeLedger):
    async def _respond(self, name, body):
        self.calls.append((name, body))
        r = self.responses[name]
        return r(body) if callable(r) else r


def svc(ledger, kv=None, **over):
    kv = kv if kv is not None else MemoryKV({"config/flags": {"booking_enabled": True}})
    settings = make_settings(**{"write_budget_s": 2.0, "write_attempt_timeout_s": 0.5, **over})
    return StayMateService(settings, ledger, FlagReader(kv, cache_s=30.0), HotelInfoReader(kv))  # type: ignore[arg-type]


AMBIGUOUS = LedgerUnavailable("ReadTimeout", ambiguous=True)
NOT_SENT = LedgerUnavailable("ConnectError", ambiguous=False)
REJECTED = LedgerUnavailable("http_401", ambiguous=False, retryable=False)


# ---------------------------------------------------------------- A. booking flag freshness

async def test_flag_turned_off_stops_booking_despite_cached_value():
    kv = MemoryKV({"config/flags": {"booking_enabled": True}})
    ledger = FakeLedger({"quote": quote_ok, "book": {"status": "booking_disabled"}})
    s = svc(ledger, kv)
    assert (await s.check_room_availability(AVAIL, STATIC))["status"] == "available"   # caches "enabled"
    kv.data["config/flags"] = {"booking_enabled": False}
    r = await s.create_booking(ARGS, STATIC)
    assert ledger.calls[-1][1]["replay_only"] is True and r["status"] == "booking_disabled"


async def test_flag_unreadable_at_booking_still_recovers_committed_reservation():
    kv = MemoryKV({"config/flags": {"booking_enabled": True}})
    ledger = FakeLedger({"quote": quote_ok, "book": {**CONFIRMED, "replayed": True}})
    s = svc(ledger, kv)
    await s.check_room_availability(AVAIL, STATIC)
    kv.fail = True
    r = await s.create_booking(ARGS, STATIC)
    assert ledger.calls[-1][1]["replay_only"] is True                 # fail closed for new reservations
    assert r["status"] == "confirmed"                                   # but a committed one is returned


async def test_flag_cache_still_used_for_availability():
    kv = MemoryKV({"config/flags": {"booking_enabled": True}})
    s = svc(FakeLedger({"quote": quote_ok}), kv)
    await s.check_room_availability(AVAIL, STATIC)
    kv.fail = True
    assert (await s.check_room_availability(AVAIL, STATIC))["status"] == "available"


# ---------------------------------------------------------------- D. retries and ambiguous outcomes

async def test_book_ambiguous_then_replay_confirms_once():
    ledger = SeqLedger({"book": Sequence(AMBIGUOUS, {**CONFIRMED, "replayed": True})})
    r = await svc(ledger).create_booking(ARGS, STATIC)
    assert r["status"] == "confirmed" and len(ledger.calls) == 2
    assert ledger.calls[0][1] == ledger.calls[1][1]                    # same quote → idempotent retry


async def test_book_all_attempts_ambiguous_is_unknown_outcome(logs):
    ledger = SeqLedger({"book": Sequence(AMBIGUOUS, AMBIGUOUS, AMBIGUOUS)})
    r = await svc(ledger).create_booking(ARGS, STATIC)
    # the booking_unknown speak node says "please don't book again"; the result only bridges to it (#33)
    assert r["status"] == "unknown_outcome" and not r["ok"] and "still waiting" in r["message"]
    assert "is confirmed" not in r["message"]
    assert "not been confirmed" not in r["message"] and len(ledger.calls) == 3
    assert any(l["event"] == "ledger_write_unresolved" and l["ambiguous"] for l in logs)


async def test_book_ambiguous_then_definite_failure_reports_the_definite_answer():
    ledger = SeqLedger({"book": Sequence(AMBIGUOUS, {"status": "sold_out"})})
    assert (await svc(ledger).create_booking(ARGS, STATIC))["status"] == "sold_out"


async def test_book_never_sent_is_a_definite_failure():
    ledger = SeqLedger({"book": Sequence(NOT_SENT, NOT_SENT, NOT_SENT)})
    r = await svc(ledger).create_booking(ARGS, STATIC)
    assert r["status"] == "error" and "not been confirmed" in r["message"] and len(ledger.calls) == 3


async def test_book_auth_failure_is_not_retried():
    ledger = SeqLedger({"book": Sequence(REJECTED)})
    r = await svc(ledger).create_booking(ARGS, STATIC)
    assert r["status"] == "error" and len(ledger.calls) == 1


async def test_ambiguous_then_rejected_stays_unknown():
    ledger = SeqLedger({"book": Sequence(AMBIGUOUS, REJECTED)})
    assert (await svc(ledger).create_booking(ARGS, STATIC))["status"] == "unknown_outcome"


async def test_retries_respect_the_time_budget():
    ledger = SeqLedger({"book": Sequence(*[AMBIGUOUS] * 10)})
    s = svc(ledger, write_budget_s=0.3, write_attempts=10)
    assert (await s.create_booking(ARGS, STATIC))["status"] == "unknown_outcome"
    assert len(ledger.calls) <= 2


async def test_cancel_ambiguous_then_already_cancelled_reports_cancelled():
    cancelled = {"status": "cancelled", "already_cancelled": True, "booking": {**BOOKING, "status": "cancelled"}}
    ledger = SeqLedger({"cancel": Sequence(AMBIGUOUS, cancelled)})
    r = await svc(ledger).cancel_booking(CANCEL, STATIC)
    assert r["status"] == "cancelled" and r["data"]["already_cancelled"] is False
    assert ledger.calls[0][1] == ledger.calls[1][1]


async def test_cancel_unresolved_is_unknown_outcome():
    ledger = SeqLedger({"cancel": Sequence(AMBIGUOUS, AMBIGUOUS, AMBIGUOUS)})
    r = await svc(ledger).cancel_booking(CANCEL, STATIC)
    assert r["status"] == "unknown_outcome" and "not been cancelled" not in r["message"]


async def test_lookup_is_not_retried():
    """Lookups count failed verifications; they are reads, so an error is safe to report as-is."""
    ledger = SeqLedger({"lookup": Sequence(AMBIGUOUS)})
    r = await svc(ledger).get_booking_details({"reference": "SMK7P3AX", "verification_code": "123456"}, STATIC)
    assert r["status"] == "error" and len(ledger.calls) == 1


# ---------------------------------------------------------------- C. verification-code key rotation

async def test_rotation_sends_previous_code_and_returns_the_matching_one():
    ledger = FakeLedger({"book": {**CONFIRMED, "replayed": True, "code_index": 1}})
    args = phase2({"quote_id": QID, "guest_name": "Ann Lee", "caller_confirmed": True}, key=b"new-key")
    r = await svc(ledger, code_derivation_key=b"new-key", code_derivation_key_previous=b"old-key").create_booking(args, STATIC)
    sent = ledger.calls[0][1]
    assert sent["verification_code"] == derive_verification_code(b"new-key", QID)
    assert sent["previous_codes"] == [derive_verification_code(b"old-key", QID)]
    assert r["status"] == "confirmed" and r["data"]["verification_code"] == derive_verification_code(b"old-key", QID)


async def test_no_previous_key_means_no_previous_codes_field():
    ledger = FakeLedger({"book": CONFIRMED})
    await svc(ledger).create_booking(ARGS, STATIC)
    assert "previous_codes" not in ledger.calls[0][1]


@pytest.mark.parametrize("index", [-1, None, 5])
async def test_unmatched_code_is_never_spoken(index):
    resp = {**CONFIRMED, "replayed": True}
    if index is None:
        resp.pop("code_index")
    else:
        resp["code_index"] = index
    r = await svc(FakeLedger({"book": resp})).create_booking(ARGS, STATIC)
    assert r["status"] == "confirmed_code_unavailable" and r["ok"]
    assert "verification_code" not in r["data"] and "verification_code_spoken" not in r["data"]
    assert r["data"]["reference"] == BOOKING["reference"]


# ---------------------------------------------------------------- B. abuse caps

async def test_rate_limited_maps_to_booking_disabled():
    r = await svc(FakeLedger({"quote": {"status": "rate_limited"}})).check_room_availability(AVAIL, STATIC)
    assert (r["status"], r["data"]["reason"]) == ("booking_disabled", "rate_limited")
    r = await svc(FakeLedger({"book": {"status": "rate_limited"}})).create_booking(ARGS, STATIC)
    assert (r["status"], r["data"]["reason"]) == ("booking_disabled", "rate_limited")


# ---------------------------------------------------------------- ledger client classification

@pytest.mark.parametrize(("behaviour", "ambiguous", "retryable"), [
    (httpx.ReadTimeout("t"), True, True),
    (httpx.RemoteProtocolError("dropped"), True, True),
    (httpx.ConnectError("refused"), False, True),
    (httpx.ConnectTimeout("t"), False, True),
    (401, False, False),
    (503, True, True),          # gateway 503 (body not the bridge's): may have committed → ambiguous
    (500, True, True),
    (502, True, True),
    (504, True, True),
])
async def test_ledger_failure_classification(behaviour, ambiguous, retryable):
    def handler(request):
        if isinstance(behaviour, Exception):
            raise behaviour
        return httpx.Response(behaviour, json={"status": "x"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        with pytest.raises(LedgerUnavailable) as e:
            await LedgerClient(c, "http://ledger.test", b"k").book({}, "t-1", timeout_s=0.5)
    assert (e.value.ambiguous, e.value.retryable) == (ambiguous, retryable)


# ---------------------------------------------------------------- 503 classification (gateway vs bridge)

def _ledger_over(handler):
    return LedgerClient(httpx.AsyncClient(transport=httpx.MockTransport(handler)), "http://ledger.test", b"k")


@pytest.mark.parametrize("response", [
    httpx.Response(503, text="Service Unavailable"),                 # upstream gateway, non-JSON
    httpx.Response(503, json={"error": "upstream unavailable"}),     # gateway JSON without a status
    httpx.Response(503, json={"status": "unavailable"}),             # any status other than the bridge's
    httpx.Response(503, json=["misconfigured"]),                     # not the bridge's object shape
])
async def test_non_bridge_503_is_ambiguous_and_retryable(response):
    with pytest.raises(LedgerUnavailable) as e:
        await _ledger_over(lambda r: response).book({}, "t-1", timeout_s=0.5)
    assert (e.value.reason, e.value.ambiguous, e.value.retryable) == ("http_503", True, True)


async def test_bridge_misconfigured_503_is_definite_and_not_retried():
    with pytest.raises(LedgerUnavailable) as e:
        await _ledger_over(lambda r: httpx.Response(503, json={"status": "misconfigured"})).book({}, "t-1")
    assert (e.value.ambiguous, e.value.retryable) == (False, False)


async def test_book_gateway_503_after_commit_is_reconciled_by_replay(logs):
    """The commit happened but the gateway answered 503: the same-quote retry replays the booking."""
    calls = []

    def handler(request):
        calls.append(request.url.path)
        if len(calls) == 1:
            return httpx.Response(503, text="Service Unavailable")
        return httpx.Response(200, json={**CONFIRMED, "replayed": True})

    r = await svc(_ledger_over(handler)).create_booking(ARGS, STATIC)
    assert calls == ["/v1/book", "/v1/book"]
    assert r["status"] == "confirmed" and r["data"]["replayed"] is True
    assert any(l["event"] == "ledger_reconciled" and l["after_ambiguous"] for l in logs)


async def test_book_persistent_gateway_503_is_unknown_outcome_not_failure():
    r = await svc(_ledger_over(lambda req: httpx.Response(503, text="busy")), write_attempts=3).create_booking(ARGS, STATIC)
    assert r["status"] == "unknown_outcome" and "has not been confirmed" not in r["message"]


async def test_cancel_gateway_503_after_commit_is_not_reported_as_already_cancelled():
    calls = []

    def handler(request):
        calls.append(request.url.path)
        if len(calls) == 1:
            return httpx.Response(503, text="Service Unavailable")
        return httpx.Response(200, json={"status": "cancelled", "already_cancelled": True,
                                         "booking": {**BOOKING, "status": "cancelled"}})

    r = await svc(_ledger_over(handler)).cancel_booking(CANCEL, STATIC)
    assert len(calls) == 2
    assert r["status"] == "cancelled" and r["data"]["already_cancelled"] is False


async def test_bridge_misconfigured_503_fails_definitely_after_one_attempt():
    calls = []

    def handler(request):
        calls.append(request.url.path)
        return httpx.Response(503, json={"status": "misconfigured"})

    r = await svc(_ledger_over(handler)).create_booking(ARGS, STATIC)
    assert len(calls) == 1
    assert r["status"] == "error" and "has not been confirmed" in r["message"]


async def test_unreadable_200_is_ambiguous():
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, text="<html>"))) as c:
        with pytest.raises(LedgerUnavailable) as e:
            await LedgerClient(c, "http://ledger.test", b"k").book({}, "t-1")
    assert e.value.ambiguous


# ---------------------------------------------------------------- static MCP authentication

@pytest.fixture
async def app_client():
    app = App(settings=make_settings(), kv=MemoryKV({"config/flags": {"booking_enabled": True}}))
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")
    yield client
    await client.aclose()
    await app.shutdown()


LIST = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}


async def test_static_bearer_accepted(app_client):
    r = await app_client.post("/mcp", json=LIST, headers=static_headers())
    assert r.status_code == 200 and len(r.json()["result"]["tools"]) == 5


@pytest.mark.parametrize("auth", [None, "Bearer wrong-token-of-sufficient-length-000000", "Basic abc",
                                  "Bearer ", "bearer static-token-for-unit-tests-012345678"])
async def test_missing_or_invalid_bearer_rejected_without_leaking(app_client, logs, auth):
    headers = {"accept": "application/json, text/event-stream"}
    if auth is not None:
        headers["authorization"] = auth
    r = await app_client.post("/mcp", json=LIST, headers=headers)
    assert r.status_code == 401
    assert "static-token-for-unit-tests" not in r.text and "static-token-for-unit-tests" not in json.dumps(logs)


async def test_per_call_token_rejected_in_static_mode(app_client):
    r = await app_client.post("/mcp", json=LIST, headers={**static_headers(), "authorization": "Bearer smt1.abc.def"})
    assert r.status_code == 401


async def test_static_mode_has_no_caller_identity():
    from function.staymate.auth import authenticate
    ctx, _ = authenticate({"authorization": "Bearer static-token-for-unit-tests-0123456789"}, make_settings())
    assert ctx is not None and ctx.mode == "static"
    assert ctx.session_ref is None and ctx.caller_ref is None and ctx.caller_hash is None
