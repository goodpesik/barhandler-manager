"""Get a release file the update paths may install: always named by a manifest
verified just now, always checked against that manifest before it is handed
back.

Order, every time:
1. download `stable/manifest.json` + `.sig` and verify them with
   release_verify (trusted key, product/channel, version strictly newer than
   the installed one, sequence not below the last accepted one);
2. a cached copy of the file is used only when it still matches the size and
   SHA-256 of THAT manifest; a changed or stale copy is downloaded again;
3. a download goes to `<name>.part`, may not grow past the manifest size,
   and replaces the cached file only after it verified.

Any failure raises release_verify.ReleaseRejected (logged at warning with its
reason) and leaves no unverified file under the final name. Callers run or
offer the returned path only; nothing here executes anything.
"""

from __future__ import annotations

import asyncio
import functools
import logging
import os
from pathlib import Path
from typing import Mapping, Optional

from src import release_verify
from src.release_verify import ReleaseRejected
from src.services import update_check

logger = logging.getLogger("release_download")

_DOWNLOAD_TIMEOUT_SECONDS = 30 * 60
_CHUNK_BYTES = 1024 * 1024


async def verified_manifest(
    installed_version: str,
    *,
    min_sequence: int = 0,
    keys: Optional[Mapping[str, str]] = None,
    downloads_base: str = release_verify.DOWNLOADS_BASE,
    channel: str = release_verify.CHANNEL,
) -> dict:
    """A freshly downloaded manifest that passed every acceptance rule for
    installing over `installed_version`."""
    if keys is None:
        from src.release_keys import TRUSTED_KEYS as keys
    fetched = await update_check.fetch_signed_manifest(downloads_base, channel)
    if fetched is None:
        reason = "release manifest could not be downloaded"
        logger.warning("release update refused: %s", reason)
        raise ReleaseRejected(reason)
    check = functools.partial(
        release_verify.verify_manifest, *fetched, keys,
        channel=channel, installed_version=installed_version, min_sequence=min_sequence,
    )
    return await asyncio.get_running_loop().run_in_executor(None, check)


async def _verify(path: Path, entry: Mapping, name: str) -> None:
    await asyncio.get_running_loop().run_in_executor(
        None, release_verify.verify_file, path, entry, name,
    )


async def write_capped(chunks, dest: Path, max_bytes: int) -> None:
    """Write the async iterable `chunks` to `dest`; refuse as soon as the
    total passes `max_bytes` (a file larger than the manifest says)."""
    written = 0
    with dest.open("wb") as f:
        async for chunk in chunks:
            written += len(chunk)
            if written > max_bytes:
                raise ReleaseRejected(f"{dest.name}: download is larger than the manifest size {max_bytes}")
            f.write(chunk)


async def download(url: str, dest: Path, max_bytes: int) -> None:
    """Stream `url` into `dest`; refuse a non-200 answer or a body larger than
    `max_bytes`. Raises ReleaseRejected on any failure."""
    try:
        import aiohttp
    except ImportError:
        raise ReleaseRejected("aiohttp is not installed, cannot download the release") from None
    name = dest.name
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(
                url, timeout=aiohttp.ClientTimeout(total=_DOWNLOAD_TIMEOUT_SECONDS),
            ) as resp:
                if resp.status != 200:
                    raise ReleaseRejected(f"{name}: download returned {resp.status}")
                await write_capped(resp.content.iter_chunked(_CHUNK_BYTES), dest, max_bytes)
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
    if target.exists():
        try:
            await _verify(target, entry, name)
            return target
        except ReleaseRejected:
            logger.warning("release file %s: cached copy does not match manifest %s, downloading again",
                           name, manifest["version"])
            try:
                target.unlink(missing_ok=True)
            except OSError:
                pass  # replaced below; until then it is never handed out unverified
    part = dest_dir / f"{name}.part"
    try:
        dest_dir.mkdir(parents=True, exist_ok=True)
        await download(f"{downloads_base.rstrip('/')}/{entry['path']}", part, entry["size"])
        await _verify(part, entry, name)
        os.replace(part, target)
    except ReleaseRejected as e:
        logger.warning("release file %s refused: %s", name, e)
        part.unlink(missing_ok=True)
        raise
    except OSError as e:
        part.unlink(missing_ok=True)
        reason = f"{name}: cannot store the download ({type(e).__name__})"
        logger.warning("release file refused: %s", reason)
        raise ReleaseRejected(reason) from None
    return target
