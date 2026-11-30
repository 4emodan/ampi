"""How long since Ampi last acted on its own phone (ampi-tools' device.quiet), for the bridge's check in bot.py."""

from __future__ import annotations

import logging
from typing import Any

from .services import ServiceError, ask

log = logging.getLogger(__name__)


def _num(v: Any) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0 else None


class DeviceQuiet:
    def __init__(self, tools_socket: str, ask_fn: Any = ask):
        self.socket, self.ask = tools_socket, ask_fn
        self.configured = False  # the tools said a phone is set up (remembered: when they can't be asked, buttons wait)

    async def check(self) -> dict | None:
        """{"since": seconds since the last action or None, "last": its time}; None when the tools can't be asked."""
        try:
            r = await self.ask(self.socket, {"cmd": "device.quiet"}, timeout=3)
        except (ServiceError, OSError, TimeoutError) as e:
            log.info("device.quiet: %s", e)
            return None
        if not isinstance(r, dict) or not r.get("ok"):
            return None
        self.configured = r.get("configured") is True
        return {"since": _num(r.get("since")), "last": _num(r.get("last"))}

    async def since(self) -> float | None:
        got = await self.check()
        return got["since"] if got else None
