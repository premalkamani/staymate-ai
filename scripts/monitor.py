"""External probe for one-minute failure detection (Edge has HTTP triggers only, so this runs off-platform).

Every --interval seconds (default 20): GET /ready (KV + ledger + config, per hop) and an authenticated MCP
`tools/list` (exercises the FastMCP path). Two consecutive failures raise an ALERT line naming the failing
hop, and POST it to ALERT_WEBHOOK_URL if set. Worst-case detection ≈ 2 × interval + timeout ≈ 50 s.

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


def check(c: httpx.Client, api: str, token: str | None) -> tuple[bool, dict]:
    result: dict = {}
    try:
        t = time.perf_counter()
        r = c.get(f"{api}/ready")
        result["ready_ms"] = int((time.perf_counter() - t) * 1000)
        body = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
        checks = body.get("checks", {})
        result["failing"] = [k for k in ("config", "kv", "ledger") if not checks.get(k, {}).get("ok", False)]
        if r.status_code != 200 and not result["failing"]:
            result["failing"] = [f"ready_http_{r.status_code}"]
    except httpx.HTTPError as e:
        result["failing"] = [f"api_unreachable:{type(e).__name__}"]
        return False, result
    if token:
        try:
            t = time.perf_counter()
            r = c.post(f"{api}/mcp", headers={"authorization": f"Bearer {token}", "accept": "application/json, text/event-stream"},
                       json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
            result["mcp_ms"] = int((time.perf_counter() - t) * 1000)
            tools = r.json().get("result", {}).get("tools", []) if r.status_code == 200 else []
            if len(tools) != 5:
                result["failing"].append(f"mcp_tools_list:{r.status_code}:{len(tools)}")
        except (httpx.HTTPError, ValueError) as e:
            result["failing"].append(f"mcp:{type(e).__name__}")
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
            time.sleep(a.interval)


if __name__ == "__main__":
    raise SystemExit(main())
