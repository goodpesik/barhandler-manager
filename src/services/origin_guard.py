"""Which web pages may act through the manager, checked on the server.

CORS only tells a browser which answers a page may READ, and the browser is
the one that enforces it. A request the browser sends anyway, a browser or a
web view that does not enforce CORS, or a request forwarded on to the offline
service would still act. The offline service refuses a foreign Origin on its
own side; its register routes, reached through the manager, have to be refused
the same way here, before anything is forwarded.

One policy decides both: the CORS answer and the server-side refusal read the
same list of origins, so a page that may call the manager is never refused by
one and let in by the other.
"""

from __future__ import annotations

import logging
import re
from typing import Iterable, Optional
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

# Refused origins already logged; capped so a flood of random origins cannot
# grow it without bound. Past the cap new origins are no longer logged.
_LOGGED_LIMIT = 256

REFUSAL_DETAIL = {
    "code": "origin_not_allowed",
    "message": "Запити з цієї сторінки до Девайс менеджера не дозволені.",
}


class OriginPolicy:
    """The origins that may call the manager: a fixed list plus a pattern."""

    def __init__(self, origins: Iterable[str], pattern: Optional[str]) -> None:
        self._origins = frozenset(origins)
        self._pattern = re.compile(pattern) if pattern else None
        self._logged: set[str] = set()

    def listed(self, origin: Optional[str]) -> bool:
        """Whether the origin is one of the pages allowed to call the manager."""
        if origin is None:
            return False
        return origin in self._origins or (
            self._pattern is not None and self._pattern.fullmatch(origin) is not None
        )

    def allows(self, origin: Optional[str], host: Optional[str]) -> bool:
        """Whether a request with this Origin and Host may act.

        Allowed: a listed page; the manager's own page (its Origin names the
        same host and port as the request, and the Host itself is already
        held to this machine by the Host guard); a caller that sends no Origin
        at all, as a program on this machine does (the offline service lets
        those in too, so refusing them here would close nothing).
        """
        if origin is None:
            return True
        if self.listed(origin):
            return True
        return _same_origin(origin, host)

    def log_refusal(self, origin: Optional[str], method: str, path: str) -> None:
        """Warn once per refused origin (capped), naming the route."""
        shown = (origin or "<none>")[:100]
        if shown in self._logged or len(self._logged) >= _LOGGED_LIMIT:
            return
        self._logged.add(shown)
        logger.warning(
            "request refused: Origin %r may not act through the manager (%s %s); "
            "further requests from this Origin are refused without logging",
            shown, method, path,
        )


#: A page served from this machine: a dev server, the offline till, another
#: program's local web UI. Allowed to call the manager, but never to pair for
#: fiscal signing unless the install says so (local development).
_LOCAL_PAGE = re.compile(r"https?://(localhost|127\.0\.0\.1|\[::1\])(:\d+)?")


def own_page(origin: Optional[str], host: Optional[str], fetch_site: Optional[str], method: str) -> bool:
    """Whether the request comes from the manager's own page and nothing else.

    Narrower than `OriginPolicy.allows`: no listed page, no localhost on
    another port, no caller without an Origin. The Origin must name exactly the
    host and port the request went to (the Host guard holds that to this
    machine). A browser omits Origin on a same-origin GET, so a GET may prove
    itself with `Sec-Fetch-Site: same-origin` instead, which a page on another
    origin cannot send; a request that changes anything must carry the Origin.
    A `Sec-Fetch-Site` other than same-origin refuses in every case.
    """
    if fetch_site is not None and fetch_site != "same-origin":
        return False
    if origin is None:
        return method == "GET" and fetch_site == "same-origin"
    return _same_origin(origin, host)


def pairing_page(origin: Optional[str], product_pages: "re.Pattern[str]", allow_local: bool) -> bool:
    """Whether a page may ask to pair for fiscal signing.

    Our products' admin pages only; a page on this machine only when the
    install allows it (`server.allow_local_pairing`, local development).
    """
    if origin is None:
        return False
    if product_pages.fullmatch(origin):
        return True
    return allow_local and _LOCAL_PAGE.fullmatch(origin) is not None


def _same_origin(origin: str, host: Optional[str]) -> bool:
    """Whether the Origin names exactly the host and port the request went to."""
    if not host:
        return False
    try:
        parts = urlsplit(origin)
    except ValueError:
        return False
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return False
    return parts.netloc.lower() == host.strip().lower()
