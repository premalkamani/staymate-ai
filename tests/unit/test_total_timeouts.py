"""Timeouts are total wall-clock bounds (MCP tool-timeout budget, SPEC §6).

httpx applies `timeout=` per phase (connect, write, each read). A server that trickles its response stays under
every per-read timeout while the request as a whole runs on: measured 16.1 s with timeout=1.0 (VALIDATION V15).
These tests use a real localhost TCP server, not a mock transport.
"""

from __future__ import annotations

import asyncio
import time

import httpx
import pytest

from function.staymate.kv import KVError, TelnyxKV
from function.staymate.ledger_client import LedgerClient, LedgerUnavailable


@pytest.fixture
async def trickle_server():
    """Sends a valid response head, then one body byte every 0.2 s (each read is under any timeout ≥ 0.2 s)."""
    closed: list[float] = []

    async def handle(reader, writer):
        try:
            await reader.readuntil(b"\r\n\r\n")
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 40\r\n\r\n")
            await writer.drain()
            for _ in range(40):
                await asyncio.sleep(0.2)
                writer.write(b" ")
                await writer.drain()
        except (ConnectionError, asyncio.IncompleteReadError):
            closed.append(time.monotonic())
        finally:
            writer.close()

    srv = await asyncio.start_server(handle, "127.0.0.1", 0)
    yield f"http://127.0.0.1:{srv.sockets[0].getsockname()[1]}", closed
    srv.close()
    await srv.wait_closed()


async def test_ledger_timeout_is_total_and_ambiguous(trickle_server, logs):
    url, _ = trickle_server
    async with httpx.AsyncClient() as http:
        client = LedgerClient(http, url, b"k", timeout_s=0.5)
        t = time.monotonic()
        with pytest.raises(LedgerUnavailable) as e:
            await client.call("POST", "/v1/book", {"quote_id": "q"}, "t-1")
        took = time.monotonic() - t
        assert took < 0.8, f"per-phase timeout only: {took:.2f} s"
        assert e.value.reason == "TotalTimeout" and e.value.ambiguous and e.value.retryable
        assert len(http._transport._pool.connections) == 0         # the cancelled connection is not reused
    (line,) = [l for l in logs if l["event"] == "ledger_call"]
    assert line["error_code"] == "TotalTimeout" and line["ambiguous"] is True


async def test_quote_override_is_also_total(trickle_server):
    url, _ = trickle_server
    async with httpx.AsyncClient() as http:
        client = LedgerClient(http, url, b"k", timeout_s=10.0)
        t = time.monotonic()
        with pytest.raises(LedgerUnavailable):
            await client.quote({}, "t-2", timeout_s=0.5)
        assert time.monotonic() - t < 0.8


@pytest.mark.parametrize("op", ["get", "put"])
async def test_kv_timeout_is_total(trickle_server, op):
    url, _ = trickle_server
    async with httpx.AsyncClient() as http:
        kv = TelnyxKV(http, url, "ns", "api-key", timeout_s=0.5)
        t = time.monotonic()
        with pytest.raises(KVError) as e:
            await (kv.get_json("config/flags") if op == "get" else kv.put_json("call/x", {"a": 1}))
        assert time.monotonic() - t < 0.8 and e.value.reason == "transport_TotalTimeout"


async def test_kv_per_call_timeout_override_is_total(trickle_server):
    """#32: the flag reader's per-attempt bound replaces the client's 3 s for that call only."""
    url, _ = trickle_server
    async with httpx.AsyncClient() as http:
        kv = TelnyxKV(http, url, "ns", "api-key", timeout_s=3.0)
        t = time.monotonic()
        with pytest.raises(KVError) as e:
            await kv.get_json("config/flags", timeout_s=0.3)
        assert time.monotonic() - t < 0.6 and e.value.reason == "transport_TotalTimeout"


async def test_flag_reader_against_a_trickling_kv_stays_in_budget(trickle_server):
    from function.staymate.flags import FlagReader

    url, _ = trickle_server
    async with httpx.AsyncClient() as http:
        reader = FlagReader(TelnyxKV(http, url, "ns", "api-key", timeout_s=3.0), attempts=2,
                            attempt_timeout_s=0.3, budget_s=0.8)
        t = time.monotonic()
        flag = await reader.booking(fresh=True)
        assert time.monotonic() - t < 0.8 + 0.2 and flag.source == "unavailable" and not flag.enabled


async def test_write_retries_stay_inside_the_budget(trickle_server):
    """create_booking's retry loop against a trickling ledger: 3 attempts, all bounded, total ≤ write budget."""
    from function.staymate.flags import FlagReader, HotelInfoReader
    from function.staymate.kv import MemoryKV
    from function.staymate.service import StayMateService
    from tests.conftest import make_settings

    url, _ = trickle_server
    async with httpx.AsyncClient() as http:
        s = make_settings(write_attempt_timeout_s=0.4, write_budget_s=1.0)
        kv = MemoryKV({"config/flags": {"booking_enabled": True}})
        svc = StayMateService(s, LedgerClient(http, url, b"k", 0.4), FlagReader(kv), HotelInfoReader(kv))
        t = time.monotonic()
        res, ambiguous = await svc._write(svc.ledger.book, {"quote_id": "q"}, "t-3", "create_booking")
        took = time.monotonic() - t
        assert res is None and ambiguous and took <= s.write_budget_s + 0.15, took
