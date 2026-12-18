"""Seed or update KV documents (`config/flags`, `hotel/info`). DRY RUN by default; `--live` writes to the
namespace in STAYMATE_CC_KV_NAMESPACE_ID using TELNYX_API_KEY (owner approval required, D-009).

    python scripts/seed_kv.py                       # show what would be written
    python scripts/seed_kv.py --booking off --live  # flip the booking flag without redeploying
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "functions" / "api"))
from function.staymate.catalog import DEFAULT_HOTEL_INFO  # noqa: E402

BASE = "https://api.telnyx.com/v2/storage/kvs"


def documents(booking: str, version: int) -> dict[str, object]:
    return {
        "config/flags": {"booking_enabled": booking == "on", "version": version,
                         "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds")},
        "hotel/info": DEFAULT_HOTEL_INFO,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--booking", choices=["on", "off"], default="on")
    ap.add_argument("--version", type=int, default=1)
    ap.add_argument("--only", choices=["config/flags", "hotel/info"])
    ap.add_argument("--live", action="store_true")
    a = ap.parse_args()
    docs = documents(a.booking, a.version)
    if a.only:
        docs = {a.only: docs[a.only]}
    for key, value in docs.items():
        print(f"{key}: {json.dumps(value)[:160]}")
    if not a.live:
        print("dry run: nothing written")
        return 0
    import httpx

    ns, api_key = os.environ["STAYMATE_CC_KV_NAMESPACE_ID"], os.environ["TELNYX_API_KEY"]
    with httpx.Client(timeout=10) as c:
        for key, value in docs.items():
            r = c.put(f"{BASE}/{ns}/keys/{quote(key, safe='')}", content=json.dumps(value).encode(),
                      headers={"Authorization": f"Bearer {api_key}"})
            print(key, r.status_code)
            if not r.is_success:
                return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
