"""The browsers allowed to sign fiscal documents through this manager.

The manager's API key is a public constant and an allowed page origin is a
claim any script on that page can make. Neither says that the owner of this
computer agreed to let THIS browser sign documents with the shop's saved key.
A pairing says it:

1. The app makes a random secret in the browser and asks for a pairing with
   the SHA-256 of it (the verifier). The manager answers with a request id and
   a 6-digit code; the request waits here, in memory, for a few minutes.
2. A person approves the code on the manager's own page (http://localhost:9999),
   which no other page can drive (routes.offline: own page only).
3. On every signing or destructive register call the app sends
   `X-Fiscal-Pairing: <id>.<secret>`; the manager checks the id, the product,
   the page origin the pairing was made from and the secret against the
   verifier before anything is forwarded.

Only verifiers are kept on disk, in a file only this user may read. A pairing
does not expire: it is revoked on the manager's page, or goes with offline
mode when that is switched off for its product.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

log = logging.getLogger(__name__)

HEADER = "X-Fiscal-Pairing"

#: How long a request waits for the person to approve it, in seconds.
PENDING_TTL_S = 5 * 60
#: Requests waiting at once; a page asking for more is refused, so a script
#: cannot bury the real request under a pile of codes.
MAX_PENDING = 3
#: Requests waiting at once from one page: a new one from the same page
#: replaces its older one, so no single page holds every place in the queue.
MAX_PENDING_PER_PAGE = 1
#: Pairings kept per product; past it the one used longest ago goes.
MAX_PAIRINGS_PER_PRODUCT = 20
LABEL_MAX = 60

_ID = re.compile(r"[A-Za-z0-9_-]{16,64}")
_SECRET = re.compile(r"[A-Za-z0-9_-]{32,128}")
_VERIFIER = re.compile(r"[0-9a-f]{64}")

PENDING, APPROVED, REFUSED, EXPIRED = "pending", "approved", "refused", "expired"

REQUIRED = {
    "code": "fiscal_pairing_required",
    "message": (
        "Підписання фіскальних документів із цієї сторінки не підтверджено на цьому "
        "компʼютері. Оновіть сторінку застосунку й підтвердьте доступ у Девайс менеджері."
    ),
}
UNKNOWN = {
    "code": "fiscal_pairing_unknown",
    "message": (
        "Підтвердження доступу для цієї сторінки не знайдено в Девайс менеджері. "
        "Підтвердьте доступ ще раз."
    ),
}


SAVE_FAILED = {
    "code": "fiscal_pairing_save_failed",
    "message": "Не вдалося зберегти зміни дозволів на цьому компʼютері. Спробуйте ще раз.",
}


class PairingRefused(Exception):
    """A pairing request that cannot be taken; `detail` is the API answer."""

    def __init__(self, status: int, detail: dict) -> None:
        super().__init__(detail["code"])
        self.status = status
        self.detail = detail


@dataclass
class _Request:
    id: str
    code: str
    product: str
    origin: str
    label: str
    verifier: str
    expires_at: float
    state: str = PENDING


@dataclass
class Pairing:
    id: str
    product: str
    origin: str
    label: str
    verifier: str
    createdAt: str
    approvedAt: str
    lastUsedAt: Optional[str] = None

    def public(self) -> dict:
        """What the manager's page may see: everything but the verifier."""
        shown = asdict(self)
        shown.pop("verifier")
        return shown


@dataclass(frozen=True)
class Verdict:
    """The outcome of checking a call: `refusal` is None when it may pass."""

    refusal: Optional[dict]
    reason: str
    pairing_id: Optional[str] = None


