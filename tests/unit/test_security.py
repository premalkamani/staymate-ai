import base64
import time

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from function.staymate import security as s
from function.staymate.config import Settings

KEY = b"k" * 32


def test_normalize_phone():
    assert s.normalize_phone("+1 (555) 123-4567") == "+15551234567"
    assert s.normalize_phone("0044 20 7946 0958") == "+442079460958"
    for bad in ("5551234567", "+0123", "anonymous", "", None, 15551234567):
        assert s.normalize_phone(bad) is None


def test_caller_hash_is_keyed_and_stable():
    a = s.caller_hash(KEY, "+15551234567")
    assert a == s.caller_hash(KEY, "+15551234567")
    assert a != s.caller_hash(b"other", "+15551234567")
    assert len(a) == 32 and "5551234567" not in a


def test_call_ref_is_kv_safe():
    ref = s.call_ref("v3:abc:def")
    assert len(ref) == 32 and ":" not in ref


def test_verification_code_derivation():
    c1 = s.derive_verification_code(KEY, "q_" + "A" * 22)
    assert c1 == s.derive_verification_code(KEY, "q_" + "A" * 22)
    assert len(c1) == 4 and c1.isdigit()                 # D-028: four digits, a string (leading zeros kept)
    codes = {s.derive_verification_code(KEY, f"q_{i:022d}") for i in range(3000)}
    assert all(len(c) == 4 for c in codes) and any(c.startswith("0") for c in codes)
    assert c1 != s.derive_verification_code(KEY, "q_" + "B" * 22)
    assert c1 != s.derive_verification_code(b"other", "q_" + "A" * 22)


def test_bridge_signature_binds_all_parts():
    base = s.bridge_signature(KEY, 100, "post", "/v1/book", b"{}")
    assert base == s.bridge_signature(KEY, 100, "POST", "/v1/book", b"{}")
    assert base != s.bridge_signature(KEY, 101, "POST", "/v1/book", b"{}")
    assert base != s.bridge_signature(KEY, 100, "POST", "/v1/cancel", b"{}")
    assert base != s.bridge_signature(KEY, 100, "POST", "/v1/book", b'{"a":1}')
    h = s.bridge_headers(KEY, "POST", "/v1/book", b"{}", "t-1", now=100)
    assert h["X-StayMate-Signature"] == base and h["X-Trace-Id"] == "t-1"


# ---------------------------------------------------------------- per-call token

def test_token_roundtrip_and_rejections():
    now = 1_000_000
    tok = s.mint_call_token(KEY, {"cr": "abc", "ch": None, "vf": False, "tid": "t-1"}, now=now, ttl=60)
    claims = s.verify_call_token(KEY, tok, now=now + 30)
    assert claims["cr"] == "abc" and claims["exp"] == now + 60
    with pytest.raises(s.TokenError, match="expired"):
        s.verify_call_token(KEY, tok, now=now + 60)
    with pytest.raises(s.TokenError, match="bad_signature"):
        s.verify_call_token(b"x" * 32, tok, now=now)
    head, payload, sig = tok.split(".")
    forged = s.b64url_encode(b'{"v":1,"cr":"zzz","exp":9999999999}')
    with pytest.raises(s.TokenError):
        s.verify_call_token(KEY, f"{head}.{forged}.{sig}", now=now)
    for junk in ("", "smt1.x", "abc.def.ghi", "smt1.!!.??"):
        with pytest.raises(s.TokenError):
            s.verify_call_token(KEY, junk, now=now)


def test_encrypted_variable_roundtrip():
    enc = s.encrypt_for_telnyx(KEY, "smt1.payload.sig")
    assert s.decrypt_from_telnyx(KEY, enc) == "smt1.payload.sig"
    assert enc != s.encrypt_for_telnyx(KEY, "smt1.payload.sig")  # random nonce
    raw = s.b64url_decode(enc)
    assert len(raw) == 12 + len("smt1.payload.sig") + 16
    with pytest.raises(ValueError):
        s.encrypt_for_telnyx(b"short", "x")


# ---------------------------------------------------------------- webhook signature

def _signed(body: bytes, ts: int):
    sk = Ed25519PrivateKey.generate()
    pub = base64.b64encode(sk.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)).decode()
    sig = base64.b64encode(sk.sign(f"{ts}|".encode() + body)).decode()
    return pub, sig


def test_telnyx_signature():
    now = int(time.time())
    body = b'{"data":{}}'
    pub, sig = _signed(body, now)
    s.verify_telnyx_signature(pub, sig, str(now), body, now=now)
    with pytest.raises(s.SignatureError, match="bad_signature"):
        s.verify_telnyx_signature(pub, sig, str(now), body + b" ", now=now)
    with pytest.raises(s.SignatureError, match="stale_timestamp"):
        s.verify_telnyx_signature(pub, sig, str(now), body, now=now + 301)
    with pytest.raises(s.SignatureError, match="missing_headers"):
        s.verify_telnyx_signature(pub, None, str(now), body, now=now)
    with pytest.raises(s.SignatureError):
        s.verify_telnyx_signature(pub, "not-base64!!", str(now), body, now=now)


