"""How long since Ampi last acted on its own phone (ampi-tools' device.quiet), for the bridge's check in bot.py."""

from __future__ import annotations

import logging
from typing import Any

from .services import ServiceError, ask

log = logging.getLogger(__name__)


class DeviceQuiet:
    def __init__(self, tools_socket: str, ask_fn: Any = ask):
        self.socket, self.ask = tools_socket, ask_fn

    async def since(self) -> float | None:
        """Seconds since the last action, or None (never, no phone, or the tools aren't reachable: then the phone can't
        be acted on either)."""
        try:
            r = await self.ask(self.socket, {"cmd": "device.quiet"}, timeout=3)
        except (ServiceError, OSError, TimeoutError) as e:
            log.info("device.quiet: %s", e)
            return None
        v = r.get("since") if isinstance(r, dict) and r.get("ok") else None
        return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0 else None
