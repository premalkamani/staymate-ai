"""Security primitives: hashing, identifiers, bridge signing, per-call tokens, webhook signatures.

Nothing in this module logs. Callers must never log raw phone numbers, codes, tokens or keys.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import time

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

_E164 = re.compile(r"^\+[1-9]\d{6,14}$")


# ---------------------------------------------------------------- encoding / hashing

def b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def b64url_decode(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad)


def hmac_sha256(key: bytes, msg: bytes) -> bytes:
    return hmac.new(key, msg, hashlib.sha256).digest()


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def ct_equal(a: str | bytes, b: str | bytes) -> bool:
    if isinstance(a, str):
        a = a.encode()
    if isinstance(b, str):
        b = b.encode()
    return hmac.compare_digest(a, b)


# ---------------------------------------------------------------- identifiers

def normalize_phone(raw: object) -> str | None:
    """Return an E.164 number or None. Accepts spaces, dashes, dots and parentheses."""
    if not isinstance(raw, str):
        return None
    cleaned = re.sub(r"[\s\-().]", "", raw)
    if cleaned.startswith("00"):
        cleaned = "+" + cleaned[2:]
    return cleaned if _E164.match(cleaned) else None


def caller_hash(key: bytes, phone_e164: str) -> str:
    """Keyed hash of a phone number: stable per caller, useless without the key."""
    return hmac_sha256(key, b"caller|" + phone_e164.encode()).hex()[:32]


def call_ref(call_control_id: str) -> str:
    """KV-safe reference for a call (call_control_id can contain ':')."""
    return sha256_hex(b"call|" + call_control_id.encode())[:32]


def new_trace_id() -> str:
    return "t-" + secrets.token_hex(8)


VERIFICATION_CODE_DIGITS = 4     # D-028: demo usability; legacy bookings keep their six-digit codes


def derive_verification_code(key: bytes, quote_id: str) -> str:
    """Four-digit code bound to a quote (D-028). Deterministic so a lost response can be recovered by retrying
    with the same quote, without the ledger storing the plaintext (it keeps only a peppered HMAC)."""
    digest = hmac_sha256(key, b"vc1|" + quote_id.encode())
    return f"{int.from_bytes(digest[:8], 'big') % 10 ** VERIFICATION_CODE_DIGITS:0{VERIFICATION_CODE_DIGITS}d}"


# ---------------------------------------------------------------- two-phase confirmation tokens (D-026)

CONFIRM_PREFIX = "c1"


class ConfirmationError(ValueError):
    """`reason`: malformed | mismatch | expired | too_soon."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _confirm_key(master: bytes) -> bytes:
    # Domain-separated subkey of CODE_DERIVATION_KEY: no new secret to manage; the token key reveals nothing
    # about the code key and cannot derive verification codes.
    return hmac_sha256(master, b"staymate/confirm-token/v1")


def _confirm_mac(key: bytes, op: str, issued_ms: int, session: str | None, fields: tuple[str, ...]) -> str:
    msg = "|".join([CONFIRM_PREFIX, op, str(issued_ms), session or "", *fields]).encode()
    return b64url_encode(hmac_sha256(_confirm_key(key), msg)[:16])


def confirm_fields(op: str, params: dict[str, str]) -> tuple[str, ...]:
    """The exact parameters a token is bound to (normalized as the tools validate them)."""
    if op == "book":
        return (params["quote_id"], " ".join(params["guest_name"].split()).casefold())
    if op == "cancel":
        return (params["reference"], params["verification_code"])
    raise ValueError(op)


def mint_confirmation(key: bytes, op: str, params: dict[str, str], session: str | None, now_s: float) -> str:
    issued_ms = int(now_s * 1000)
    mac = _confirm_mac(key, op, issued_ms, session, confirm_fields(op, params))
    return f"{CONFIRM_PREFIX}.{issued_ms:x}.{mac}"


def verify_confirmation(keys: list[bytes], token: str, op: str, params: dict[str, str], session: str | None,
                        now_s: float, min_age_s: float, ttl_s: float) -> int:
    """Raises ConfirmationError unless `token` was minted by phase one for exactly this operation, these
    parameters and this session, at least `min_age_s` and at most `ttl_s` ago. `keys`: current key first,
    then the previous one during a code-key rotation. Returns the token's signed issue time (ms), which the
    ledger compares with its decline watermark (D-028). A decline passes min_age_s=0."""
    parts = token.strip().split(".") if isinstance(token, str) else []
    if len(parts) != 3 or parts[0] != CONFIRM_PREFIX or not re.fullmatch(r"[0-9a-f]{1,13}", parts[1]):
        raise ConfirmationError("malformed")
    issued_ms = int(parts[1], 16)
    fields = confirm_fields(op, params)
    if not any(k and ct_equal(_confirm_mac(k, op, issued_ms, session, fields), parts[2]) for k in keys):
        raise ConfirmationError("mismatch")
    age = now_s - issued_ms / 1000
    if age > ttl_s or age < -5:
        raise ConfirmationError("expired")
    if age < min_age_s:
        raise ConfirmationError("too_soon")
    return issued_ms


