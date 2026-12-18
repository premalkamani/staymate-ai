import asyncio
import base64
import json
import time

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from function.staymate.auth import authenticate
from function.staymate.flags import FlagReader
from function.staymate.kv import MemoryKV
from function.staymate.security import (caller_hash, decrypt_from_telnyx, mint_call_token, verify_call_token)
from function.staymate.webhook import handle_dynamic_variables
from tests.conftest import ENC_KEY, assert_no_secrets, make_settings

PHONE = "+919876543210"


# ---------------------------------------------------------------- MCP auth (C2)

def test_static_bearer():
    s = make_settings()
    ctx, reason = authenticate({"authorization": "Bearer static-token-for-unit-tests-0123456789"}, s)
    assert reason == "ok" and ctx.mode == "static"
    assert ctx.session_ref is None and ctx.caller_ref is None  # integration identity only
    for headers, why in [({}, "missing_bearer"), ({"authorization": "Bearer nope"}, "bad_bearer"),
                         ({"authorization": "Basic static-token-for-unit-tests-0123456789"}, "missing_bearer")]:
        assert authenticate(headers, s) == (None, why)


def test_per_call_token_rejected_unless_enabled():
    s = make_settings()
    tok = mint_call_token(b"token-key", {"cr": "c1", "ch": None, "vf": False, "tid": "t-1"})
    assert authenticate({"authorization": f"Bearer {tok}"}, s) == (None, "per_call_disabled")


def test_per_call_token_modes():
    s = make_settings(mcp_auth_mode="both")
    unverified = mint_call_token(b"token-key", {"cr": "c1", "ch": "h" * 32, "vf": False, "tid": "t-1"})
    ctx, _ = authenticate({"authorization": f"Bearer {unverified}"}, s)
    assert (ctx.mode, ctx.session_ref, ctx.caller_ref, ctx.caller_hash, ctx.trace_id) == \
        ("per_call", "call:c1", "call:c1", None, "t-1")
    verified = mint_call_token(b"token-key", {"cr": "c2", "ch": "h" * 32, "vf": True, "tid": "t-2"})
    ctx, _ = authenticate({"authorization": f"Bearer {verified}"}, s)
    assert ctx.caller_ref == "caller:" + "h" * 32 and ctx.verified
    expired = mint_call_token(b"token-key", {"cr": "c3", "tid": "t"}, now=time.time() - 10_000, ttl=60)
    assert authenticate({"authorization": f"Bearer {expired}"}, s) == (None, "token_expired")
    forged = mint_call_token(b"other-key", {"cr": "c4", "tid": "t"})
    assert authenticate({"authorization": f"Bearer {forged}"}, s) == (None, "token_bad_signature")
    assert authenticate({"authorization": "Bearer static-token-for-unit-tests-0123456789"}, s)[0].mode == "static"
    only = make_settings(mcp_auth_mode="per_call")
    assert authenticate({"authorization": "Bearer static-token-for-unit-tests-0123456789"}, only) == (None, "bad_bearer")


# ---------------------------------------------------------------- dynamic variables webhook

def event(phone=PHONE, verified=False, ccid="v3:call-123"):
    return json.dumps({"data": {"record_type": "event", "event_type": "assistant.initialization", "id": "e1",
                                "payload": {"telnyx_end_user_target": phone, "telnyx_end_user_target_verified": verified,
                                            "call_control_id": ccid, "telnyx_agent_target": "+918000000000",
                                            "telnyx_conversation_channel": "phone_call", "assistant_id": "a1"}}}).encode()


async def dv(settings, kv, body=None, headers=None):
    return await handle_dynamic_variables(body or event(), headers or {}, settings, kv, FlagReader(kv))


