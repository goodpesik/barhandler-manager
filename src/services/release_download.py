"""Get a release file the update paths may install: always named by a manifest
verified just now, always checked against that manifest before it is handed
back.

Order, every time:
1. download `<channel>/manifest.json` + `.sig` and verify them with
   release_verify (trusted key, product/channel, version strictly newer than
   the installed one or a signed rollback above the floor, sequence not
   below the last accepted one);
2. a cached copy of the file is used only when it still matches the size and
   SHA-256 of THAT manifest; a changed or stale copy is downloaded again;
3. a download goes to a part file of its own (unique name, created
   exclusively, owner-only), may not grow past the manifest size, and replaces
   the cached file only after it verified; two downloads never share bytes.

The folder is created owner-only and symbolic links are refused everywhere
(the folder, the cached file, the part file), so nothing is read or written
through a link. Callers check the file again right before they use it
(`recheck` before a run, `open_verified` to serve the checked handle).

Any failure raises release_verify.ReleaseRejected (logged at warning with its
reason) and leaves no unverified file under the final name. Callers run or
offer the returned path only; nothing here executes anything.
"""

from __future__ import annotations

import asyncio
import functools
import logging
import os
import tempfile
import time
from pathlib import Path
from typing import BinaryIO, Mapping, Optional

from src import release_verify
from src.release_verify import ReleaseRejected
from src.services import update_check

logger = logging.getLogger("release_download")

# Key of verified_manifest's result holding the SHA-256 of the manifest bytes.
MANIFEST_SHA256 = "manifest_sha256"

_DOWNLOAD_TIMEOUT_SECONDS = 30 * 60
_CHUNK_BYTES = 1024 * 1024
# Do not follow a symbolic link when opening (absent on Windows, where
# _refuse_symlink stands alone).
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_BINARY = getattr(os, "O_BINARY", 0)
# A part file older than this belongs to no running download (each one ends
# within _DOWNLOAD_TIMEOUT_SECONDS) and is swept away.
_STALE_PART_SECONDS = 60 * 60


async def verified_manifest(
    installed_version: str,
    *,
    min_sequence: int = 0,
    keys: Optional[Mapping[str, str]] = None,
    downloads_base: str = release_verify.DOWNLOADS_BASE,
    channel: str = release_verify.CHANNEL,
) -> dict:
    """A freshly downloaded manifest that passed every acceptance rule for
    installing over `installed_version`, with the SHA-256 of its exact bytes
    under MANIFEST_SHA256. A beta machine reads beta and stable and gets the
    highest installable version; the manifest's own `channel` says which one
    it came from."""
    if keys is None:
        from src.release_keys import TRUSTED_KEYS as keys
    loop = asyncio.get_running_loop()
    accepted, digests, reasons = [], {}, []
    for source in update_check.channel_sources(channel):
        fetched = await update_check.fetch_signed_manifest(downloads_base, source)
        if fetched is None:
            reasons.append(f"{source} release manifest could not be downloaded")
            continue
        check = functools.partial(
            release_verify.verify_manifest, *fetched, keys,
            channel=source, installed_version=installed_version, min_sequence=min_sequence,
        )
        try:
            manifest = await loop.run_in_executor(None, check)
        except ReleaseRejected as e:
            reasons.append(str(e))
            continue
        accepted.append(manifest)
        # Not a signed field: the digest of the bytes just verified, which
        # the update route pins for the installer (BHM_EXPECT_MANIFEST_SHA256).
        digests[id(manifest)] = release_verify.manifest_digest(fetched[0])
    chosen = update_check.pick_manifest(accepted, installed_version, min_sequence)
    if chosen is None:
        reason = "; ".join(reasons) or "no release manifest accepted"
        logger.warning("release update refused: %s", reason)
        raise ReleaseRejected(reason)
    return {**chosen, MANIFEST_SHA256: digests[id(chosen)]}


def _refuse_symlink(path: Path) -> None:
    if path.is_symlink():
        reason = f"{path.name}: is a symbolic link"
        logger.warning("release file refused: %s", reason)
        raise ReleaseRejected(reason)


def _prepare_dir(dest_dir: Path) -> None:
    """Create `dest_dir` owner-only; refuse it when it is a symbolic link."""
    _refuse_symlink(dest_dir)
    try:
        dest_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        _refuse_symlink(dest_dir)
        if os.name != "nt":
            os.chmod(dest_dir, 0o700)
    except OSError as e:
        reason = f"{dest_dir.name}: cannot prepare the folder ({type(e).__name__})"
        logger.warning("release file refused: %s", reason)
        raise ReleaseRejected(reason) from None


def _open_verified(path: Path, entry: Mapping, name: str) -> BinaryIO:
    _refuse_symlink(path)
    try:
        fd = os.open(path, os.O_RDONLY | _O_NOFOLLOW | _O_BINARY)
    except OSError as e:
        reason = f"{name}: cannot open the file ({type(e).__name__})"
        logger.warning("release file refused: %s", reason)
        raise ReleaseRejected(reason) from None
    f = os.fdopen(fd, "rb")
    try:
        release_verify.verify_open_file(f, entry, name)
    except BaseException:
        f.close()
        raise
    return f


