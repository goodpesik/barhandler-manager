"""Background poller that reads the signed release manifest of Device
Handler from our own storage, verifies it, caches the result, and exposes a
tiny sync API the routes layer reads on each /health or /version call.

Source: `<DOWNLOADS_BASE>/<channel>/manifest.json` + `manifest.json.sig`
(default https://downloads.barhandler.com/device-handler/stable/...). The
manifest is trusted only after src/release_verify.py accepts it: valid
ed25519 signature under a key of src/release_keys.py, right product and
channel, sequence not lower than the last accepted one. The accepted
sequence is persisted next to the config so a replayed old manifest stays
rejected after a restart. Verification runs in a thread executor so the
event loop never blocks on it.

Why a background poller:
- The dashboard polls /health every 2 s; the frontend pings the manager
  on a similar cadence to know if it's up. Hitting the network on every
  request would add latency to a hot path.
- Once an hour is plenty — operators don't need second-level freshness.
- One check on startup so the first response already has the info.

Failure modes (fail closed):
- Storage unreachable / non-200 / rejected manifest → the last accepted
  values (if any) stay; with none, latest_version stays None and
  has_update is False. Every rejection is logged at warning with its
  reason.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Mapping, Optional

from src import release_verify
from src.release_verify import ReleaseRejected, is_newer, parse_version as _parse_version

_POLL_INTERVAL_SECONDS = 60 * 60  # 1 hour
_REQUEST_TIMEOUT_SECONDS = 10
_MAX_MANIFEST_BYTES = 256 * 1024

logger = logging.getLogger("update_check")

__all__ = ["UpdateChecker", "is_newer", "manifest_url", "default_state_path"]


def _strip_v(tag: str) -> str:
    """`v0.3.28` → `0.3.28`. Idempotent."""
    return tag[1:] if tag.startswith("v") else tag


def manifest_url(downloads_base: str, channel: str) -> str:
    return f"{downloads_base.rstrip('/')}/{channel}/manifest.json"


def default_state_path() -> Path:
    from src.config import APP_DIR

    return APP_DIR / "update_state.json"


def load_sequence(path: Optional[Path]) -> int:
    """Last accepted manifest sequence; 0 when none was stored yet."""
    if path is None or not path.exists():
        return 0
    try:
        value = json.loads(path.read_text(encoding="utf-8")).get("sequence", 0)
    except (OSError, ValueError, AttributeError) as e:
        logger.warning("update check: stored sequence unreadable (%s), starting from 0", type(e).__name__)
        return 0
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def save_sequence(path: Optional[Path], sequence: int) -> None:
    if path is None:
        return
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.write_text(json.dumps({"sequence": sequence}), encoding="utf-8")
        os.replace(tmp, path)
    except OSError as e:
        logger.warning("update check: cannot store manifest sequence (%s)", type(e).__name__)


class UpdateChecker:
    """Periodic signed-manifest poller. Drive lifecycle from FastAPI lifespan:

        checker = UpdateChecker(current_version="0.3.0")
        asyncio.create_task(checker.run_forever())
        ...
        await checker.stop()

    `verified_manifest` holds the last accepted manifest (files with their
    immutable paths, sizes and SHA-256) for the update paths to use.
    """

    def __init__(
        self,
        current_version: str,
        *,
        downloads_base: str = release_verify.DOWNLOADS_BASE,
        channel: str = release_verify.CHANNEL,
        keys: Optional[Mapping[str, str]] = None,
        state_path: Optional[Path] = None,
    ) -> None:
        if keys is None:
            from src.release_keys import TRUSTED_KEYS as keys
        self.current_version = current_version
        self.downloads_base = downloads_base.rstrip("/")
        self.channel = channel
        self._keys = keys
        self._state_path = state_path
        self.last_sequence = load_sequence(state_path)
        self.verified_manifest: Optional[dict] = None
        self.latest_version: Optional[str] = None
        self.release_url: Optional[str] = None
        self.release_published_at: Optional[str] = None
        self.checked_at: Optional[str] = None
        self._stop = asyncio.Event()

    @property
    def has_update(self) -> bool:
        if not self.latest_version:
            return False
        return is_newer(self.latest_version, self.current_version)

    def snapshot(self) -> dict:
        """Return the cached release info as a dict ready to splice into
        /health or /version responses. All keys present even when we
        haven't checked yet so the frontend can rely on the shape."""
        return {
            "version": self.current_version,
            "latest_version": self.latest_version,
            "has_update": self.has_update,
            "release_url": self.release_url,
            "release_published_at": self.release_published_at,
            "checked_at": self.checked_at,
        }

    def verify(self, manifest_bytes: bytes, sig_bytes: bytes) -> dict:
        """Pure CPU work, safe for a worker thread: the acceptance rules of
        release_verify against the last accepted sequence."""
        return release_verify.verify_manifest(
            manifest_bytes, sig_bytes, self._keys,
            channel=self.channel, min_sequence=self.last_sequence,
        )

    def apply(self, manifest: dict) -> None:
        """Adopt an accepted manifest and persist its sequence."""
        self.verified_manifest = manifest
        self.latest_version = manifest["version"]
        self.release_url = manifest.get("notes_url")
        self.release_published_at = manifest.get("published_at")
        self.checked_at = datetime.now(timezone.utc).isoformat()
        if manifest["sequence"] > self.last_sequence:
            self.last_sequence = manifest["sequence"]
            save_sequence(self._state_path, self.last_sequence)
        if self.has_update:
            logger.info(
                "update available: current=%s latest=%s url=%s",
                self.current_version, self.latest_version, self.release_url,
            )

    async def _fetch(self) -> Optional[tuple[bytes, bytes]]:
        """(manifest bytes, signature bytes), or None on any network failure."""
        try:
            import aiohttp
        except ImportError:
            logger.debug("aiohttp not installed; update check skipped")
            return None
        url = manifest_url(self.downloads_base, self.channel)
        bodies = []
        try:
            async with aiohttp.ClientSession() as session:
                for target in (url, url + ".sig"):
                    async with session.get(
                        target,
                        timeout=aiohttp.ClientTimeout(total=_REQUEST_TIMEOUT_SECONDS),
                    ) as resp:
                        if resp.status != 200:
                            logger.warning(
                                "update check: %s returned %d", target.rsplit("/", 1)[-1], resp.status,
                            )
                            return None
                        body = await resp.content.read(_MAX_MANIFEST_BYTES + 1)
                        if len(body) > _MAX_MANIFEST_BYTES:
                            logger.warning("update check: manifest rejected: response too large")
                            return None
                        bodies.append(body)
        except Exception as e:
            logger.warning("update check failed: %r", e)
            return None
        return bodies[0], bodies[1]

    async def check_once(self) -> None:
        """One-shot manifest poll. Updates internal state only when the
        manifest is accepted; leaves prior state untouched on any failure."""
        fetched = await self._fetch()
        if fetched is None:
            return
        loop = asyncio.get_running_loop()
        try:
            manifest = await loop.run_in_executor(None, self.verify, *fetched)
        except ReleaseRejected:
            return  # already logged with its reason by release_verify
        self.apply(manifest)

    async def run_forever(self) -> None:
        """Initial check immediately, then sleep+check on the interval.
        Resilient to errors: every failure is logged, never raises."""
        try:
            await self.check_once()
        except Exception as e:
            logger.warning("update check: initial probe crashed: %r", e)
        while not self._stop.is_set():
            try:
                await asyncio.wait_for(
                    self._stop.wait(), timeout=_POLL_INTERVAL_SECONDS,
                )
            except asyncio.TimeoutError:
                pass
            if self._stop.is_set():
                break
            try:
                await self.check_once()
            except Exception as e:
                logger.warning("update check: periodic probe crashed: %r", e)

    async def stop(self) -> None:
        self._stop.set()