async def test_new_caller_defaults_and_writes(logs):
    s = make_settings()
    kv = MemoryKV({"config/flags": {"booking_enabled": True}})
    status, resp = await dv(s, kv)
    v = resp["dynamic_variables"]
    assert status == 200
    assert v["is_returning"] == "false" and v["booking_enabled"] == "true"
    assert v["welcome_line"] == "Welcome to StayMate Grand Hotel."
    assert all(isinstance(x, str) for x in v.values())
    h = caller_hash(b"caller-key", PHONE)
    assert kv.data[f"guest/{h}"]["calls"] == 1 and kv.ttls[f"guest/{h}"] == 180 * 24 * 3600
    call_keys = [k for k in kv.data if k.startswith("call/")]
    assert len(call_keys) == 1 and ":" not in call_keys[0] and kv.ttls[call_keys[0]] == 7200
    assert "encrypted_dynamic_variables" not in resp
    text = json.dumps(resp) + json.dumps(logs) + json.dumps(kv.data)
    assert_no_secrets(text, PHONE, "9876543210")
    assert logs[-1]["event"] == "dv_request" and logs[-1]["outcome"] == "ok"


async def test_returning_caller_is_generic():
    s = make_settings()
    kv = MemoryKV({"config/flags": {"booking_enabled": True}})
    await dv(s, kv)
    _, resp = await dv(s, kv)
    v = resp["dynamic_variables"]
    assert v["is_returning"] == "true"
    assert v["welcome_line"] == "Welcome back to StayMate Grand Hotel."
    assert set(v) == {"hotel_name", "booking_enabled", "is_returning", "welcome_line", "caller_verified",
                      "front_desk_number", "trace_id"}  # no names, dates or reservation details
    h = caller_hash(b"caller-key", PHONE)
    assert kv.data[f"guest/{h}"]["calls"] == 2


async def test_anonymous_caller():
    kv = MemoryKV({"config/flags": {"booking_enabled": True}})
    status, resp = await dv(make_settings(), kv, event(phone="anonymous"))
    assert status == 200 and resp["dynamic_variables"]["is_returning"] == "false"
    assert not any(k.startswith("guest/") for k in kv.data)


async def test_kv_outage_returns_safe_defaults():
    kv = MemoryKV({"config/flags": {"booking_enabled": True}})
    kv.fail = True
    status, resp = await dv(make_settings(), kv)
    assert status == 200
    assert resp["dynamic_variables"]["booking_enabled"] == "false"
    assert resp["dynamic_variables"]["is_returning"] == "false"


async def test_deadline_bounds_latency():
    kv = MemoryKV({"config/flags": {"booking_enabled": True}})
    kv.delay_s = 2.0
    start = time.perf_counter()
    status, resp = await dv(make_settings(dv_deadline_ms=200), kv)
    assert time.perf_counter() - start < 0.6
    assert status == 200 and resp["dynamic_variables"]["booking_enabled"] == "false"


async def test_slow_flag_read_fails_closed_and_logs_the_phase(logs):
    kv = MemoryKV({"config/flags": {"booking_enabled": True}})
    kv.delay_s = 2.0
    status, resp = await dv(make_settings(dv_deadline_ms=200), kv)
    assert status == 200 and resp["dynamic_variables"]["booking_enabled"] == "false"     # fail closed
    line = logs[-1]
    assert line["event"] == "dv_request" and line["outcome"] == "deadline"
    assert line["phase"] == "reads" and line["deadline_ms"] == 200
    assert "reads_ms" not in line and "writes_ms" not in line          # obs.log drops unset (None) fields


async def test_deadline_bounds_the_whole_operation_not_each_kv_call(logs):
    """Every KV call (0.3 s) is under the deadline (0.5 s); reads + writes together (0.6 s) are not."""
    kv = MemoryKV({"config/flags": {"booking_enabled": True}})
    kv.delay_s = 0.3
    start = time.perf_counter()
    status, resp = await dv(make_settings(dv_deadline_ms=500), kv)
    elapsed = time.perf_counter() - start
    assert status == 200 and elapsed < 0.58                 # a per-call timeout would have let this run 0.6 s
    line = logs[-1]
    assert line["outcome"] == "deadline" and line["phase"] == "writes"
    assert 280 <= line["reads_ms"] < 500 and "writes_ms" not in line
    # the flag was read before the deadline, so it is used; nothing unread is ever assumed enabled
    assert resp["dynamic_variables"]["booking_enabled"] == "true"


