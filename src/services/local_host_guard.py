"""Refuse every request that does not name this machine in its Host header.

The manager listens on 127.0.0.1 only, so a real caller always addresses it
as localhost, 127.0.0.1 or [::1]. A page on an attacker's domain can point
that domain at 127.0.0.1 (DNS rebinding); the browser then treats the
manager as the page's own origin, no CORS check applies, and every route,
including the dashboard with the API key in it, would answer. The Host
header still carries the attacker's domain, so checking it closes that path
for plain HTTP and WebSocket requests alike.
"""

from __future__ import annotations

import logging
from typing import Optional

logger = logging.getLogger(__name__)

# Names a local caller uses for this machine. Any port is accepted: the
# manager binds 127.0.0.1 only, so the port says nothing about who calls.
LOCAL_HOST_NAMES = frozenset({"localhost", "127.0.0.1", "::1"})

# Foreign hosts already logged; capped so a flood of random names cannot
# grow it without bound. Past the cap new names are no longer logged.
_LOGGED_LIMIT = 256

REFUSAL_TEXT = b"Host not allowed: call the manager as localhost or 127.0.0.1"


def host_name(host_header: Optional[str]) -> str:
    """The name part of a Host header, lower-cased, without the port."""
    value = (host_header or "").strip().lower()
    if value.startswith("["):
        end = value.find("]")
        return value[1:end] if end > 0 else ""
    if value.count(":") == 1:
        return value.split(":", 1)[0]
    return value


def host_is_local(host_header: Optional[str]) -> bool:
    return host_name(host_header) in LOCAL_HOST_NAMES


def _header(scope, name: bytes) -> Optional[str]:
    for key, value in scope.get("headers") or ():
        if key == name:
            return value.decode("latin-1")
    return None


class LocalHostOnly:
    """ASGI middleware: answers 403 before routing when Host is foreign."""

    def __init__(self, app) -> None:
        self.app = app
        self._logged: set[str] = set()

    def _log_once(self, host: Optional[str], scope) -> None:
        shown = (host or "<none>")[:100]
        if shown in self._logged or len(self._logged) >= _LOGGED_LIMIT:
            return
        self._logged.add(shown)
        logger.warning(
            "request refused: foreign Host header %r (%s %s); further requests "
            "with this Host are refused without logging",
            shown, scope.get("type"), scope.get("path"),
        )

    async def __call__(self, scope, receive, send) -> None:
        if scope.get("type") not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        host = _header(scope, b"host")
        if host_is_local(host):
            await self.app(scope, receive, send)
            return
        self._log_once(host, scope)
        if scope["type"] == "websocket":
            # Closing before accept makes the server answer the upgrade 403.
            await send({"type": "websocket.close", "code": 1008})
            return
        await send({
            "type": "http.response.start",
            "status": 403,
            "headers": [
                (b"content-type", b"text/plain; charset=utf-8"),
                (b"content-length", str(len(REFUSAL_TEXT)).encode()),
            ],
        })
        await send({"type": "http.response.body", "body": REFUSAL_TEXT})
