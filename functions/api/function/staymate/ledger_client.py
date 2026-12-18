"""HMAC-signed HTTP client for the staymate-ledger bridge (SPEC §5)."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx

from .obs import Timer, log
from .security import bridge_headers


class LedgerUnavailable(RuntimeError):
    """Network failure, timeout, non-200 HTTP status or unparseable body.

    `ambiguous`: the request may have reached the ledger and committed (read timeout, dropped connection,
    gateway 5xx, unreadable 200). A write that failed ambiguously must be reconciled, never reported as
    "not done" (SPEC §6.5). `retryable`: repeating the same request can help (false for auth/config errors).
    """

    def __init__(self, reason: str, ambiguous: bool = False, retryable: bool = True) -> None:
        super().__init__(reason)
        self.reason = reason
        self.ambiguous = ambiguous
        self.retryable = retryable


# Sent-or-not is known for these: the request never left (connect/pool) → definitely not applied.
_NOT_SENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout, httpx.UnsupportedProtocol)
# The bridge rejects these before calling the actor: auth, validation, size.
_DEFINITE_HTTP = {400, 401, 403, 404, 405, 413}
# 503 is definite only with the bridge's own pre-actor body (bridge.ts: service key not configured). Any other
# 503 may come from an upstream gateway after the actor committed, so it is ambiguous and retried/reconciled.
_BRIDGE_MISCONFIGURED = "misconfigured"


def _is_definite(http_status: int, body_status: str | None) -> bool:
    if http_status == 503:
        return body_status == _BRIDGE_MISCONFIGURED
    return http_status in _DEFINITE_HTTP


class LedgerClient:
    def __init__(self, client: httpx.AsyncClient, base_url: str, hmac_key: bytes, timeout_s: float = 4.0) -> None:
        self._client = client
        self._base = base_url.rstrip("/")
        self._key = hmac_key
        self._timeout = timeout_s

    async def call(self, method: str, path: str, body: dict[str, Any] | None, trace_id: str,
                   timeout_s: float | None = None) -> dict[str, Any]:
        raw = b"" if body is None else json.dumps(body, separators=(",", ":")).encode()
        headers = bridge_headers(self._key, method, path, raw, trace_id)
        t = Timer()
        limit = self._timeout if timeout_s is None else timeout_s
        try:
            # httpx timeouts apply per phase (connect, write, each read), so a slow trickle can outlast them many
            # times over (measured: 16 s with timeout=1). wait_for makes `limit` a total wall-clock bound, which
            # the MCP tool-timeout budget relies on. Cancellation closes the connection (no pool leak).
            r = await asyncio.wait_for(self._client.request(method, self._base + path, content=raw or None,
                                                            headers=headers, timeout=limit), timeout=limit)
        except asyncio.TimeoutError:
            # The request may have been sent and committed: ambiguous, like a read timeout.
            log("ledger_call", "error", route=path, outcome="transport_error", error_code="TotalTimeout",
                ambiguous=True, latency_ms=t.ms(), trace_id=trace_id)
            raise LedgerUnavailable("TotalTimeout", ambiguous=True) from None
        except httpx.HTTPError as e:
            ambiguous = not isinstance(e, _NOT_SENT)
            log("ledger_call", "error", route=path, outcome="transport_error", error_code=type(e).__name__,
                ambiguous=ambiguous, latency_ms=t.ms(), trace_id=trace_id)
            raise LedgerUnavailable(type(e).__name__, ambiguous=ambiguous) from None
        status = None
        try:
            payload = r.json()
            status = payload.get("status") if isinstance(payload, dict) else None
        except ValueError:
            payload = None
        log("ledger_call", "info" if r.status_code == 200 else "error", route=path, http_status=r.status_code,
            status=status, latency_ms=t.ms(), trace_id=trace_id)
        if r.status_code != 200 or not isinstance(payload, dict) or not isinstance(status, str):
            definite = _is_definite(r.status_code, status)
            raise LedgerUnavailable(f"http_{r.status_code}", ambiguous=not definite, retryable=not definite)
        return payload

    async def ping(self, trace_id: str) -> dict[str, Any]:
        return await self.call("GET", "/v1/ping", None, trace_id)

    async def quote(self, body: dict[str, Any], trace_id: str, timeout_s: float | None = None) -> dict[str, Any]:
        return await self.call("POST", "/v1/quote", body, trace_id, timeout_s)

    async def preview_quote(self, body: dict[str, Any], trace_id: str) -> dict[str, Any]:
        """Read-only quote details for the booking read-back (D-026)."""
        return await self.call("POST", "/v1/quote/preview", body, trace_id)

    async def book(self, body: dict[str, Any], trace_id: str, timeout_s: float | None = None) -> dict[str, Any]:
        return await self.call("POST", "/v1/book", body, trace_id, timeout_s)

    async def lookup(self, body: dict[str, Any], trace_id: str) -> dict[str, Any]:
        return await self.call("POST", "/v1/lookup", body, trace_id)

    async def cancel(self, body: dict[str, Any], trace_id: str, timeout_s: float | None = None) -> dict[str, Any]:
        return await self.call("POST", "/v1/cancel", body, trace_id, timeout_s)

    async def decline(self, body: dict[str, Any], trace_id: str, timeout_s: float | None = None) -> dict[str, Any]:
        """Revoke a declined confirmation token (D-028): raises the target's watermark; idempotent."""
        return await self.call("POST", "/v1/decline", body, trace_id, timeout_s)