async def test_deadline_counts_from_request_start(logs, monkeypatch):
    """Time spent before KV (signature check, parsing) is charged to the same deadline."""
    import function.staymate.webhook as wh
    monkeypatch.setattr(wh, "verify_telnyx_signature", lambda *a, **k: time.sleep(0.15))
    kv = MemoryKV({"config/flags": {"booking_enabled": True}})
    s = make_settings(dv_deadline_ms=100, dv_signature_mode="enforce", telnyx_public_key="k")
    status, resp = await dv(s, kv)
    assert status == 200 and resp["dynamic_variables"]["booking_enabled"] == "false"
    assert logs[-1]["outcome"] == "deadline" and logs[-1]["phase"] == "not_started"
    assert not any(k.startswith(("guest/", "call/")) for k in kv.data)                 # no KV work started


async def test_dv_request_log_has_latency_breakdown(logs):
    kv = MemoryKV({"config/flags": {"booking_enabled": True}})
    await dv(make_settings(dv_deadline_ms=2500), kv)
    line = logs[-1]
    assert line["outcome"] == "ok" and line["phase"] == "done" and line["deadline_ms"] == 2500
    assert isinstance(line["reads_ms"], (int, float)) and isinstance(line["writes_ms"], (int, float))
    assert line["write_errors"] == 0
    assert line["latency_ms"] >= line["reads_ms"] + line["writes_ms"] - 1


async def test_bad_payloads():
    kv = MemoryKV()
    for body in (b"not json", b"{}", b'{"data": {"payload": []}}'):
        status, _ = await dv(make_settings(), kv, body)
        assert status == 400


def _sign(sk, ts: str, body: bytes) -> dict:
    return {"telnyx-timestamp": ts, "telnyx-signature-ed25519": base64.b64encode(sk.sign(f"{ts}|".encode() + body)).decode()}


async def test_signature_enforced():
    sk = Ed25519PrivateKey.generate()
    pub = base64.b64encode(sk.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)).decode()
    s = make_settings(dv_signature_mode="enforce", telnyx_public_key=pub)
    kv = MemoryKV()
    body = event()
    ts = str(int(time.time()))
    assert (await dv(s, kv, body, _sign(sk, ts, body)))[0] == 200
    assert (await dv(s, kv, body, {}))[0] == 401
    assert (await dv(s, kv, body + b" ", _sign(sk, ts, body)))[0] == 401
    other = Ed25519PrivateKey.generate()
    assert (await dv(s, kv, body, _sign(other, ts, body)))[0] == 401
    assert (await dv(make_settings(dv_signature_mode="enforce", telnyx_public_key=""), kv, body, _sign(sk, ts, body)))[0] == 401


async def test_per_call_token_minted_and_verifiable():
    s = make_settings(mcp_auth_mode="both")
    kv = MemoryKV({"config/flags": {"booking_enabled": True}})
    _, resp = await dv(s, kv, event(verified=True))
    enc = resp["encrypted_dynamic_variables"]["mcp_token"]
    assert "smt1" not in enc  # encrypted, not plaintext
    token = decrypt_from_telnyx(ENC_KEY, enc)
    claims = verify_call_token(b"token-key", token)
    assert claims["vf"] is True and claims["ch"] == caller_hash(b"caller-key", PHONE)
    assert claims["tid"] == resp["dynamic_variables"]["trace_id"]
    ctx, _ = authenticate({"authorization": f"Bearer {token}"}, s)
    assert ctx.verified and ctx.session_ref.startswith("call:")
    # unverified caller: no caller hash in the token
    _, resp2 = await dv(s, kv, event(verified=False))
    claims2 = verify_call_token(b"token-key", decrypt_from_telnyx(ENC_KEY, resp2["encrypted_dynamic_variables"]["mcp_token"]))
    assert claims2["ch"] is None
