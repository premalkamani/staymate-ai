"""Integration fixtures: the real ledger bridge + core (Node, simulated actor runtime) on localhost,
and the Python app driven through httpx's ASGI transport. Results are [Local-HTTP]/[Sim], not
platform evidence."""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
from pathlib import Path
from typing import Any

import httpx
import pytest

from function.staymate.app import App
from function.staymate.kv import MemoryKV
from tests.conftest import make_settings, static_headers

ROOT = Path(__file__).resolve().parents[2]
LEDGER_DIR = ROOT / "functions" / "ledger"
HMAC_KEY = "integration-bridge-key"
ADMIN_KEY = "integration-admin-key"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def ledger_url():
    node = shutil.which("node")
    if not node or not (LEDGER_DIR / "node_modules").exists():
        pytest.skip("node or functions/ledger/node_modules missing")
    port = _free_port()
    env = {**os.environ, "PORT": str(port), "STAYMATE_CC_LEDGER_HMAC_KEY": HMAC_KEY, "STAYMATE_CC_LEDGER_ADMIN_KEY": ADMIN_KEY,
           "STAYMATE_CC_VERIFICATION_PEPPER": "integration-pepper", "QUIET": "1"}
    proc = subprocess.Popen([node, "dev/server.ts"], cwd=LEDGER_DIR, env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True)
    line = proc.stdout.readline()  # type: ignore[union-attr]
    if "sim_ledger_listening" not in line:
        proc.kill()
        raise RuntimeError(f"ledger dev server failed: {line} {proc.stderr.read()}")  # type: ignore[union-attr]
    yield f"http://127.0.0.1:{port}"
    proc.terminate()
    proc.wait(timeout=5)


class Harness:
    def __init__(self, app: App, kv: MemoryKV, client: httpx.AsyncClient) -> None:
        self.app, self.kv, self.client = app, kv, client
        self._id = 0

    async def rpc(self, method: str, params: dict | None = None, headers: dict | None = None) -> httpx.Response:
        self._id += 1
        body = {"jsonrpc": "2.0", "id": self._id, "method": method, **({"params": params} if params else {})}
        return await self.client.post("/mcp", json=body, headers=headers or static_headers())

    async def tool(self, name: str, args: dict[str, Any], headers: dict | None = None,
                   two_phase: bool = True) -> dict[str, Any]:
        """A confirmed booking/cancellation (`caller_confirmed: true`, no token) runs both phases like the assistant
        does (D-026): phase one returns `needs_confirmation` + token, phase two sends it. `two_phase=False` sends
        exactly `args` once."""
        if (two_phase and name in ("create_booking", "cancel_booking") and args.get("caller_confirmed") is True
                and "confirmation_token" not in args):
            first = await self.tool(name, {k: v for k, v in args.items() if k != "caller_confirmed"}, headers, False)
            if first["status"] != "needs_confirmation":
                return first
            args = {**args, "confirmation_token": first["data"]["confirmation_token"]}
        r = await self.rpc("tools/call", {"name": name, "arguments": args}, headers)
        assert r.status_code == 200, r.text
        result = r.json()["result"]
        assert not result.get("isError"), result
        return result["structuredContent"]

    async def dv(self, payload: dict[str, Any]) -> dict[str, Any]:
        r = await self.client.post("/dv", content=json.dumps({"data": {"event_type": "assistant.initialization",
                                                                         "payload": payload}}))
        assert r.status_code == 200, r.text
        return r.json()


@pytest.fixture
async def harness(ledger_url):
    kv = MemoryKV({"config/flags": {"booking_enabled": True}})
    settings = make_settings(ledger_url=ledger_url, ledger_hmac_key=HMAC_KEY.encode(), flags_cache_s=0.0,
                             mcp_auth_mode="both", confirm_min_age_s=0.0)   # min age: tests/unit/test_confirmation.py
    app = App(settings=settings, kv=kv)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://staymate-api.test")
    yield Harness(app, kv, client)
    await client.aclose()
    await app.shutdown()


def admin_headers(method: str, path: str, body: bytes = b"") -> dict[str, str]:
    from function.staymate.security import bridge_headers
    return bridge_headers(ADMIN_KEY.encode(), method, path, body, "t-admin")
