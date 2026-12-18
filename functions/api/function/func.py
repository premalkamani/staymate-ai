"""Telnyx Edge Python entry point (contract from the CLI scaffold, VALIDATION V2):
module-level `new()` returning an object with `async handle(scope, receive, send)`."""

from __future__ import annotations

from .staymate.app import App


class Function:
    def __init__(self) -> None:
        self.app = App()

    async def handle(self, scope, receive, send) -> None:  # noqa: ANN001 - raw ASGI
        await self.app(scope, receive, send)

    def start(self, cfg) -> None:  # noqa: ANN001 - optional hook; settings are read lazily from env
        return None

    def stop(self) -> None:
        return None


def new() -> Function:
    return Function()
