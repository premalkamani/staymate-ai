"""Resolve and validate the staymate-api base URL for the operator scripts (smoke.py, monitor.py).

Order: --api-url, then STAYMATE_CC_API_URL, then `api_url` in .deploy/state.json (written by deploy.py). An empty
or malformed value is a usage error with a clear message, never a misleading "api unreachable" alert.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from urllib.parse import urlsplit

STATE_FILE = Path(__file__).resolve().parents[1] / ".deploy" / "state.json"


class ApiUrlError(ValueError):
    pass


def resolve_api_url(arg: str | None, env: dict[str, str] | None = None, state_file: Path = STATE_FILE) -> str:
    env = dict(os.environ) if env is None else env
    raw = (arg or "").strip() or env.get("STAYMATE_CC_API_URL", "").strip()
    source = "--api-url" if (arg or "").strip() else "STAYMATE_CC_API_URL"
    if not raw and state_file.exists():
        try:
            raw = str(json.loads(state_file.read_text()).get("api_url") or "").strip()
            source = str(state_file)
        except (OSError, ValueError):
            raw = ""
    if not raw:
        raise ApiUrlError("no API URL: pass --api-url https://staymate-cc-api-….telnyxcompute.com (or set "
                          "STAYMATE_CC_API_URL, or run scripts/deploy.py which records it in .deploy/state.json)")
    parts = urlsplit(raw)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ApiUrlError(f"invalid API URL from {source}: expected http(s)://host, got {raw[:60]!r}")
    return raw.rstrip("/")