# ---------------------------------------------------------------- ledger bridge signing

def bridge_signature(key: bytes, ts: int, method: str, path: str, body: bytes) -> str:
    msg = f"{ts}\n{method.upper()}\n{path}\n{sha256_hex(body)}".encode()
    return hmac_sha256(key, msg).hex()


def bridge_headers(key: bytes, method: str, path: str, body: bytes, trace_id: str,
                   now: float | None = None) -> dict[str, str]:
    ts = int(now if now is not None else time.time())
    return {
        "X-StayMate-Timestamp": str(ts),
        "X-StayMate-Signature": bridge_signature(key, ts, method, path, body),
        "X-Trace-Id": trace_id,
        "Content-Type": "application/json",
    }


# ---------------------------------------------------------------- per-call MCP token

TOKEN_PREFIX = "smt1"


class TokenError(ValueError):
    pass


def mint_call_token(key: bytes, claims: dict, now: float | None = None, ttl: int = 7200) -> str:
    """`smt1.<b64url(json)>.<b64url(hmac)>` — claims: cr (call ref), ch (caller hash or None),
    vf (verified bool), tid (trace id). Adds v and exp."""
    issued = int(now if now is not None else time.time())
    body = {"v": 1, **claims, "exp": issued + ttl}
    payload = b64url_encode(json.dumps(body, separators=(",", ":"), sort_keys=True).encode())
    signing_input = f"{TOKEN_PREFIX}.{payload}".encode()
    return f"{TOKEN_PREFIX}.{payload}.{b64url_encode(hmac_sha256(key, signing_input))}"


def verify_call_token(key: bytes, token: str, now: float | None = None) -> dict:
    parts = token.split(".")
    if len(parts) != 3 or parts[0] != TOKEN_PREFIX:
        raise TokenError("malformed")
    signing_input = f"{parts[0]}.{parts[1]}".encode()
    try:
        sig = b64url_decode(parts[2])
    except ValueError:
        raise TokenError("malformed") from None
    if not hmac.compare_digest(sig, hmac_sha256(key, signing_input)):
        raise TokenError("bad_signature")
    try:
        claims = json.loads(b64url_decode(parts[1]))
    except ValueError:
        raise TokenError("malformed") from None
    if not isinstance(claims, dict) or claims.get("v") != 1:
        raise TokenError("bad_version")
    current = int(now if now is not None else time.time())
    exp = claims.get("exp")
    if not isinstance(exp, int) or exp <= current:
        raise TokenError("expired")
    if not isinstance(claims.get("cr"), str):
        raise TokenError("malformed")
    return claims


def encrypt_for_telnyx(enc_key: bytes, plaintext: str) -> str:
    """Encrypted dynamic variable value: base64url(nonce(12) || AES-256-GCM ciphertext+tag), no AAD
    (format documented on Telnyx per-caller-credentials page)."""
    if len(enc_key) != 32:
        raise ValueError("encryption key must be 32 bytes")
    nonce = os.urandom(12)
    return b64url_encode(nonce + AESGCM(enc_key).encrypt(nonce, plaintext.encode(), None))


def decrypt_from_telnyx(enc_key: bytes, value: str) -> str:
    raw = b64url_decode(value)
    return AESGCM(enc_key).decrypt(raw[:12], raw[12:], None).decode()


# ---------------------------------------------------------------- webhook signature

class SignatureError(ValueError):
    pass


def verify_telnyx_signature(public_key_b64: str, signature_b64: str | None, timestamp: str | None,
                            body: bytes, now: float | None = None, tolerance: int = 300) -> None:
    """Ed25519 over `timestamp|body` (Telnyx webhook scheme). Raises SignatureError."""
    if not signature_b64 or not timestamp:
        raise SignatureError("missing_headers")
    try:
        ts = int(timestamp)
    except ValueError:
        raise SignatureError("bad_timestamp") from None
    current = now if now is not None else time.time()
    if abs(current - ts) > tolerance:
        raise SignatureError("stale_timestamp")
    try:
        key = Ed25519PublicKey.from_public_bytes(base64.b64decode(public_key_b64))
        key.verify(base64.b64decode(signature_b64), f"{timestamp}|".encode() + body)
    except (InvalidSignature, ValueError):
        raise SignatureError("bad_signature") from None