# ---------------------------------------------------------------- settings

def test_settings_from_env_and_missing():
    P = "STAYMATE_CC_"
    st = Settings.from_env({P + "MCP_AUTH_MODE": "both", P + "MCP_ENC_KEY": s.b64url_encode(KEY)})
    assert st.per_call_tokens and st.mcp_enc_key == KEY
    missing = st.missing()
    assert {P + "LEDGER_URL", P + "MCP_STATIC_TOKEN", P + "TELNYX_PUBLIC_KEY", P + "KV_NAMESPACE_ID"} <= set(missing)
    assert P + "MCP_ENC_KEY" not in missing
    with pytest.raises(ValueError):
        Settings.from_env({P + "MCP_AUTH_MODE": "none"})
    assert P + "MCP_ENC_KEY(32 bytes)" in Settings.from_env({P + "MCP_ENC_KEY": s.b64url_encode(b"short")}).missing()


def test_settings_ignore_unprefixed_names_from_other_projects():
    """P11: org-scoped secrets of another build (generic names) must never be picked up."""
    st = Settings.from_env({"MCP_STATIC_TOKEN": "x" * 40, "LEDGER_HMAC_KEY": "other", "LEDGER_URL": "https://other",
                            "TELNYX_API_KEY": "binding-key"})
    assert st.mcp_static_token == "" and st.ledger_hmac_key == b"" and st.ledger_url == ""
    assert st.telnyx_api_key == "binding-key"   # injected by the [telnyx] binding, intentionally unprefixed
    assert "STAYMATE_CC_MCP_STATIC_TOKEN" in st.missing()


def test_short_static_token_is_reported():
    st = Settings.from_env({"STAYMATE_CC_MCP_STATIC_TOKEN": "short", "STAYMATE_CC_DV_SIGNATURE_MODE": "off"})
    assert "STAYMATE_CC_MCP_STATIC_TOKEN(>=32 chars)" in st.missing()


@pytest.mark.parametrize(("env", "expected"), [
    ({}, "https://api.telnyx.com/v2/storage/kvs"),                                            # no binding proxy
    ({"TELNYX_API_BASE_URL": "http://localhost:8787/v2"}, "http://localhost:8787/v2/storage/kvs"),
    ({"TELNYX_API_BASE_URL": "http://localhost:8787/v2/"}, "http://localhost:8787/v2/storage/kvs"),
    ({"TELNYX_API_BASE_URL": "http://localhost:8787"}, "http://localhost:8787/v2/storage/kvs"),   # /v2 added
    ({"TELNYX_API_BASE_URL": "  "}, "https://api.telnyx.com/v2/storage/kvs"),
    ({"TELNYX_API_BASE_URL": "http://localhost:8787/v2", "STAYMATE_CC_KV_BASE_URL": "https://kv.example.test/kvs"},
     "https://kv.example.test/kvs"),                                                         # explicit override wins
])
def test_kv_base_url_uses_binding_proxy(env, expected):
    """Live 2026-12-15: the injected key gets 401 at api.telnyx.com; the binding's TELNYX_API_BASE_URL
    (localhost proxy) must be used for KV REST (DEBUGLOG #22)."""
    assert Settings.from_env(env).kv_base_url == expected


def test_kv_requests_go_to_binding_proxy_with_injected_key():
    import asyncio
    import httpx
    from function.staymate.kv import TelnyxKV

    st = Settings.from_env({"TELNYX_API_BASE_URL": "http://localhost:8787/v2", "TELNYX_API_KEY": "injected"})
    seen = []

    def handler(r: httpx.Request) -> httpx.Response:
        seen.append(r)
        return httpx.Response(404)

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            return await TelnyxKV(c, st.kv_base_url, "ns-1", st.telnyx_api_key).get_json("config/flags")

    assert asyncio.run(go()) is None
    assert str(seen[0].url) == "http://localhost:8787/v2/storage/kvs/ns-1/keys/config%2Fflags"
    assert seen[0].headers["authorization"] == "Bearer injected"


def test_kv_timeout_covers_measured_binding_proxy_latency():
    """Live 2026-12-15: KV via the binding proxy took 953–1145 ms; 1.5 s timed out once (DEBUGLOG #24)."""
    st = Settings.from_env({})
    assert st.kv_timeout_s >= 3.0
    # D-028: the whole-webhook deadline (3500 ms) stays inside the assistant's 4000 ms webhook timeout with margin.
    assert st.dv_deadline_ms == 3500
    assert st.dv_deadline_ms <= 4000 - 300
    assert Settings.from_env({"STAYMATE_CC_DV_DEADLINE_MS": "1800"}).dv_deadline_ms == 1800
