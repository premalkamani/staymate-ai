"""Race and monitor scripts: two-phase MCP booking and the local-only ledger guard in race.py; bounded,
crash-free, honest reporting in monitor.py."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import monitor  # noqa: E402
import race  # noqa: E402

HEALTHY_READY = (b'{"status":"ready","checks":{"config":{"ok":true},'
                 b'"kv":{"ok":true},"ledger":{"ok":true}}}')


# ---------- race.py ---------------------------------------------------------------------------


def test_ledger_url_guard_allows_the_local_simulator_only():
    assert race.ledger_url_error("http://127.0.0.1:8787") is None
    assert race.ledger_url_error("http://localhost:8787") is None
    assert race.ledger_url_error("http://[::1]:8787") is None
    assert "local simulator" in (race.ledger_url_error("https://ledger.example.com") or "")
    live = race.ledger_url_error("https://staymate-cc-ledger-24c7dea6-0.telnyxcompute.com")
    assert "local simulator" in (live or "")


def _mcp_mock(calls: list, phase_one_status: str = "needs_confirmation",
              phase_two_status: str = "confirmed") -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        args = json.loads(request.content)["params"]["arguments"]
        phase = "p2" if "confirmation_token" in args else "p1"
        calls.append((phase, args))
        if phase == "p1":
            data = {"confirmation_token": f"tok-{args['quote_id']}"} \
                if phase_one_status == "needs_confirmation" else {}
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {"structuredContent": {
                "status": phase_one_status, "data": data}}})
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {"structuredContent": {
            "status": phase_two_status, "data": {}}}})

    return httpx.MockTransport(handler)


async def test_mcp_target_books_two_phase_with_the_same_quote_and_name():
    calls: list = []
    async with httpx.AsyncClient(transport=_mcp_mock(calls), timeout=5) as c:
        target = race.McpTarget("http://api.test", "static-token", c, wait=0.01)
        assert await target.book("q-1", "Race Guest A") == "confirmed"
    assert [phase for phase, _ in calls] == ["p1", "p2"]
    assert calls[0][1] == {"quote_id": "q-1", "guest_name": "Race Guest A"}  # phase one carries no token
    assert calls[1][1] == {"quote_id": "q-1", "guest_name": "Race Guest A",  # same quote and name
                           "confirmation_token": "tok-q-1", "caller_confirmed": True}


async def test_mcp_target_stops_after_a_refused_phase_one():
    calls: list = []
    async with httpx.AsyncClient(transport=_mcp_mock(calls, phase_one_status="sold_out"), timeout=5) as c:
        target = race.McpTarget("http://api.test", "static-token", c, wait=5)
        assert await target.book("q-1", "Race Guest A") == "sold_out"
    assert [phase for phase, _ in calls] == ["p1"]  # no phase two when phase one gave no token


class _FakeTarget:
    """Quote/book stub: `filler_status` for filler bookings, `statuses` per racer request, in order."""

    def __init__(self, remaining: int = 1, statuses: tuple = (), filler_status: str = "confirmed",
                 shrink: bool = True) -> None:
        self.remaining, self.statuses = remaining, list(statuses)
        self.filler_status, self.shrink = filler_status, shrink
        self.fillers = 0
        self.racers = 0

    async def quote(self, room: str, ci: str, co: str):
        return f"quote-{self.fillers}-{self.racers}", max(self.remaining, 1)

    async def book(self, qid: str, name: str) -> str:
        if name == "Filler Guest":
            self.fillers += 1
            if self.filler_status != "confirmed":
                return self.filler_status
            if self.shrink and self.remaining > 1:
                self.remaining -= 1
            return "confirmed"
        self.racers += 1
        return self.statuses[self.racers - 1]


async def test_race_passes_only_on_exactly_one_confirmed_and_rest_sold_out():
    target = _FakeTarget(statuses=("confirmed",) + ("sold_out",) * 9)
    assert await race.run(target, "suite", 10, 30) == 0
    assert target.racers == 10


async def test_race_fails_on_two_confirmed_and_on_an_unexpected_status():
    double = _FakeTarget(statuses=("confirmed", "confirmed") + ("sold_out",) * 8)
    assert await race.run(double, "suite", 10, 30) == 1
    odd = _FakeTarget(statuses=("confirmed",) + ("sold_out",) * 8 + ("temporarily_unavailable",))
    assert await race.run(odd, "suite", 10, 30) == 1


async def test_race_stops_before_the_race_when_a_filler_fails():
    target = _FakeTarget(remaining=2, statuses=("confirmed",) * 10, filler_status="sold_out")
    assert await race.run(target, "suite", 10, 30) == 2
    assert (target.fillers, target.racers) == (1, 0)  # one failed filler, no racer attempts


async def test_race_filler_loop_is_bounded():
    # Inventory that never shrinks must not produce an unbounded filler loop.
    target = _FakeTarget(remaining=2, statuses=("confirmed",) * 10, shrink=False)
    assert await race.run(target, "suite", 10, 30) == 2
    assert target.fillers == race.MAX_FILLERS


# ---------- monitor.py ------------------------------------------------------------------------


def _ready_mock(status: int = 200, content: bytes = HEALTHY_READY, content_type: str = "application/json",
                mcp_tools: int = 5) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/ready":
            return httpx.Response(status, headers={"content-type": content_type}, content=content)
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1,
                                         "result": {"tools": [{"name": f"t{i}"} for i in range(mcp_tools)]}})

    return httpx.MockTransport(handler)


def test_monitor_reports_hop_and_mcp_latencies_when_healthy():
    with httpx.Client(transport=_ready_mock()) as c:
        ok, info = monitor.check(c, "http://api.test", "static-token")
    assert ok is True
    assert info["failing"] == []
    assert "ready_ms" in info and "mcp_ms" in info


def test_monitor_without_a_token_reports_the_mcp_check_as_skipped():
    seen: list = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        return httpx.Response(200, headers={"content-type": "application/json"}, content=HEALTHY_READY)

    with httpx.Client(transport=httpx.MockTransport(handler)) as c:
        ok, info = monitor.check(c, "http://api.test", None)
    assert ok is True
    assert info["mcp"].startswith("skipped")
    assert seen == ["/ready"]  # no MCP request was made


def test_monitor_survives_a_malformed_ready_body():
    with httpx.Client(transport=_ready_mock(content=b'{"checks": {"config": {"ok": tr')) as c:
        ok, info = monitor.check(c, "http://api.test", "static-token")
    assert ok is False
    assert "ready_malformed_json" in info["failing"]
    assert {"config", "kv", "ledger"} <= set(info["failing"])  # unreported hops count as failing


def test_monitor_survives_a_wrong_shape_ready_body():
    for body in (b'{"checks": ["config"]}', b'"list"', b'{"checks": {"config": "ok"}}'):
        with httpx.Client(transport=_ready_mock(content=body)) as c:
            ok, info = monitor.check(c, "http://api.test", "static-token")
        assert ok is False
        assert {"config", "kv", "ledger"} <= set(info["failing"])


def test_monitor_flags_the_failing_hop_and_http_status():
    body = (b'{"status":"not_ready","checks":{"config":{"ok":true},'
            b'"kv":{"ok":false,"reason":"timeout"},"ledger":{"ok":true}}}')
    with httpx.Client(transport=_ready_mock(status=503, content=body)) as c:
        ok, info = monitor.check(c, "http://api.test", "static-token")
    assert ok is False
    assert "ready_http_503" in info["failing"] and "kv" in info["failing"]


def test_monitor_flags_a_short_tools_list():
    with httpx.Client(transport=_ready_mock(mcp_tools=4)) as c:
        ok, info = monitor.check(c, "http://api.test", "static-token")
    assert ok is False
    assert "mcp_tools_list:200:4" in info["failing"]


def test_monitor_requires_http_200_even_for_a_five_tool_body():
    # A tools list delivered on a non-200 status (here 500 with a result body naming five tools) must not
    # count as a healthy MCP check: HTTP 200 and exactly five tools are both required.
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/ready":
            return httpx.Response(200, headers={"content-type": "application/json"}, content=HEALTHY_READY)
        return httpx.Response(500, json={"jsonrpc": "2.0", "id": 1,
                                         "result": {"tools": [{"name": f"t{i}"} for i in range(5)]}})

    with httpx.Client(transport=httpx.MockTransport(handler)) as c:
        ok, info = monitor.check(c, "http://api.test", "static-token")
    assert ok is False
    assert "mcp_tools_list:500:0" in info["failing"]


def test_monitor_reports_an_unreachable_api_without_crashing():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down", request=request)

    with httpx.Client(transport=httpx.MockTransport(handler)) as c:
        ok, info = monitor.check(c, "http://api.test", "static-token")
    assert ok is False
    assert info["failing"] == ["api_unreachable:ConnectError"]


def test_monitor_detection_worst_case_stays_under_one_minute():
    # Two failing cycles (each bounded by a ready plus an MCP request at the timeout), spaced by the
    # drift-corrected interval: 2 × 20 s + 2 × 8 s = 56 s with the defaults.
    assert monitor.worst_case_s(20, 8) == 56
    assert monitor.worst_case_s(20, 8) < 60