async def open_verified(path: Path, entry: Mapping, name: str) -> BinaryIO:
    """`path` opened without following a link and checked against `entry`
    through that handle. The handle (at offset 0) holds exactly the verified
    bytes even when the name is replaced afterwards; the caller closes it."""
    return await asyncio.get_running_loop().run_in_executor(
        None, _open_verified, path, entry, name,
    )


async def recheck(path: Path, entry: Mapping, name: str) -> None:
    """Check `path` against `entry` once more, right before it is used."""
    (await open_verified(path, entry, name)).close()


async def _verify_written(out: BinaryIO, entry: Mapping, name: str) -> None:
    out.flush()
    await asyncio.get_running_loop().run_in_executor(
        None, release_verify.verify_open_file, out, entry, name,
    )


async def write_capped(chunks, out: BinaryIO, max_bytes: int) -> None:
    """Write the async iterable `chunks` to the open file `out`; refuse as
    soon as the total passes `max_bytes` (a file larger than the manifest
    says)."""
    written = 0
    async for chunk in chunks:
        written += len(chunk)
        if written > max_bytes:
            raise ReleaseRejected(f"download is larger than the manifest size {max_bytes}")
        out.write(chunk)


async def download(url: str, out: BinaryIO, max_bytes: int) -> None:
    """Stream `url` into the open file `out`; refuse a non-200 answer or a
    body larger than `max_bytes`. Raises ReleaseRejected on any failure."""
    try:
        import aiohttp
    except ImportError:
        raise ReleaseRejected("aiohttp is not installed, cannot download the release") from None
    name = url.rsplit("/", 1)[-1]
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(
                url, timeout=aiohttp.ClientTimeout(total=_DOWNLOAD_TIMEOUT_SECONDS),
            ) as resp:
                if resp.status != 200:
                    raise ReleaseRejected(f"{name}: download returned {resp.status}")
                await write_capped(resp.content.iter_chunked(_CHUNK_BYTES), out, max_bytes)
    except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
        raise ReleaseRejected(f"{name}: download failed ({type(e).__name__})") from None


async def verified_file(
    manifest: dict,
    name: str,
    dest_dir: Path,
    *,
    downloads_base: str = release_verify.DOWNLOADS_BASE,
) -> Path:
    """`dest_dir/name`, guaranteed to match the manifest entry of `name`."""
    entry = release_verify.file_entry(manifest, name)
    target = dest_dir / name
    _prepare_dir(dest_dir)
    _sweep_stale_parts(dest_dir)
    if target.is_symlink() or target.exists():
        try:
            await recheck(target, entry, name)
            return target
        except ReleaseRejected:
            logger.warning("release file %s: cached copy does not match manifest %s, downloading again",
                           name, manifest["version"])
            try:
                target.unlink(missing_ok=True)  # a link itself is removed, never its target
            except OSError:
                pass  # replaced below; until then it is never handed out unverified
    part: Optional[Path] = None
    try:
        # Unique name, O_EXCL and owner-only: no other download (and no
        # planted link) can write into the bytes verified below.
        fd, part_name = tempfile.mkstemp(prefix=f"{name}.", suffix=".part", dir=dest_dir)
        part = Path(part_name)
        with os.fdopen(fd, "w+b") as out:
            await download(f"{downloads_base.rstrip('/')}/{entry['path']}", out, entry["size"])
            await _verify_written(out, entry, name)
        # Closed first: Windows refuses to rename an open file.
        os.replace(part, target)
    except ReleaseRejected as e:
        logger.warning("release file %s refused: %s", name, e)
        _discard(part)
        raise
    except OSError as e:
        _discard(part)
        reason = f"{name}: cannot store the download ({type(e).__name__})"
        logger.warning("release file refused: %s", reason)
        raise ReleaseRejected(reason) from None
    except BaseException:
        # Cancelled (or any other exit): the unique part file is never reused,
        # so it must not stay behind.
        _discard(part)
        raise
    return target


def _sweep_stale_parts(dest_dir: Path) -> None:
    """Remove part files left by downloads that ended without cleaning up
    (a killed process); a running download's part file is never this old."""
    cutoff = time.time() - _STALE_PART_SECONDS
    try:
        parts = list(dest_dir.glob("*.part"))
    except OSError:
        return
    for part in parts:
        try:
            if not part.is_symlink() and part.stat().st_mtime >= cutoff:
                continue
            part.unlink()
            logger.info("stale part file %s removed", part.name)
        except OSError:
            pass  # a leftover part file is never handed out


def _discard(part: Optional[Path]) -> None:
    if part is None:
        return
    try:
        part.unlink(missing_ok=True)
    except OSError:
        pass  # a leftover part file is never handed out
