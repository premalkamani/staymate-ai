"""Telnyx Edge Python package. The platform loader runs `from function import new` (runtime/service/main.py),
so `new` must be importable from the package itself, as in the CLI v0.8.0 scaffold (`from .func import new`)."""

from .func import new

__all__ = ["new"]
