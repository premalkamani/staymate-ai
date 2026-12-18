"""ASGI application for staymate-api: routes /health, /ready, /dv and /mcp.

The Edge runtime calls `handle(scope, receive, send)` per request and does not document ASGI
lifespan events (VALIDATION V2/V4). FastMCP's session manager needs its lifespan running, so the
router starts it lazily on the first /mcp request (and restarts it if the event loop changed).
Platform behavior of this bridge is pending probe P1.
"""

from __future__ import annotations

import asyncio
import json
import os
from typing import Any, Awaitable, Callable
from urllib.parse import urlsplit

import httpx

from .auth import authenticate
from .config import Settings
from .flags import FlagReader, HotelInfoReader
from .kv import KV, KVError, MemoryKV, TelnyxKV
from .ledger_client import LedgerClient, LedgerUnavailable
from .mcp_server import AUTH_STATE_KEY, build_mcp
from .obs import Timer, log
from .security import new_trace_id
from .service import StayMateService
from .webhook import handle_dynamic_variables

Scope = dict[str, Any]
Receive = Callable[[], Awaitable[dict[str, Any]]]
Send = Callable[[dict[str, Any]], Awaitable[None]]

MAX_BODY = 64 * 1024


async def _read_body(receive: Receive, limit: int = MAX_BODY) -> bytes | None:
    chunks, size = [], 0
    while True:
        msg = await receive()
        if msg["type"] == "http.disconnect":
            return None
        chunk = msg.get("body", b"")
        size += len(chunk)
        if size > limit:
            return None
        chunks.append(chunk)
        if not msg.get("more_body"):
            return b"".join(chunks)


async def _json(send: Send, status: int, body: dict[str, Any], headers: list[tuple[bytes, bytes]] | None = None) -> None:
    raw = json.dumps(body, separators=(",", ":")).encode()
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(raw)).encode()),
                            *(headers or [])]})
    await send({"type": "http.response.body", "body": raw})


def _replay_receive(body: bytes) -> Receive:
    sent = False

    async def receive() -> dict[str, Any]:
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        await asyncio.Event().wait()  # block like a client that keeps the connection open
        return {"type": "http.disconnect"}

    return receive



def _url_shape(url: str) -> str:
    """scheme://host[:port]/path without query or credentials, for private logs."""
    u = urlsplit(url)
    return f"{u.scheme}://{u.hostname}{':' + str(u.port) if u.port else ''}{u.path}"

