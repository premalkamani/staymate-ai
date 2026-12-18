"""Structured JSON logging and timing.

One JSON object per line on stdout (captured by `telnyx-edge logs`). Field names are fixed so
logs can be filtered by `trace_id`, `call_ref`, `route`, `tool` and `status`. Callers must pass
only redacted values: caller hashes (truncated), never phone numbers, names, codes, quote ids,
tokens or keys. `log()` drops any field whose name suggests a secret, as a safety net.
"""

from __future__ import annotations

import json
import sys
import time
from datetime import datetime, timezone
from typing import Any, Callable

SERVICE = "staymate-api"
_FORBIDDEN = ("token", "secret", "password", "code", "quote_id", "phone", "guest_name", "authorization", "key")
_sink: Callable[[str], None] = lambda line: print(line, file=sys.stdout, flush=True)


def set_sink(fn: Callable[[str], None]) -> None:
    """Redirect log lines (tests)."""
    global _sink
    _sink = fn


def _allowed(name: str) -> bool:
    lowered = name.lower()
    if lowered in ("error_code", "status_code", "http_status"):
        return True
    return not any(word in lowered for word in _FORBIDDEN)


def log(event: str, level: str = "info", **fields: Any) -> None:
    record: dict[str, Any] = {
        "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
        "level": level,
        "svc": SERVICE,
        "event": event,
    }
    for k, v in fields.items():
        if v is not None and _allowed(k):
            record[k] = v
    _sink(json.dumps(record, separators=(",", ":"), default=str))


def short_hash(value: str | None) -> str | None:
    return value[:12] if value else None


class Timer:
    def __init__(self) -> None:
        self.start = time.perf_counter()

    def ms(self) -> int:
        return int((time.perf_counter() - self.start) * 1000)
