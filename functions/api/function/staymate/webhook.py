"""Dynamic-variables webhook (SPEC §8).

Fast, read-mostly and fail-safe: one internal deadline (`dv_deadline_ms`, measured from the start of the request,
so signature checking and parsing count against it) bounds the whole operation — KV reads and writes together, not
each request separately. Any failure or a missed deadline falls back to the defaults the assistant has configured
(booking disabled, new caller). The deadline must stay below the assistant's `dynamic_variables_webhook_timeout_ms`
(3000 ms; KV via the binding proxy is ~1 s per call, docs/DEBUGLOG.md #24).
Personalization is generic — no names or reservation details are ever returned (D-016).

Ledger warm-up (D-027): an optional `warm` callable (a signed ledger ping) runs concurrently with the KV work, only
for authenticated, well-formed requests. It never extends the response: when the KV work ends (or the deadline
passes) an unfinished ping is cancelled before the response is built. Telnyx does not document any background
execution after an HTTP response ("containers are reclaimed without notice"), so nothing is left running after
it. The benefit relies on observed ledger behaviour only: a ledger request whose client went away still finished
its cold start on the ledger side (DEBUGLOG #27). Whether that holds is to be verified live (VALIDATION P20).
"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Mapping

from .catalog import HOTEL_NAME
from .config import Settings
from .flags import FlagReader
from .kv import KV, KVError
from .obs import Timer, log, short_hash
from .security import (SignatureError, call_ref, caller_hash, encrypt_for_telnyx, mint_call_token,
                       new_trace_id, normalize_phone, verify_telnyx_signature)

GUEST_TTL_SECS = 180 * 24 * 3600
CALL_TTL_SECS = 2 * 3600


def default_variables(settings: Settings, trace_id: str) -> dict[str, str]:
    return {
        "hotel_name": HOTEL_NAME,
        "booking_enabled": "false",
        "is_returning": "false",
        "welcome_line": f"Welcome to {HOTEL_NAME}.",
        "caller_verified": "false",
        "front_desk_number": settings.front_desk_number,
        "trace_id": trace_id,
    }


Warm = Callable[[str], Awaitable[Any]]


async def _stop_warm(task: "asyncio.Task[Any] | None", started: Timer | None) -> dict[str, Any]:
    """Cancel an unfinished warm-up ping (never awaited past the KV work) and describe what happened."""
    if task is None or started is None:
        return {"warm": "off"}
    if not task.done():
        task.cancel()
        await asyncio.wait({task})          # returns once it has stopped; never raises the ping's error
        if not task.cancelled():
            task.exception()                # finished during cancellation: mark its result as retrieved
        return {"warm": "cancelled", "warm_ms": started.ms()}
    exc = task.exception() if not task.cancelled() else None
    return {"warm": "ok" if exc is None else "error", "warm_ms": started.ms(),
            "warm_error": type(exc).__name__ if exc is not None else None}


async def handle_dynamic_variables(body: bytes, headers: Mapping[str, str], settings: Settings, kv: KV,
                                   flags: FlagReader, now: float | None = None,
                                   warm: Warm | None = None) -> tuple[int, dict[str, Any]]:
    t = Timer()
    epoch = now if now is not None else time.time()
    trace_id = new_trace_id()

    if settings.dv_signature_mode == "enforce":
        if not settings.telnyx_public_key:
            log("dv_rejected", "error", route="/dv", error_code="public_key_missing", trace_id=trace_id)
            return 401, {"error": "unauthorized"}
        try:
            verify_telnyx_signature(settings.telnyx_public_key, headers.get("telnyx-signature-ed25519"),
                                    headers.get("telnyx-timestamp"), body, now=epoch)
        except SignatureError as e:
            log("dv_rejected", "warn", route="/dv", error_code=str(e), trace_id=trace_id, latency_ms=t.ms())
            return 401, {"error": "unauthorized"}

    try:
        event = json.loads(body)
        payload = event["data"]["payload"]
        if not isinstance(payload, dict):  # `[]`, null, strings: reject (a falsy-default here hid this once)
            raise TypeError
    except (ValueError, KeyError, TypeError, AttributeError):
        log("dv_rejected", "warn", route="/dv", error_code="bad_payload", trace_id=trace_id)
        return 400, {"error": "bad_request"}

    variables = default_variables(settings, trace_id)
    phone = normalize_phone(payload.get("telnyx_end_user_target"))
    verified = payload.get("telnyx_end_user_target_verified") is True
    ccid = payload.get("call_control_id")
    cref = call_ref(ccid) if isinstance(ccid, str) and ccid else None
    chash = caller_hash(settings.caller_hash_key, phone) if phone and settings.caller_hash_key else None
    variables["caller_verified"] = "true" if verified else "false"
    state: dict[str, Any] = {}

    async def work() -> None:
        reads = Timer()
        state["phase"] = "reads"

        async def read_flags() -> None:
            state["flag"] = await flags.booking(retry=False)    # one read: the whole webhook has its own deadline

        async def read_guest() -> None:
            if chash:
                try:
                    state["snapshot"] = await kv.get_json(f"guest/{chash}")
                    state["snapshot_read"] = True
                except KVError:
                    state["snapshot_read"] = False

        await asyncio.gather(read_flags(), read_guest())
        state["reads_ms"] = reads.ms()
        writes_t = Timer()
        state["phase"] = "writes"
        iso = datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec="seconds")
        snap = state.get("snapshot") if isinstance(state.get("snapshot"), dict) else {}
        writes = []
        if chash and state.get("snapshot_read"):
            calls = snap.get("calls") if isinstance(snap.get("calls"), int) else 0
            writes.append(kv.put_json(f"guest/{chash}", {
                "v": 1, "first_seen": snap.get("first_seen", iso), "last_seen": iso, "calls": calls + 1,
            }, ttl_secs=GUEST_TTL_SECS))
        if cref:
            flag = state.get("flag")
            writes.append(kv.put_json(f"call/{cref}", {
                "trace_id": trace_id, "caller_hash": chash, "verified": verified,
                "booking_enabled": bool(flag and flag.enabled), "is_returning": bool(snap.get("calls")),
                "started_at": iso,
            }, ttl_secs=CALL_TTL_SECS))
        results = await asyncio.gather(*writes, return_exceptions=True)
        state["write_errors"] = sum(1 for r in results if isinstance(r, Exception))
        state["writes_ms"] = writes_t.ms()
        state["phase"] = "done"

    outcome = "ok"
    remaining_s = settings.dv_deadline_ms / 1000 - t.ms() / 1000     # whole request, not per KV call
    warm_task: asyncio.Task[Any] | None = None
    warm_t: Timer | None = None
    if warm is not None and remaining_s > 0:
        warm_t = Timer()
        warm_task = asyncio.create_task(warm(trace_id))               # concurrent with the KV work only
    try:
        if remaining_s <= 0:
            raise asyncio.TimeoutError
        await asyncio.wait_for(work(), timeout=remaining_s)
    except asyncio.TimeoutError:
        outcome = "deadline"                                            # fail closed: defaults stay
    finally:
        warm_info = await _stop_warm(warm_task, warm_t)                 # nothing outlives the response
    if outcome == "ok" and state.get("write_errors"):
        outcome = "partial"

    flag = state.get("flag")
    if flag is not None and flag.enabled:
        variables["booking_enabled"] = "true"
    snap = state.get("snapshot")
    if isinstance(snap, dict) and isinstance(snap.get("calls"), int) and snap["calls"] >= 1:
        variables["is_returning"] = "true"
        variables["welcome_line"] = f"Welcome back to {HOTEL_NAME}."

    response: dict[str, Any] = {"dynamic_variables": variables}
    if settings.per_call_tokens and settings.mcp_token_key and len(settings.mcp_enc_key) == 32:
        token = mint_call_token(settings.mcp_token_key, {
            "cr": cref or f"anon-{trace_id}", "ch": chash if verified else None, "vf": verified, "tid": trace_id,
        }, now=epoch)
        response["encrypted_dynamic_variables"] = {"mcp_token": encrypt_for_telnyx(settings.mcp_enc_key, token)}

    log("dv_request", route="/dv", outcome=outcome, trace_id=trace_id, call_ref=cref, ccid=ccid,
        caller=short_hash(chash), verified=verified, is_returning=variables["is_returning"],
        booking_enabled=variables["booking_enabled"], flag_source=getattr(flag, "source", None),
        per_call_token="encrypted_dynamic_variables" in response, latency_ms=t.ms(),
        deadline_ms=settings.dv_deadline_ms, reads_ms=state.get("reads_ms"), writes_ms=state.get("writes_ms"),
        phase=state.get("phase", "not_started"), write_errors=state.get("write_errors"))
    if warm_info["warm"] != "off":
        log("ledger_warm", route="/dv", outcome=warm_info["warm"], trace_id=trace_id, call_ref=cref,
            latency_ms=warm_info.get("warm_ms"), error_code=warm_info.get("warm_error"))
    return 200, response
