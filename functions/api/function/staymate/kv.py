"""Telnyx KV over REST (the `env` binding is TypeScript-only; docs/VALIDATION.md V5).

Endpoints: GET/PUT/DELETE {base}/{namespace_id}/keys/{key}, optional `?ttl_secs=` on PUT,
`Authorization: Bearer $TELNYX_API_KEY`. Values are stored as raw bytes; we store JSON.
Key encoding: keys contain `/` (D-004); they are percent-encoded as one path segment.
Whether the API expects `/` encoded or literal is pending platform validation (SPEC §13 P2).
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, Protocol
from urllib.parse import quote

import httpx

from .obs import Timer, log


class KVError(RuntimeError):
    """Transport failure, timeout or unexpected status. Never contains credentials.

    `reason` is a short, non-secret code for /ready and logs: `http_<status>`, `transport_<ExceptionName>` or
    `not_json`."""

    def __init__(self, message: str, reason: str = "error") -> None:
        super().__init__(message)
        self.reason = reason


class KV(Protocol):
    async def get_json(self, key: str, timeout_s: float | None = None) -> Any | None: ...
    async def put_json(self, key: str, value: Any, ttl_secs: int | None = None) -> None: ...


class TelnyxKV:
    def __init__(self, client: httpx.AsyncClient, base_url: str, namespace_id: str, api_key: str,
                 timeout_s: float = 1.5) -> None:
        self._client = client
        self._base = f"{base_url.rstrip('/')}/{namespace_id}/keys/"
        self._headers = {"Authorization": f"Bearer {api_key}"}
        self._timeout = timeout_s

    def _url(self, key: str) -> str:
        return self._base + quote(key, safe="")

    async def get_json(self, key: str, timeout_s: float | None = None) -> Any | None:
        """`timeout_s` overrides the client's total bound for this call (flag reads with a retry budget)."""
        t = Timer()
        limit = self._timeout if timeout_s is None else timeout_s
        try:
            r = await asyncio.wait_for(self._client.get(self._url(key), headers=self._headers,
                                                        timeout=limit), timeout=limit)
        except asyncio.TimeoutError:          # total bound (httpx timeouts are per phase; ledger_client.py)
            log("kv_call", "warn", op="get", kv_prefix=key.split("/")[0], outcome="transport_error",
                error_code="TotalTimeout", latency_ms=t.ms())
            raise KVError("KV get failed: TotalTimeout", "transport_TotalTimeout") from None
        except httpx.HTTPError as e:
            log("kv_call", "warn", op="get", kv_prefix=key.split("/")[0], outcome="transport_error",
                error_code=type(e).__name__, latency_ms=t.ms())
            raise KVError(f"KV get failed: {type(e).__name__}", f"transport_{type(e).__name__}") from None
        log("kv_call", op="get", kv_prefix=key.split("/")[0], http_status=r.status_code, latency_ms=t.ms())
        if r.status_code == 404:
            return None
        if r.status_code != 200:
            raise KVError(f"KV get returned HTTP {r.status_code}", f"http_{r.status_code}")
        try:
            return json.loads(r.content)
        except ValueError:
            raise KVError("KV value is not JSON", "not_json") from None

    async def put_json(self, key: str, value: Any, ttl_secs: int | None = None) -> None:
        t = Timer()
        params = {"ttl_secs": str(ttl_secs)} if ttl_secs else None
        body = json.dumps(value, separators=(",", ":")).encode()
        try:
            r = await asyncio.wait_for(self._client.put(self._url(key), headers=self._headers, params=params,
                                                        content=body, timeout=self._timeout),
                                       timeout=self._timeout)
        except asyncio.TimeoutError:
            log("kv_call", "warn", op="put", kv_prefix=key.split("/")[0], outcome="transport_error",
                error_code="TotalTimeout", latency_ms=t.ms())
            raise KVError("KV put failed: TotalTimeout", "transport_TotalTimeout") from None
        except httpx.HTTPError as e:
            log("kv_call", "warn", op="put", kv_prefix=key.split("/")[0], outcome="transport_error",
                error_code=type(e).__name__, latency_ms=t.ms())
            raise KVError(f"KV put failed: {type(e).__name__}", f"transport_{type(e).__name__}") from None
        log("kv_call", op="put", kv_prefix=key.split("/")[0], http_status=r.status_code, latency_ms=t.ms())
        if r.status_code not in (200, 201, 204):
            raise KVError(f"KV put returned HTTP {r.status_code}", f"http_{r.status_code}")


class MemoryKV:
    """In-process KV for local runs and tests. `fail` simulates an outage; `fail_next` fails only the next n
    reads (a transient outage); a read slower than its `timeout_s` fails like TelnyxKV's total timeout."""

    def __init__(self, data: dict[str, Any] | None = None) -> None:
        self.data: dict[str, Any] = dict(data or {})
        self.ttls: dict[str, int | None] = {}
        self.fail = False
        self.fail_next = 0
        self.delay_s = 0.0
        self.reads = 0

    async def get_json(self, key: str, timeout_s: float | None = None) -> Any | None:
        self.reads += 1
        if timeout_s is not None and self.delay_s > timeout_s:
            await asyncio.sleep(timeout_s)
            raise KVError("KV get failed: TotalTimeout", "transport_TotalTimeout")
        if self.fail_next > 0:
            self.fail_next -= 1
            await asyncio.sleep(self.delay_s)
            raise KVError("simulated transient KV failure", "transport_ReadTimeout")
        await self._maybe_fail()
        return json.loads(json.dumps(self.data[key])) if key in self.data else None

    async def put_json(self, key: str, value: Any, ttl_secs: int | None = None) -> None:
        await self._maybe_fail()
        self.data[key] = json.loads(json.dumps(value))
        self.ttls[key] = ttl_secs

    async def _maybe_fail(self) -> None:
        if self.delay_s:
            await asyncio.sleep(self.delay_s)
        if self.fail:
            raise KVError("simulated KV outage", "simulated")
