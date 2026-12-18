"""External monitor for bounded one-minute failure detection (Edge has HTTP triggers only, so this runs
off-platform).

Every cycle: GET /ready (config, KV and ledger hops) and — only when STAYMATE_CC_MCP_STATIC_TOKEN is set —
an authenticated MCP `tools/list` (healthy only on HTTP 200 with exactly five tools; without a token the MCP
check is reported as skipped, not silently omitted). Each cycle's wait is shortened by the time its checks
took, so slow checks (timeouts) do not stretch the cadence. Two consecutive failures raise an ALERT line
naming the failing hop and POST it to ALERT_WEBHOOK_URL if set. With the defaults (20 s interval, 8 s request
timeout) the expected failure-detection bound is ≈ 2 × interval + 2 × timeout ≈ 56 s — the sizing target for
the one-minute goal at these request timings, not an unconditional wall-clock guarantee (a suspended host or
a stall beyond the request timeout can exceed it).

    STAYMATE_CC_MCP_STATIC_TOKEN=… python scripts/monitor.py --api-url https://staymate-cc-api-….telnyxcompute.com
    python scripts/monitor.py --api-url http://127.0.0.1:8000 --once
"""

from __future__ import annotations

import argparse
import sys
import json
import os
import time
from datetime import datetime, timezone

import httpx

from api_url import ApiUrlError, resolve_api_url


def worst_case_s(interval: float, timeout: float) -> float:
    """Expected detection bound at these request timings: two failing cycles (each at most a /ready plus an
    MCP request at the request timeout), spaced at most `interval` apart by the drift-corrected wait.
    ≈ 56 s with the defaults; a bound of the request timings, not an unconditional wall-clock guarantee."""
    return 2 * interval + 2 * timeout


def check(c: httpx.Client, api: str, token: str | None) -> tuple[bool, dict]:
    result: dict = {"failing": []}
    try:
        t = time.perf_counter()
        r = c.get(f"{api}/ready")
        result["ready_ms"] = int((time.perf_counter() - t) * 1000)
    except httpx.HTTPError as e:
        result["failing"].append(f"api_unreachable:{type(e).__name__}")
        return False, result
    if r.status_code != 200:
        result["failing"].append(f"ready_http_{r.status_code}")
    body = None
    if r.headers.get("content-type", "").startswith("application/json"):
        try:
            body = r.json()
        except ValueError:
            result["failing"].append("ready_malformed_json")
    # A hop counts as healthy only when /ready explicitly reported it ok (missing or malformed → failing).
    checks = body.get("checks") if isinstance(body, dict) else None
    if isinstance(checks, dict):
        for k in ("config", "kv", "ledger"):
            hop = checks.get(k)
            if not (isinstance(hop, dict) and hop.get("ok") is True):
                result["failing"].append(k)
    else:
        result["failing"].extend(("config", "kv", "ledger"))
    if token:
        try:
            t = time.perf_counter()
            r = c.post(f"{api}/mcp", headers={"authorization": f"Bearer {token}",
                                              "accept": "application/json, text/event-stream"},
                       json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
            result["mcp_ms"] = int((time.perf_counter() - t) * 1000)
            resp = r.json()
            tools_body = resp.get("result") if isinstance(resp, dict) and r.status_code == 200 else None
            tools = tools_body.get("tools") if isinstance(tools_body, dict) else None
            n_tools = len(tools) if isinstance(tools, list) else 0
            if r.status_code != 200 or n_tools != 5:  # healthy only on HTTP 200 with exactly five tools
                result["failing"].append(f"mcp_tools_list:{r.status_code}:{n_tools}")
        except (httpx.HTTPError, ValueError) as e:
            result["failing"].append(f"mcp:{type(e).__name__}")
    else:
        result["mcp"] = "skipped: STAYMATE_CC_MCP_STATIC_TOKEN not set"
    return not result["failing"], result


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--api-url", help="default: STAYMATE_CC_API_URL or .deploy/state.json")
    ap.add_argument("--interval", type=float, default=20)
    ap.add_argument("--timeout", type=float, default=8)
    ap.add_argument("--once", action="store_true")
    a = ap.parse_args()
    try:
        api = resolve_api_url(a.api_url)          # empty/malformed → usage error, not a false "unreachable" alert
    except ApiUrlError as e:
        print(f"usage error: {e}", file=sys.stderr)
        return 2
    token, hook = os.environ.get("STAYMATE_CC_MCP_STATIC_TOKEN"), os.environ.get("ALERT_WEBHOOK_URL")
    print(json.dumps({"monitoring": api, "interval_s": a.interval}), flush=True)
    failures = 0
    with httpx.Client(timeout=a.timeout) as c:
        while True:
            cycle = time.perf_counter()
            ok, info = check(c, api, token)
            failures = 0 if ok else failures + 1
            line = {"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), "ok": ok, **info}
            print(json.dumps(line), flush=True)
            if failures == 2:
                alert = {"alert": "staymate-api unhealthy", "failing": info["failing"], "api": api}
                print("ALERT " + json.dumps(alert), flush=True)
                if hook:
                    try:
                        c.post(hook, json=alert)
                    except httpx.HTTPError:
                        pass
            if a.once:
                return 0 if ok else 1
            # Drift correction: the whole cycle (checks, logging, alert) counts against the wait, so the
            # detection bound holds even when the checks themselves run slow.
            time.sleep(max(0.0, a.interval - (time.perf_counter() - cycle)))


if __name__ == "__main__":
    raise SystemExit(main())