@dataclass
class FiscalPairings:
    """The approved pairings (on disk) and the requests waiting (in memory)."""

    path: Path
    clock: Callable[[], float] = time.time
    _pairings: dict[str, Pairing] = field(default_factory=dict, init=False)
    _requests: dict[str, _Request] = field(default_factory=dict, init=False)

    def __post_init__(self) -> None:
        self._pairings = self._load()

    # ---- the request a page makes ---------------------------------------

    def request(self, product: str, origin: str, label: object, verifier: object) -> _Request:
        """Open a request for approval on the manager's page."""
        if not isinstance(verifier, str) or not _VERIFIER.fullmatch(verifier):
            raise PairingRefused(400, {"code": "bad_request", "message": "Некоректний запит."})
        self._prune()
        self._make_room_for_page(origin)
        waiting = [r for r in self._requests.values() if r.state == PENDING]
        if len(waiting) >= MAX_PENDING:
            raise PairingRefused(429, {
                "code": "fiscal_pairing_too_many",
                "message": (
                    "Забагато запитів на підтвердження доступу. Підтвердьте або відхиліть "
                    "наявні запити в Девайс менеджері й спробуйте ще раз."
                ),
            })
        pending = _Request(
            id=secrets.token_urlsafe(16),
            code=f"{secrets.randbelow(10 ** 6):06d}",
            product=product,
            origin=origin,
            label=_clean_label(label),
            verifier=verifier,
            expires_at=self.clock() + PENDING_TTL_S,
        )
        self._requests[pending.id] = pending
        log.info(
            "fiscal pairing requested for %s from %s (request %s, label %r)",
            product, origin, pending.id, pending.label,
        )
        return pending

    def request_state(self, request_id: str, origin: str) -> Optional[str]:
        """The state of a request, for the page that made it only."""
        self._prune()
        found = self._requests.get(request_id)
        if found is None or found.origin != origin:
            return None
        return found.state

    # ---- what the manager's own page does --------------------------------

    def waiting(self) -> list[dict]:
        self._prune()
        return [
            {"id": r.id, "code": r.code, "product": r.product, "origin": r.origin,
             "label": r.label, "expiresIn": max(0, int(r.expires_at - self.clock()))}
            for r in self._requests.values() if r.state == PENDING
        ]

    def approve(self, request_id: str) -> Pairing:
        found = self._waiting_request(request_id)
        stamp = _iso(self.clock())
        pairing = Pairing(
            id=found.id, product=found.product, origin=found.origin, label=found.label,
            verifier=found.verifier, createdAt=stamp, approvedAt=stamp,
        )
        self._make_room(found.product)
        self._pairings[pairing.id] = pairing
        self._save()
        found.state = APPROVED
        log.info(
            "fiscal pairing %s approved on the manager page: %s from %s (label %r)",
            pairing.id, pairing.product, pairing.origin, pairing.label,
        )
        return pairing

    def refuse(self, request_id: str) -> None:
        found = self._waiting_request(request_id)
        found.state = REFUSED
        log.info("fiscal pairing request %s refused on the manager page (%s from %s)",
                 found.id, found.product, found.origin)

    def pairings(self) -> list[dict]:
        return [p.public() for p in self._pairings.values()]

    def revoke(self, pairing_id: str) -> bool:
        """Remove a pairing; PairingRefused(500) when the file cannot be written.

        On a failed write the pairing is put back, so what the manager checks
        is what it would load after a restart.
        """
        gone = self._pairings.pop(pairing_id, None)
        if gone is None:
            return False
        if not self._save():
            self._pairings[gone.id] = gone
            raise PairingRefused(500, SAVE_FAILED)
        log.info("fiscal pairing %s revoked on the manager page (%s from %s)",
                 gone.id, gone.product, gone.origin)
        return True

    def forget_product(self, product: Optional[str] = None) -> int:
        """Remove every pairing of a product (all of them for None)."""
        gone = [p for p in self._pairings.values() if product is None or p.product == product]
        if not gone:
            return 0
        for p in gone:
            del self._pairings[p.id]
        if not self._save():
            self._pairings.update((p.id, p) for p in gone)
            raise PairingRefused(500, SAVE_FAILED)
        log.info("fiscal pairings removed: %d (%s)", len(gone), product or "all products")
        return len(gone)

    # ---- the check on every guarded call --------------------------------

    def check(self, header: Optional[str], product: str, origin: Optional[str]) -> Verdict:
        """Whether this call carries a pairing of this product and this page.

        The secret is compared in constant time and never logged; the reason
        says which part failed, for the log line of the refusal.
        """
        if not header:
            return Verdict(REQUIRED, "no pairing header")
        pairing_id, _, secret = header.partition(".")
        if not _ID.fullmatch(pairing_id) or not _SECRET.fullmatch(secret):
            return Verdict(REQUIRED, "malformed pairing header")
        pairing = self._pairings.get(pairing_id)
        if pairing is None:
            return Verdict(UNKNOWN, "unknown pairing", pairing_id)
        if pairing.product != product:
            return Verdict(UNKNOWN, f"pairing is for {pairing.product}", pairing_id)
        if origin is None:
            return Verdict(REQUIRED, "no Origin on the call", pairing_id)
        if origin != pairing.origin:
            return Verdict(REQUIRED, f"pairing was made from {pairing.origin}", pairing_id)
        if not hmac.compare_digest(verifier_of(secret), pairing.verifier):
            return Verdict(UNKNOWN, "secret does not match", pairing_id)
        pairing.lastUsedAt = _iso(self.clock())
        self._save()
        return Verdict(None, "paired", pairing_id)

    # ---- inside ---------------------------------------------------------

    def _waiting_request(self, request_id: str) -> _Request:
        self._prune()
        found = self._requests.get(request_id)
        if found is None or found.state != PENDING:
            raise PairingRefused(404, {
                "code": "fiscal_pairing_request_gone",
                "message": "Запит не знайдено або його час вичерпано.",
            })
        return found

    def _prune(self) -> None:
        """Expire requests past their time; forget them a while later.

        An expired request is kept for another TTL so the page that made it is
        told «expired», not «unknown».
        """
        now = self.clock()
        for r in list(self._requests.values()):
            if r.state == PENDING and now >= r.expires_at:
                r.state = EXPIRED
            if now >= r.expires_at + PENDING_TTL_S:
                del self._requests[r.id]

    def _make_room_for_page(self, origin: str) -> None:
        """Retire this page's oldest waiting requests past its share of the queue."""
        own = sorted(
            (r for r in self._requests.values() if r.state == PENDING and r.origin == origin),
            key=lambda r: r.expires_at,
        )
        for old in own[: max(0, len(own) - MAX_PENDING_PER_PAGE + 1)]:
            old.state = EXPIRED
            log.info("fiscal pairing request %s (%s) replaced by a newer one from %s", old.id, old.product, origin)

    def _make_room(self, product: str) -> None:
        own = [p for p in self._pairings.values() if p.product == product]
        if len(own) < MAX_PAIRINGS_PER_PRODUCT:
            return
        oldest = min(own, key=lambda p: p.lastUsedAt or p.approvedAt)
        del self._pairings[oldest.id]
        log.warning(
            "fiscal pairing %s (%s from %s, label %r) removed: %d pairings is the cap per product",
            oldest.id, oldest.product, oldest.origin, oldest.label, MAX_PAIRINGS_PER_PRODUCT,
        )

    def _load(self) -> dict[str, Pairing]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            rows = raw["pairings"]
            loaded = {row["id"]: Pairing(**row) for row in rows}
        except FileNotFoundError:
            return {}
        except (OSError, ValueError, KeyError, TypeError) as e:
            log.warning("fiscal pairings file %s could not be read (%r); starting with none", self.path, e)
            return {}
        return {
            pid: p for pid, p in loaded.items()
            if isinstance(pid, str) and _ID.fullmatch(pid) and isinstance(p.verifier, str)
            and _VERIFIER.fullmatch(p.verifier)
        }

    def _save(self) -> bool:
        """Write the pairings readable by this user only, replacing the file whole.

        False when the file could not be written; the caller decides what that means.
        """
        body = json.dumps({"pairings": [asdict(p) for p in self._pairings.values()]}, ensure_ascii=False)
        tmp = self.path.with_name(self.path.name + ".tmp")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(body)
            os.replace(tmp, self.path)
        except OSError as e:
            log.warning("fiscal pairings could not be saved to %s: %r", self.path, e)
            return False
        return True


def verifier_of(secret: str) -> str:
    """The verifier the app sends for a secret: SHA-256, lowercase hex."""
    return hashlib.sha256(secret.encode("ascii")).hexdigest()


def _clean_label(label: object) -> str:
    text = label if isinstance(label, str) else ""
    text = "".join(ch for ch in text if ch.isprintable()).strip()
    return text[:LABEL_MAX]


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat(timespec="seconds")
