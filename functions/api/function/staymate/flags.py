"""Booking flag (fail closed, C3) and hotel information (fail open to bundled text)."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Any, Callable

from .catalog import DEFAULT_HOTEL_INFO, HOTEL_INFO_TOPICS
from .kv import KV, KVError
from .obs import log

FLAGS_KEY = "config/flags"
HOTEL_INFO_KEY = "hotel/info"


@dataclass(frozen=True)
class BookingFlag:
    enabled: bool
    source: str  # "kv" | "cache" | "missing" | "malformed" | "unavailable"


def _transient(reason: str) -> bool:
    """Worth another attempt: transport errors and timeouts, 429 and 5xx. Not 4xx, not a malformed value."""
    if reason.startswith("transport_") or reason == "simulated":
        return True
    return reason == "http_429" or (reason.startswith("http_5") and len(reason) == 8)


class FlagReader:
    """Reads `config/flags`. Booking is enabled only if a well-formed document said so within
    the last `cache_s` seconds. Any doubt → disabled.

    `source` tells a decision apart from a failure: "kv"/"cache" (the flag's value), "missing"/"malformed"
    (configuration problem → disabled), "unavailable" (KV could not be read → temporarily unavailable)."""

    def __init__(self, kv: KV, cache_s: float = 30.0, clock: Callable[[], float] = time.monotonic,
                 attempts: int = 2, attempt_timeout_s: float = 2.5, budget_s: float = 5.0) -> None:
        self._kv = kv
        self._cache_s = cache_s
        self._clock = clock
        self._attempts = attempts
        self._attempt_timeout_s = attempt_timeout_s
        self._budget_s = budget_s
        self._last_good: tuple[float, bool] | None = None

    async def booking(self, fresh: bool = False, retry: bool = True) -> BookingFlag:
        """`fresh=True` skips the cache (used before creating a reservation). `retry=False` makes one read with
        the KV client's own timeout (/dv, which has its own deadline). Failures still fail closed: a value is
        only ever taken from a successful read, never from an older cache entry after a failure."""
        now = self._clock()
        if not fresh and self._last_good and now - self._last_good[0] < self._cache_s:
            return BookingFlag(self._last_good[1], "cache")
        doc = await self._read(retry)
        if doc is _UNAVAILABLE:
            return BookingFlag(False, "unavailable")
        if doc is None:
            return BookingFlag(False, "missing")
        value = doc.get("booking_enabled") if isinstance(doc, dict) else None
        if not isinstance(value, bool):
            log("flags_malformed", "warn")
            return BookingFlag(False, "malformed")
        self._last_good = (self._clock(), value)
        return BookingFlag(value, "kv")

    async def _read(self, retry: bool) -> Any:
        if not retry:
            try:
                return await self._kv.get_json(FLAGS_KEY)
            except KVError as e:
                log("flags_unavailable", "warn", error_code=e.reason, attempts=1)
                return _UNAVAILABLE
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._budget_s
        attempt, reason = 0, "budget"
        while attempt < self._attempts:
            remaining = deadline - loop.time()
            if attempt and remaining < 0.3:          # the first attempt always runs; a retry needs time left
                break
            attempt += 1
            try:
                return await self._kv.get_json(FLAGS_KEY,
                                               timeout_s=max(0.05, min(self._attempt_timeout_s, remaining)))
            except KVError as e:
                reason = e.reason
                if not _transient(e.reason):
                    break
                if attempt < self._attempts:
                    log("flags_retry", "warn", error_code=e.reason, attempt=attempt)
                    await asyncio.sleep(min(0.1, max(0.0, deadline - loop.time() - 0.3)))
        log("flags_unavailable", "warn", error_code=reason, attempts=attempt)
        return _UNAVAILABLE


_UNAVAILABLE = object()


class HotelInfoReader:
    def __init__(self, kv: KV, cache_s: float = 300.0, clock: Callable[[], float] = time.monotonic) -> None:
        self._kv = kv
        self._cache_s = cache_s
        self._clock = clock
        self._cached: tuple[float, dict[str, str]] | None = None

    async def topics(self) -> tuple[dict[str, str], str]:
        now = self._clock()
        if self._cached and now - self._cached[0] < self._cache_s:
            return self._cached[1], "cache"
        try:
            doc = await self._kv.get_json(HOTEL_INFO_KEY)
        except KVError:
            return dict(DEFAULT_HOTEL_INFO), "bundled"
        merged = dict(DEFAULT_HOTEL_INFO)
        if isinstance(doc, dict):
            merged.update({k: v for k, v in doc.items()
                           if k in HOTEL_INFO_TOPICS and isinstance(v, str) and 0 < len(v) <= 600})
        self._cached = (now, merged)
        return merged, "kv" if doc else "bundled"
