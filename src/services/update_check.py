"""Background poller that reads the signed release manifest of Device
Handler from our own storage, verifies it, caches the result, and exposes a
tiny sync API the routes layer reads on each /health or /version call.

Source: `<DOWNLOADS_BASE>/<channel>/manifest.json` + `manifest.json.sig`
(default https://downloads.barhandler.com/device-handler/stable/...). The
channel is `stable` unless this machine is switched to `beta` (env
BHM_CHANNEL, else `release_channel` in config.yaml; see configured_channel).
A stable machine reads only stable/. A beta machine reads beta/ AND stable/,
each manifest verified against its own channel, and offers the highest
acceptable version (pick_manifest), so it also gets a stable release newer
than the last beta. One sequence floor serves both channels: sequences are
the signing time, so they grow across channels too. The
manifest is trusted only after src/release_verify.py accepts it: valid
ed25519 signature under a key of src/release_keys.py, right product and
channel, sequence not lower than the last accepted one. A signed rollback
manifest (`"rollback": true`, lower version, sequence above the floor) is
offered as an update too; see release_verify.version_rejection. The accepted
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

CHANNEL_ENV = "BHM_CHANNEL"
CHANNEL_CONFIG_KEY = "release_channel"

__all__ = [
    "UpdateChecker", "is_newer", "manifest_url", "default_state_path", "read_capped",
    "configured_channel", "channel_sources", "pick_manifest",
    "fetch_signed_manifest", "save_pending_install", "promote_pending_install",
]


def _strip_v(tag: str) -> str:
    """`v0.3.28` → `0.3.28`. Idempotent."""
    return tag[1:] if tag.startswith("v") else tag


def manifest_url(downloads_base: str, channel: str) -> str:
    return f"{downloads_base.rstrip('/')}/{channel}/manifest.json"


def default_state_path() -> Path:
    from src.config import APP_DIR

    return APP_DIR / "update_state.json"


def configured_channel(config: Optional[Mapping] = None, environ: Optional[Mapping[str, str]] = None) -> str:
    """The release channel this machine follows: env BHM_CHANNEL when set,
    else `release_channel` in config.yaml, else stable. Only `stable` and
    `beta` are honoured; any other value means stable (warning logged)."""
    environ = os.environ if environ is None else environ
    value = environ.get(CHANNEL_ENV, "")
    if not value.strip():
        if config is None:
            from src.config import load_config

            config = load_config()
        value = config.get(CHANNEL_CONFIG_KEY) or ""
    return release_verify.normalize_channel(value if isinstance(value, str) else str(value))


def channel_sources(channel: str) -> tuple[str, ...]:
    """The channel manifests a machine on `channel` reads: beta reads beta
    and stable, stable reads only stable."""
    if channel == release_verify.BETA_CHANNEL:
        return (release_verify.BETA_CHANNEL, release_verify.CHANNEL)
    return (release_verify.CHANNEL,)


def pick_manifest(manifests: list, installed_version: str, min_sequence: int) -> Optional[dict]:
    """Of several accepted manifests (one per channel read), the one to
    offer: an installable one before one that is not, then the highest
    version, then the highest sequence. None for an empty list."""
    if not manifests:
        return None

    def rank(doc: Mapping) -> tuple:
        installable = release_verify.version_rejection(
            doc, installed_version=installed_version, min_sequence=min_sequence,
        ) is None
        return (installable, release_verify.parse_version(doc["version"]), doc["sequence"])

    return max(manifests, key=rank)


def _mirror_path(path: Path) -> Path:
    return path.with_name(path.name + ".bak")


def _read_sequence_file(path: Path) -> Optional[int]:
    """The stored sequence, or None when the file is missing or unusable
    (logged at warning with the reason)."""
    if not path.exists():
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8")).get("sequence")
    except (OSError, ValueError, AttributeError, RecursionError) as e:
        logger.warning("update check: %s unreadable (%s), ignoring it", path.name, type(e).__name__)
        return None
    if not (isinstance(value, int) and not isinstance(value, bool) and value >= 0):
        logger.warning("update check: %s holds no valid sequence, ignoring it", path.name)
        return None
    return value


def load_sequence(path: Optional[Path]) -> int:
    """Last accepted manifest sequence; 0 when none was stored yet.

    The sequence is kept in two files (the state file and a `.bak` mirror)
    and the higher readable one wins, so one corrupt or stale file never
    lowers the floor. Only when both are unusable does the floor fall back
    to 0, with a warning: refusing every manifest instead would block
    updates on that machine forever, and the install/update paths still
    refuse any version not newer than the installed one."""
    if path is None:
        return 0
    primary, mirror = _read_sequence_file(path), _read_sequence_file(_mirror_path(path))
    stored = [v for v in (primary, mirror) if v is not None]
    if not stored:
        if path.exists() or _mirror_path(path).exists():
            logger.warning("update check: no usable stored sequence, rollback floor starts from 0")
        return 0
    winner = max(stored)
    if primary != mirror:
        # Repair the missing, corrupt or stale copy now instead of waiting
        # for the next higher sequence.
        logger.warning("update check: stored sequence copies disagree, rewriting both with %d", winner)
        save_sequence(path, winner)
    return winner


def _fsync_dir(directory: Path) -> None:
    """Make a rename in `directory` durable where the OS allows it; Windows
    cannot open a directory for fsync, so it is skipped there."""
    if os.name == "nt":
        return
    try:
        fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _write_json(target: Path, doc: dict) -> bool:
    """Write `doc` to `target` through a fsynced temp file and a rename;
    False (logged at warning) when the write failed."""
    tmp = target.with_name(target.name + ".tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(json.dumps(doc))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, target)
        _fsync_dir(target.parent)
        return True
    except OSError as e:
        logger.warning("update check: cannot write %s (%s)", target.name, type(e).__name__)
        return False


def save_sequence(path: Optional[Path], sequence: int) -> bool:
    """Write the sequence to the state file and its mirror; True when at
    least one write landed."""
    if path is None:
        return True
    results = [_write_json(target, {"sequence": sequence}) for target in (path, _mirror_path(path))]
    return any(results)


def _pending_path(path: Path) -> Path:
    return path.with_name("update_pending.json")


def save_pending_install(path: Optional[Path], sequence: int, version: str) -> None:
    """Remember the sequence and version of a verified manifest whose install
    is about to start. The floor itself is not raised here: a failed install
    must still be able to retry the same signed rollback (sequence strictly
    above the floor). promote_pending_install raises it once that version
    actually runs."""
    if path is not None:
        _write_json(_pending_path(path), {"sequence": sequence, "version": version})


def promote_pending_install(path: Optional[Path], current_version: str, floor: int) -> int:
    """The floor after a finished install: when the pending install recorded
    by save_pending_install is the version now running, its sequence becomes
    the stored floor at once, without waiting for the network, so a stale or
    replayed manifest between the old floor and that sequence is refused from
    the first check. Otherwise (no record, or the install did not finish) the
    floor stays as it is and the record is kept for a retry."""
    if path is None:
        return floor
    pending = _pending_path(path)
    try:
        doc = json.loads(pending.read_text(encoding="utf-8"))
        sequence, version = doc["sequence"], doc["version"]
    except FileNotFoundError:
        return floor
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError) as e:
        logger.warning("update check: %s unreadable (%s), ignoring it", pending.name, type(e).__name__)
        return floor
    if not (isinstance(sequence, int) and not isinstance(sequence, bool) and isinstance(version, str)):
        logger.warning("update check: %s holds no valid install record, ignoring it", pending.name)
        return floor
    if version != current_version:
        return floor
    if sequence > floor and save_sequence(path, sequence):
        logger.info("update check: install of %s finished, floor raised to %d", version, sequence)
        floor = sequence
    if sequence <= floor:
        try:
            pending.unlink()
        except OSError as e:
            logger.warning("update check: cannot remove %s (%s)", pending.name, type(e).__name__)
    return floor


async def read_capped(stream, cap: int) -> Optional[bytes]:
    """Read `stream` (aiohttp StreamReader-like: `read(n)` returns up to n
    bytes, b"" at EOF) to the end; None as soon as it exceeds `cap` bytes."""
    parts, total = [], 0
    while True:
        chunk = await stream.read(cap + 1 - total)
        if not chunk:
            return b"".join(parts)
        total += len(chunk)
        if total > cap:
            return None
        parts.append(chunk)


async def fetch_signed_manifest(downloads_base: str, channel: str) -> Optional[tuple[bytes, bytes]]:
    """Download `<channel>/manifest.json` and its `.sig` from `downloads_base`:
    (manifest bytes, signature bytes), or None on any network failure (logged
    at warning). Nothing is verified here; callers run release_verify."""
    try:
        import aiohttp
    except ImportError:
        logger.debug("aiohttp not installed; manifest download skipped")
        return None
    url = manifest_url(downloads_base, channel)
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
                    body = await read_capped(resp.content, _MAX_MANIFEST_BYTES)
                    if body is None:
                        logger.warning(
                            "update check: %s rejected: response larger than %d bytes",
                            target.rsplit("/", 1)[-1], _MAX_MANIFEST_BYTES,
                        )
                        return None
                    bodies.append(body)
    except Exception as e:
        logger.warning("update check failed: %r", e)
        return None
    return bodies[0], bodies[1]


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
        self.last_sequence = promote_pending_install(
            state_path, current_version, load_sequence(state_path),
        )
        self._stored_sequence = self.last_sequence
        self.verified_manifest: Optional[dict] = None
        self.latest_version: Optional[str] = None
        self.release_url: Optional[str] = None
        self.release_published_at: Optional[str] = None
        self.checked_at: Optional[str] = None
        # channel -> sequence of the last manifest refused as older than the
        # floor, so a stale manifest is reported once, not on every poll.
        self._stale_noted: dict = {}
        self._stop = asyncio.Event()

    @property
    def has_update(self) -> bool:
        if not self.latest_version:
            return False
        if self.verified_manifest is None:
            return is_newer(self.latest_version, self.current_version)
        # The same decision the install path makes: newer, or a signed
        # rollback above the floor.
        return release_verify.version_rejection(
            self.verified_manifest, installed_version=self.current_version,
            min_sequence=self.last_sequence,
        ) is None

    def _is_rollback_offer(self, manifest: dict) -> bool:
        return release_verify.rollback_allowed(manifest, self.current_version, self.last_sequence)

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

    def verify(
        self, manifest_bytes: bytes, sig_bytes: bytes, channel: Optional[str] = None,
        min_sequence: Optional[int] = None,
    ) -> dict:
        """Pure CPU work, safe for a worker thread: the acceptance rules of
        release_verify for `channel` (default: the followed one) against
        `min_sequence` (default: the last accepted sequence)."""
        return release_verify.verify_manifest(
            manifest_bytes, sig_bytes, self._keys, channel=channel or self.channel,
            min_sequence=self.last_sequence if min_sequence is None else min_sequence,
        )

    def _below_floor(self, channel: str, manifest: Mapping) -> bool:
        """True when `manifest` is older than the sequence floor. Reported at
        warning once per channel and manifest sequence: on a beta machine the
        stable manifest stays below the floor until the next stable release,
        and the hourly poll must not repeat that every time."""
        reason = release_verify.version_rejection(manifest, min_sequence=self.last_sequence)
        if reason is None:
            self._stale_noted.pop(channel, None)
            return False
        if self._stale_noted.get(channel) != manifest["sequence"]:
            self._stale_noted[channel] = manifest["sequence"]
            logger.warning("update check: %s manifest skipped: %s", channel, reason)
        return True

    def apply(self, manifest: dict) -> None:
        """Adopt an accepted manifest and persist its sequence. A manifest
        older than the running version that is not a signed rollback (a beta
        machine whose other channel holds only an older stable) raises the
        floor but is not reported as the latest release: latest_version then
        stays the running version."""
        older = not self._is_rollback_offer(manifest) and is_newer(self.current_version, manifest["version"])
        self.verified_manifest = manifest
        self.latest_version = self.current_version if older else manifest["version"]
        self.release_url = None if older else manifest.get("notes_url")
        self.release_published_at = None if older else manifest.get("published_at")
        self.checked_at = datetime.now(timezone.utc).isoformat()
        if self._is_rollback_offer(manifest):
            # The floor stays where it is until the rollback is installed:
            # the install path needs "sequence strictly above the floor" too.
            # note_install_started records the sequence when the install
            # starts, and the restarted older version raises the floor to it
            # before its first check (promote_pending_install).
            logger.info(
                "rollback offered: current=%s target=%s sequence=%s",
                self.current_version, manifest["version"], manifest["sequence"],
            )
            return
        # The in-memory floor only rises; a failed save is retried on the
        # next accepted manifest so the stored floor catches up.
        self.last_sequence = max(self.last_sequence, manifest["sequence"])
        if self.last_sequence > self._stored_sequence and save_sequence(self._state_path, self.last_sequence):
            self._stored_sequence = self.last_sequence
        if self.has_update:
            logger.info(
                "update available: current=%s latest=%s url=%s",
                self.current_version, self.latest_version, self.release_url,
            )

    def note_install_started(self, manifest: Mapping) -> None:
        """Record the verified manifest whose install is about to start; see
        save_pending_install and promote_pending_install."""
        save_pending_install(self._state_path, manifest["sequence"], manifest["version"])

    async def _fetch(self, channel: str) -> Optional[tuple[bytes, bytes]]:
        """(manifest bytes, signature bytes), or None on any network failure."""
        return await fetch_signed_manifest(self.downloads_base, channel)

    async def check_once(self) -> None:
        """One-shot manifest poll of every channel this machine reads.
        Updates internal state only when a manifest is accepted; leaves prior
        state untouched on any failure."""
        loop = asyncio.get_running_loop()
        accepted = []
        for channel in channel_sources(self.channel):
            fetched = await self._fetch(channel)
            if fetched is None:
                continue
            try:
                # The floor is checked below, so a stale manifest is
                # reported once instead of on every poll.
                manifest = await loop.run_in_executor(None, self.verify, *fetched, channel, 0)
            except ReleaseRejected:
                continue  # already logged with its reason by release_verify
            if not self._below_floor(channel, manifest):
                accepted.append(manifest)
        manifest = pick_manifest(accepted, self.current_version, self.last_sequence)
        if manifest is not None:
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
