from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from function.staymate import obs
from function.staymate.catalog import HOTEL_TZ
from function.staymate.config import Settings
from function.staymate.security import b64url_encode

ENC_KEY = b"e" * 32
# Synthetic bearer for the test suites. Long (>= 32 chars) because /ready's config check enforces a
# production-strength token; it is a known placeholder value, never a real credential. Tests reference
# it via this constant and f-strings, so no full "Bearer <token>" literal appears in the repo.
STATIC_TOKEN = "unit-test-static-token-0123456789"


def today_ist():
    return datetime.now(timezone.utc).astimezone(HOTEL_TZ).date()


def iso_in(days: int) -> str:
    return (today_ist() + timedelta(days=days)).isoformat()


def make_settings(**over: Any) -> Settings:
    base = dict(
        telnyx_api_key="test-api-key", kv_namespace_id="ns", ledger_url="http://ledger.test",
        ledger_hmac_key=b"bridge-key", code_derivation_key=b"code-key", caller_hash_key=b"caller-key",
        mcp_static_token=STATIC_TOKEN, mcp_token_key=b"token-key", mcp_enc_key=ENC_KEY,
        telnyx_public_key="", mcp_auth_mode="static", dv_signature_mode="off", front_desk_number="+91 80 0000 0000",
    )
    base.update(over)
    return Settings(**base)


@pytest.fixture
def settings() -> Settings:
    return make_settings()


@pytest.fixture
def logs():
    """Capture structured log lines as dicts."""
    lines: list[dict[str, Any]] = []
    obs.set_sink(lambda line: lines.append(json.loads(line)))
    yield lines
    obs.set_sink(lambda line: print(line))


def assert_no_secrets(text: str, *secrets: str) -> None:
    for s in secrets:
        if s:
            assert s not in text, f"secret-like value leaked: {s[:4]}…"


def static_headers() -> dict[str, str]:
    return {"authorization": f"Bearer {STATIC_TOKEN}", "accept": "application/json, text/event-stream",
            "content-type": "application/json"}


ENC_KEY_B64 = b64url_encode(ENC_KEY)


def phase2(args: dict[str, Any], session_ref: str | None = None, key: bytes = b"code-key",
           age_s: float = 10.0) -> dict[str, Any]:
    """Second-phase arguments for create_booking/cancel_booking: `args` plus a confirmation token minted
    `age_s` seconds ago for exactly these parameters, as phase one would have issued it."""
    import time
    from function.staymate.security import mint_confirmation
    from function.staymate.speech import normalize_code, normalize_reference
    if "quote_id" in args:
        op, params = "book", {"quote_id": args["quote_id"], "guest_name": " ".join(str(args["guest_name"]).split())}
    else:
        op, params = "cancel", {"reference": normalize_reference(args["reference"]),
                                "verification_code": normalize_code(args["verification_code"])}
    return {**args, "confirmation_token": mint_confirmation(key, op, params, session_ref, time.time() - age_s)}

