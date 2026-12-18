"""Runtime settings from environment variables (Edge secrets are injected as env vars).

Edge secrets are org-scoped and injected into every function of the organization (SPEC §13 P11), so a
second StayMate build in the same org using generic names (`LEDGER_HMAC_KEY`, …) would overwrite ours.
Every project setting therefore uses the `STAYMATE_CC_` prefix (D-017). There is deliberately no fallback
to unprefixed names: silently picking up another project's secret is the failure this prevents.
`TELNYX_API_KEY` is the exception: it is injected by the function's `[telnyx]` binding, not a secret we set.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Mapping

from .security import b64url_decode

ENV_PREFIX = "STAYMATE_CC_"
AUTH_MODES = ("static", "per_call", "both")
SIGNATURE_MODES = ("enforce", "off")



def kv_base_from_binding(api_base_url: str) -> str | None:
    """KV REST base behind the `[telnyx]` binding's local API proxy.

    Live 2026-12-15 (docs/DEBUGLOG.md #22): inside the function, the injected TELNYX_API_KEY gets 401 from
    https://api.telnyx.com but the binding is valid; the platform also injects TELNYX_API_BASE_URL (host
    `localhost`), the "base-URL proxy" the KV quick-start mentions. Whether that URL ends in /v2 is not documented,
    so both forms are accepted."""
    base = api_base_url.strip().rstrip("/")
    if not base:
        return None
    return base + ("/storage/kvs" if base.endswith("/v2") else "/v2/storage/kvs")

@dataclass(frozen=True)
class Settings:
    telnyx_api_key: str = ""
    kv_namespace_id: str = ""
    kv_base_url: str = "https://api.telnyx.com/v2/storage/kvs"
    ledger_url: str = ""
    ledger_hmac_key: bytes = b""
    code_derivation_key: bytes = b""
    code_derivation_key_previous: bytes = b""   # set only while rotating CODE_DERIVATION_KEY (SPEC §4)
    caller_hash_key: bytes = b""
    mcp_static_token: str = ""
    mcp_token_key: bytes = b""
    mcp_enc_key: bytes = b""
    telnyx_public_key: str = ""
    mcp_auth_mode: str = "static"
    dv_signature_mode: str = "enforce"
    front_desk_number: str = "the front desk"
    # Whole-webhook deadline; must stay below the assistant's dynamic_variables_webhook_timeout_ms (4000 ms) with
    # margin for the network. Set per deployment as STAYMATE_CC_DV_DEADLINE_MS (deploy.py uploads it).
    dv_deadline_ms: int = 3500
    ledger_timeout_s: float = 4.0
    # Quotes are read-mostly and safe to repeat (a quote stores an offer, it holds no inventory). A cold ledger
    # took ~14 s to answer the first quote live (DEBUGLOG #27); 8 s covers a warmed or partly warm start.
    quote_timeout_s: float = 8.0
    # The assistant's MCP tool timeout (Portal, 15000 ms). Every tool's worst case stays below it (tests).
    mcp_tool_timeout_s: float = 15.0
    # Two-phase confirmation (D-026, D-028): token lifetime and the minimum age before phase two may use it. The
    # read-back the caller must hear between phase one and phase two takes ~10 s to speak, so a phase two sooner
    # than this cannot follow a complete read-back: it is answered with "read it back again" (never a booking).
    # A safeguard, not proof of consent. A decline does not wait for it. Env: STAYMATE_CC_CONFIRM_*.
    confirm_min_age_s: float = 6.0
    confirm_book_ttl_s: float = 180.0          # the ledger also re-checks quote expiry (10 min) at booking
    confirm_cancel_ttl_s: float = 180.0
    decline_timeout_s: float = 3.0             # revoking a declined token at the ledger
    write_attempt_timeout_s: float = 3.0       # book/cancel: per attempt
    write_budget_s: float = 8.0                # book/cancel: all attempts together (SPEC §6.5)
    write_attempts: int = 3
    # KV REST via the [telnyx] binding proxy measured 953–1145 ms per call live (2026-12-15), one call > 1.5 s
    # (ReadTimeout). Tools and /ready allow 3 s; the webhook stays bounded by dv_deadline_ms (DEBUGLOG #24).
    kv_timeout_s: float = 3.0
    # Booking-flag reads in tools (not /dv): up to 2 attempts of ≤ 2.5 s within 5 s, retrying only transport errors,
    # timeouts, 429 and 5xx. Live 2026-12-18: one flag read hit the 3 s total timeout and a confirmed caller was told
    # booking was off (DEBUGLOG #32). Worst case phase two: 5 s flag + 8 s writes < 15 s MCP tool timeout - 1 s.
    flag_attempts: int = 2
    flag_attempt_timeout_s: float = 2.5
    flag_budget_s: float = 5.0
    flags_cache_s: float = 30.0
    info_cache_s: float = 300.0
    service_name: str = "staymate-api"

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "Settings":
        e = os.environ if env is None else env

        def get(name: str, default: str = "") -> str:
            return e.get(ENV_PREFIX + name, default)

        def key(name: str) -> bytes:
            return get(name).encode()

        enc_raw = get("MCP_ENC_KEY")
        mode = get("MCP_AUTH_MODE", "static")
        sig_mode = get("DV_SIGNATURE_MODE", "enforce")
        if mode not in AUTH_MODES:
            raise ValueError(f"{ENV_PREFIX}MCP_AUTH_MODE must be one of {AUTH_MODES}")
        if sig_mode not in SIGNATURE_MODES:
            raise ValueError(f"{ENV_PREFIX}DV_SIGNATURE_MODE must be one of {SIGNATURE_MODES}")
        return cls(
            telnyx_api_key=e.get("TELNYX_API_KEY", ""),
            kv_namespace_id=get("KV_NAMESPACE_ID"),
            kv_base_url=get("KV_BASE_URL") or kv_base_from_binding(e.get("TELNYX_API_BASE_URL", "")) or cls.kv_base_url,
            ledger_url=get("LEDGER_URL").rstrip("/"),
            ledger_hmac_key=key("LEDGER_HMAC_KEY"),
            code_derivation_key=key("CODE_DERIVATION_KEY"),
            code_derivation_key_previous=key("CODE_DERIVATION_KEY_PREVIOUS"),
            caller_hash_key=key("CALLER_HASH_KEY"),
            mcp_static_token=get("MCP_STATIC_TOKEN"),
            mcp_token_key=key("MCP_TOKEN_KEY"),
            mcp_enc_key=b64url_decode(enc_raw) if enc_raw else b"",
            telnyx_public_key=get("TELNYX_PUBLIC_KEY"),
            mcp_auth_mode=mode,
            dv_signature_mode=sig_mode,
            front_desk_number=get("FRONT_DESK_NUMBER", cls.front_desk_number),
            dv_deadline_ms=int(get("DV_DEADLINE_MS", str(cls.dv_deadline_ms))),
            confirm_min_age_s=float(get("CONFIRM_MIN_AGE_S", str(cls.confirm_min_age_s))),
            confirm_book_ttl_s=float(get("CONFIRM_BOOK_TTL_S", str(cls.confirm_book_ttl_s))),
            confirm_cancel_ttl_s=float(get("CONFIRM_CANCEL_TTL_S", str(cls.confirm_cancel_ttl_s))),
        )

    def missing(self, kv_rest: bool = True) -> list[str]:
        """Names of required settings that are empty (reported by /ready, never their values).
        `kv_rest=False` only when a KV backend was injected explicitly (tests, local stack)."""
        required: dict[str, object] = {
            "LEDGER_URL": self.ledger_url,
            "LEDGER_HMAC_KEY": self.ledger_hmac_key,
            "CODE_DERIVATION_KEY": self.code_derivation_key,
            "CALLER_HASH_KEY": self.caller_hash_key,
        }
        if kv_rest:
            required["KV_NAMESPACE_ID"] = self.kv_namespace_id
        if self.mcp_auth_mode in ("static", "both"):
            required["MCP_STATIC_TOKEN"] = self.mcp_static_token
        if self.mcp_auth_mode in ("per_call", "both"):
            required["MCP_TOKEN_KEY"] = self.mcp_token_key
            required["MCP_ENC_KEY"] = self.mcp_enc_key
        if self.dv_signature_mode == "enforce":
            required["TELNYX_PUBLIC_KEY"] = self.telnyx_public_key
        missing = [ENV_PREFIX + k for k, v in required.items() if not v]
        if kv_rest and not self.telnyx_api_key:
            missing.append("TELNYX_API_KEY([telnyx] binding)")
        if self.mcp_enc_key and len(self.mcp_enc_key) != 32:
            missing.append(ENV_PREFIX + "MCP_ENC_KEY(32 bytes)")
        if self.mcp_static_token and len(self.mcp_static_token) < 32:
            missing.append(ENV_PREFIX + "MCP_STATIC_TOKEN(>=32 chars)")
        return missing

    @property
    def per_call_tokens(self) -> bool:
        return self.mcp_auth_mode in ("per_call", "both")
