"""Ledger warm-up from the dynamic-variables webhook (C1, D-027).

The ping runs concurrently with the KV work and is cancelled when that work ends: it never delays the response
and nothing keeps running after it (Telnyx documents no background execution after the response).
"""

from __future__ import annotations

import asyncio
import json

from function.staymate.flags import FlagReader
from function.staymate.kv import MemoryKV
from function.staymate.webhook import handle_dynamic_variables
from tests.conftest import make_settings

BODY = json.dumps({"data": {"event_type": "assistant.initialization", "payload": {
    "telnyx_end_user_target": "+919876543210", "telnyx_end_user_target_verified": False,
    "call_control_id": "v3:call-123"}}}).encode()


class Warm:
    def __init__(self, delay_s: float, fail: bool = False) -> None:
        self.delay_s, self.fail = delay_s, fail
        self.started = self.finished = self.cancelled = 0
        self.trace_ids: list[str] = []

    async def __call__(self, trace_id: str) -> dict:
        self.started += 1
        self.trace_ids.append(trace_id)
        try:
            await asyncio.sleep(self.delay_s)
        except asyncio.CancelledError:
            self.cancelled += 1
            raise
        if self.fail:
            raise RuntimeError("ConnectError")
        self.finished += 1
        return {"status": "ok"}


async def run(warm, kv_delay=0.0, settings=None, body=BODY):
    kv = MemoryKV({"config/flags": {"booking_enabled": True}})
    kv.delay_s = kv_delay
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    status, payload = await handle_dynamic_variables(body, {}, settings or make_settings(), kv, FlagReader(kv),
                                                     warm=warm)
    return status, payload, loop.time() - t0


async def test_slow_ping_never_delays_the_response_and_is_cancelled(logs):
    warm = Warm(delay_s=5.0)                          # a cold ledger
    status, payload, took = await run(warm, kv_delay=0.05)
    assert status == 200 and payload["dynamic_variables"]["booking_enabled"] == "true"
    assert took < 1.0                                 # bounded by the KV work, not the 5 s ping
    assert warm.started == 1 and warm.cancelled == 1 and warm.finished == 0
    await asyncio.sleep(0)
    assert not [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]   # nothing left running
    (w,) = [l for l in logs if l["event"] == "ledger_warm"]
    assert w["outcome"] == "cancelled" and w["trace_id"] == warm.trace_ids[0]


async def test_fast_ping_is_logged_ok(logs):
    warm = Warm(delay_s=0.0)
    status, _, _ = await run(warm, kv_delay=0.05)
    assert status == 200 and warm.finished == 1
    (w,) = [l for l in logs if l["event"] == "ledger_warm"]
    assert w["outcome"] == "ok" and isinstance(w["latency_ms"], (int, float))


async def test_failing_ping_does_not_change_the_variables(logs):
    status, payload, _ = await run(Warm(delay_s=0.0, fail=True), kv_delay=0.05)
    assert status == 200 and payload["dynamic_variables"]["booking_enabled"] == "true"
    (w,) = [l for l in logs if l["event"] == "ledger_warm"]
    assert w["outcome"] == "error" and w["error_code"] == "RuntimeError"


async def test_deadline_is_unchanged_with_a_warm_up(logs):
    s = make_settings(dv_deadline_ms=200)
    warm = Warm(delay_s=5.0)
    status, payload, took = await run(warm, kv_delay=1.0, settings=s)       # KV slower than the deadline
    assert status == 200 and took < 0.6 and warm.cancelled == 1
    assert payload["dynamic_variables"]["booking_enabled"] == "false"       # fail closed, as before
    (dv,) = [l for l in logs if l["event"] == "dv_request"]
    assert dv["outcome"] == "deadline"


async def test_rejected_requests_do_not_ping_the_ledger(logs):
    warm = Warm(delay_s=0.0)
    status, _, _ = await run(warm, body=b"not json")
    assert status == 400 and warm.started == 0
    status, _, _ = await run(warm, settings=make_settings(dv_signature_mode="enforce", telnyx_public_key=""))
    assert status == 401 and warm.started == 0
    assert not [l for l in logs if l["event"] == "ledger_warm"]


async def test_no_warm_callable_means_no_warm_log(logs):
    status, _, _ = await run(None)
    assert status == 200 and not [l for l in logs if l["event"] == "ledger_warm"]
