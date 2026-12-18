"""MCP request authentication.

static   — `Authorization: Bearer <MCP_STATIC_TOKEN>` identifies the integration only.
per_call — `Authorization: Bearer smt1.…` minted by /dv (delivered by Telnyx after decrypting the
           encrypted dynamic variable). Gives a trusted call reference and, for STIR/SHAKEN-verified
           callers, a trusted caller hash. Not used by the static deployment; kept for the future
           per-call mode.
Caller identity is never taken from tool arguments.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping

from .config import Settings
from .security import TOKEN_PREFIX, TokenError, ct_equal, new_trace_id, verify_call_token


@dataclass(frozen=True)
class AuthContext:
    mode: str                    # "static" | "per_call"
    trace_id: str
    session_ref: str | None      # binds quotes to a call (per_call only)
    caller_ref: str | None       # attempt-limit key (per_call only)
    call_ref: str | None = None
    caller_hash: str | None = None
    verified: bool = False


def _bearer(headers: Mapping[str, str]) -> str | None:
    value = headers.get("authorization", "")
    scheme, _, token = value.partition(" ")
    return token.strip() if scheme.lower() == "bearer" and token.strip() else None


def authenticate(headers: Mapping[str, str], settings: Settings, now: float | None = None) -> tuple[AuthContext | None, str]:
    """Returns (context, reason). `headers` must have lower-case names."""
    token = _bearer(headers)
    if token is None:
        return None, "missing_bearer"
    if token.startswith(TOKEN_PREFIX + "."):
        if not settings.per_call_tokens or not settings.mcp_token_key:
            return None, "per_call_disabled"
        try:
            claims = verify_call_token(settings.mcp_token_key, token, now=now)
        except TokenError as e:
            return None, f"token_{e}"
        call_ref = claims["cr"]
        verified = claims.get("vf") is True
        caller_hash = claims.get("ch") if verified and isinstance(claims.get("ch"), str) else None
        trace = claims.get("tid") if isinstance(claims.get("tid"), str) else new_trace_id()
        return AuthContext(
            mode="per_call", trace_id=trace, session_ref=f"call:{call_ref}",
            caller_ref=f"caller:{caller_hash}" if caller_hash else f"call:{call_ref}",
            call_ref=call_ref, caller_hash=caller_hash, verified=verified,
        ), "ok"
    if settings.mcp_auth_mode in ("static", "both") and settings.mcp_static_token \
            and ct_equal(token, settings.mcp_static_token):
        return AuthContext(mode="static", trace_id=new_trace_id(), session_ref=None, caller_ref=None), "ok"
    return None, "bad_bearer"