class App:
    def __init__(self, settings: Settings | None = None, kv: KV | None = None,
                 ledger: LedgerClient | None = None, http: httpx.AsyncClient | None = None) -> None:
        self._settings = settings
        self._kv = kv
        self._kv_injected = kv is not None
        self._ledger = ledger
        self._http = http
        self._built = False
        self._mcp_app: Any = None
        self._lifespan: tuple[asyncio.AbstractEventLoop, asyncio.Task, asyncio.Queue] | None = None
        self._lifespan_lock: tuple[asyncio.AbstractEventLoop, asyncio.Lock] | None = None

    # ------------------------------------------------------------ wiring

    def _build(self) -> None:
        if self._built:
            return
        s = self._settings = self._settings or Settings.from_env()
        self._http = self._http or httpx.AsyncClient()
        if self._kv is None:
            self._kv = (TelnyxKV(self._http, s.kv_base_url, s.kv_namespace_id, s.telnyx_api_key, s.kv_timeout_s)
                        if s.kv_namespace_id and s.telnyx_api_key else MemoryKV())
        self._ledger = self._ledger or LedgerClient(self._http, s.ledger_url or "http://ledger.invalid",
                                                    s.ledger_hmac_key, s.ledger_timeout_s)
        self.flags = FlagReader(self._kv, s.flags_cache_s, attempts=s.flag_attempts,
                                attempt_timeout_s=s.flag_attempt_timeout_s, budget_s=s.flag_budget_s)
        self.info = HotelInfoReader(self._kv, s.info_cache_s)
        self.service = StayMateService(s, self._ledger, self.flags, self.info)
        self.mcp = build_mcp(lambda: self.service)
        self._mcp_app = self.mcp.http_app(path="/mcp", transport="http", stateless_http=True, json_response=True,
                                          host_origin_protection=False)
        self._built = True

    @property
    def settings(self) -> Settings:
        self._build()
        assert self._settings is not None
        return self._settings

    # ------------------------------------------------------------ FastMCP lifespan bridge

    async def _ensure_mcp_lifespan(self) -> None:
        loop = asyncio.get_running_loop()
        if self._lifespan and self._lifespan[0] is loop and not self._lifespan[1].done():
            return
        if self._lifespan_lock is None or self._lifespan_lock[0] is not loop:
            self._lifespan_lock = (loop, asyncio.Lock())
        async with self._lifespan_lock[1]:
            if self._lifespan and self._lifespan[0] is loop and not self._lifespan[1].done():
                return
            queue: asyncio.Queue = asyncio.Queue()
            started = loop.create_future()

            async def receive() -> dict[str, Any]:
                return await queue.get()

            async def send(msg: dict[str, Any]) -> None:
                if msg["type"] == "lifespan.startup.complete" and not started.done():
                    started.set_result(True)
                elif msg["type"] == "lifespan.startup.failed" and not started.done():
                    started.set_exception(RuntimeError(msg.get("message", "lifespan startup failed")))

            await queue.put({"type": "lifespan.startup"})
            task = loop.create_task(self._mcp_app({"type": "lifespan", "asgi": {"version": "3.0"}, "state": {}},
                                                  receive, send))
            await asyncio.wait_for(started, timeout=10)
            self._lifespan = (loop, task, queue)
            log("mcp_lifespan_started")

    async def shutdown(self) -> None:
        if self._lifespan:
            _, task, queue = self._lifespan
            await queue.put({"type": "lifespan.shutdown"})
            try:
                await asyncio.wait_for(task, timeout=5)
            except (asyncio.TimeoutError, Exception):
                task.cancel()
            self._lifespan = None
        if self._http is not None:
            await self._http.aclose()

    # ------------------------------------------------------------ ASGI entry

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":  # local servers only; the Edge runtime does not send these
            while True:
                msg = await receive()
                if msg["type"] == "lifespan.startup":
                    await send({"type": "lifespan.startup.complete"})
                elif msg["type"] == "lifespan.shutdown":
                    await self.shutdown()
                    await send({"type": "lifespan.shutdown.complete"})
                    return
        if scope["type"] != "http":
            return
        self._build()
        path, method = scope.get("path", ""), scope.get("method", "GET")
        if path == "/health" and method == "GET":
            return await _json(send, 200, {"status": "ok", "service": "staymate-api"})
        if path == "/ready" and method == "GET":
            return await self._ready(send)
        if path == "/dv":
            return await self._dv(scope, receive, send)
        if path == "/mcp" or path.startswith("/mcp/"):
            return await self._mcp(scope, receive, send)
        return await _json(send, 404, {"error": "not_found"})

    async def _dv(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("method") != "POST":
            return await _json(send, 405, {"error": "method_not_allowed"})
        body = await _read_body(receive)
        if body is None:
            return await _json(send, 413, {"error": "payload_too_large"})
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
        warm = self._ledger.ping if self.settings.ledger_url else None    # D-027: bounded by the dv work
        status, payload = await handle_dynamic_variables(body, headers, self.settings, self._kv, self.flags,  # type: ignore[arg-type]
                                                         warm=warm)  # type: ignore[union-attr]
        await _json(send, status, payload)

    async def _mcp(self, scope: Scope, receive: Receive, send: Send) -> None:
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
        auth, reason = authenticate(headers, self.settings)
        if auth is None:
            log("mcp_rejected", "warn", route="/mcp", error_code=reason)
            return await _json(send, 401, {"error": "unauthorized"}, [(b"www-authenticate", b"Bearer")])
        body = await _read_body(receive)
        if body is None:
            return await _json(send, 413, {"error": "payload_too_large"})
        scope = dict(scope)
        scope["state"] = {**(scope.get("state") or {}), AUTH_STATE_KEY: auth}
        try:
            await self._ensure_mcp_lifespan()
        except Exception as e:
            log("mcp_lifespan_failed", "error", error_code=type(e).__name__, trace_id=auth.trace_id)
            return await _json(send, 503, {"error": "mcp_unavailable"})
        await self._mcp_app(scope, _replay_receive(body), send)

    async def _ready(self, send: Send) -> None:
        trace_id = new_trace_id()
        missing = self.settings.missing(kv_rest=not self._kv_injected)

        async def kv_check() -> dict[str, Any]:
            t = Timer()
            try:
                await self._kv.get_json("config/flags")  # type: ignore[union-attr]
                return {"ok": True, "ms": t.ms()}
            except KVError as e:
                return {"ok": False, "ms": t.ms(), "reason": e.reason}

        async def ledger_check() -> dict[str, Any]:
            t = Timer()
            try:
                res = await self._ledger.ping(trace_id)  # type: ignore[union-attr]
                return {"ok": res.get("status") == "ok", "ms": t.ms()}
            except LedgerUnavailable as e:
                return {"ok": False, "ms": t.ms(), "reason": e.reason}

        try:
            kv_r, ledger_r = await asyncio.wait_for(asyncio.gather(kv_check(), ledger_check()),
                                                    timeout=max(self.settings.kv_timeout_s, self.settings.ledger_timeout_s) + 1)
        except asyncio.TimeoutError:
            kv_r = ledger_r = {"ok": False, "reason": "timeout"}
        # Platform-injected Telnyx API settings ([telnyx] binding): presence only, never values. The base-URL
        # host goes to the private runtime log only (KV 401 diagnosis, docs/DEBUGLOG.md #22).
        base_url = os.environ.get("TELNYX_API_BASE_URL", "")
        checks = {"config": {"ok": not missing, "missing": missing}, "kv": kv_r, "ledger": ledger_r,
                  "kv_backend": type(self._kv).__name__,
                  "telnyx_binding": {"api_key": bool(self.settings.telnyx_api_key), "api_base_url": bool(base_url)}}
        ready = not missing and kv_r["ok"] and ledger_r["ok"]
        log("ready_check", "info" if ready else "error", route="/ready", status="ready" if ready else "not_ready",
            kv_ok=kv_r["ok"], ledger_ok=ledger_r["ok"], config_ok=not missing, kv_reason=kv_r.get("reason"),
            telnyx_api_base_host=urlsplit(base_url).hostname if base_url else None,
            telnyx_api_base_path=urlsplit(base_url).path if base_url else None,
            kv_base=_url_shape(self.settings.kv_base_url), trace_id=trace_id)
        await _json(send, 200 if ready else 503, {"status": "ready" if ready else "not_ready", "checks": checks,
                                                  "trace_id": trace_id})
