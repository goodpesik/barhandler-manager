"""Upload, roll back and prune Device Handler releases in our storage (CI only).

The builds live under the prefix `device-handler/` of the shared DigitalOcean
Spaces bucket (SPACES_BUCKET); other prefixes of that bucket belong to other
services. Every key this script writes, copies or deletes passes
`guard_key` / `guard_release_dir` first, so nothing outside `device-handler/`
can be touched, and deletes reach only `device-handler/releases/<X.Y.Z>/`.

Tooling: the AWS CLI that GitHub-hosted runners already carry (S3-compatible
endpoint https://<region>.digitaloceanspaces.com), driven through
subprocess; the public re-download check uses urllib. No pip packages here;
`republish` additionally needs `cryptography` (through release_manifest).

    python scripts/release_storage.py publish --version 3.0.0 \
        --dist dist/ --signed signed/ --notes notes/notes.html
    python scripts/release_storage.py republish --version 2.3.0
    python scripts/release_storage.py prune --keep 10 --protect 3.0.0

Environment: SPACES_BUCKET, SPACES_REGION, DOWNLOADS_BASE (public address of
the prefix), AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY (the Spaces key),
DH_SIGNING_KEY (republish only).

Publish order (clients only ever follow a signed manifest, and builds are
read from the immutable releases/<version>/ path it names):
  1. releases/<version>/: every file, its .sig, notes.html, then the
     manifest copy and its .sig (immutable Cache-Control);
  2. that release is downloaded again through the PUBLIC address and
     verified with src/release_verify.py; any mismatch stops here;
  3. stable/ aliases for download buttons and `curl | bash` (short cache);
  4. stable/manifest.json.sig, then stable/manifest.json, last.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Optional, Protocol

_REPO = Path(__file__).resolve().parent.parent
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from src import release_verify  # noqa: E402

logger = logging.getLogger("release_storage")

# The only bucket and prefix this script may write to (owner 05.12): a
# misconfigured SPACES_BUCKET / DOWNLOADS_BASE is refused before any call.
EXPECTED_BUCKET = "petshandler"
PREFIX = "device-handler/"
RELEASES = PREFIX + "releases/"
STABLE = PREFIX + "stable/"
MANIFEST = "manifest.json"
MANIFEST_SIG = "manifest.json.sig"
NOTES = "notes.html"
KEEP_VERSIONS = 10

IMMUTABLE = "public, max-age=31536000, immutable"
SHORT = "public, max-age=60"

# Latest-version copies for human download buttons and the bootstrap
# `curl | bash` / `irm | iex`; clients never install from these.
STABLE_ALIASES = (
    "install.sh", "install-android.sh", "install.ps1",
    "device-handler-setup.exe", "device-handler.exe",
    "device-handler-silicon.pkg", "device-handler-intel.pkg",
)

CONTENT_TYPES = {
    ".json": "application/json",
    ".sig": "application/json",
    ".html": "text/html; charset=utf-8",
    ".sh": "text/x-shellscript; charset=utf-8",
    ".ps1": "text/plain; charset=utf-8",
    ".gz": "application/gzip",
    ".zip": "application/zip",
}

_SEGMENT = r"[A-Za-z0-9_-][A-Za-z0-9._-]*"
_KEY_RE = re.compile(rf"{re.escape(PREFIX)}(?:{_SEGMENT}/)*{_SEGMENT}")
_STRICT_VERSION_RE = re.compile(r"\d+\.\d+\.\d+", re.ASCII)
# The AWS CLI's text for a key that does not exist (head-object answers 404
# without a body; NoSuchKey is the S3 error code). Anything else is a failure.
_MISSING_KEY_RE = re.compile(r"An error occurred \((?:404|NoSuchKey)\) when calling the HeadObject operation")
_FORBIDDEN_RE = re.compile(r"An error occurred \((?:403|Forbidden|AccessDenied)\)")


class StorageRefused(Exception):
    pass


def guard_key(key: str) -> str:
    """`key` itself when it is a plain object key under device-handler/
    (no empty, '.' or '..' segments); StorageRefused otherwise."""
    if not _KEY_RE.fullmatch(key):
        raise StorageRefused(f"key {key!r} is outside {PREFIX} or malformed")
    return key


def guard_release_dir(version: str) -> str:
    """The folder of one release, the only thing prune may delete."""
    if not _STRICT_VERSION_RE.fullmatch(version):
        raise StorageRefused(f"version {version!r} is not X.Y.Z")
    return f"{RELEASES}{version}/"


def content_type(name: str) -> str:
    return CONTENT_TYPES.get(Path(name).suffix, "application/octet-stream")


@dataclass(frozen=True)
class Upload:
    local: Path
    key: str
    cache_control: str


class Storage(Protocol):
    def put(self, upload: Upload) -> None: ...
    def copy(self, src_key: str, dst_key: str, cache_control: str) -> None: ...
    def get(self, key: str, local: Path) -> bool: ...
    def release_versions(self) -> list: ...
    def delete_release(self, version: str) -> None: ...


class AwsCliStorage:
    """The bucket through the AWS CLI. Every call checks its keys first."""

    def __init__(self, bucket: str, region: str, run: Callable = subprocess.run):
        if not bucket or not region:
            raise StorageRefused("SPACES_BUCKET and SPACES_REGION must be set")
        if bucket != EXPECTED_BUCKET:
            raise StorageRefused(f"SPACES_BUCKET is {bucket!r}, only {EXPECTED_BUCKET!r} is allowed")
        self.bucket = bucket
        self.endpoint = f"https://{region}.digitaloceanspaces.com"
        self.region = region
        self._run = run

    def _url(self, key: str) -> str:
        return f"s3://{self.bucket}/{key}"

    def _aws(self, *args: str, check: bool = True):
        cmd = ["aws", "--endpoint-url", self.endpoint, "--region", self.region, *args]
        return self._run(cmd, check=check, capture_output=True, text=True)

    def put(self, upload: Upload) -> None:
        guard_key(upload.key)
        self._aws(
            "s3", "cp", str(upload.local), self._url(upload.key), "--only-show-errors",
            "--acl", "public-read", "--cache-control", upload.cache_control,
            "--content-type", content_type(upload.key),
        )
        logger.info("uploaded %s", upload.key)

    def copy(self, src_key: str, dst_key: str, cache_control: str) -> None:
        guard_key(src_key)
        guard_key(dst_key)
        self._aws(
            "s3", "cp", self._url(src_key), self._url(dst_key), "--only-show-errors",
            "--acl", "public-read", "--metadata-directive", "REPLACE",
            "--cache-control", cache_control, "--content-type", content_type(dst_key),
        )
        logger.info("copied %s -> %s", src_key, dst_key)

    def get(self, key: str, local: Path) -> bool:
        """Download `key` to `local`: True; False only when the key does not
        exist (head-object says 404 / NoSuchKey). Any other error raises."""
        guard_key(key)
        head = self._aws("s3api", "head-object", "--bucket", self.bucket, "--key", key, check=False)
        if head.returncode != 0:
            if _MISSING_KEY_RE.search(head.stderr or ""):
                return False
            if _FORBIDDEN_RE.search(head.stderr or ""):
                # Without list permission S3 answers 403 for a missing key
                # too, so it cannot count as "missing": stop with the cause.
                raise StorageRefused(
                    f"reading {key} was refused (403): the storage key lacks read/list "
                    "permission on the bucket (s3:GetObject and s3:ListBucket)",
                )
            raise StorageRefused(f"reading {key} failed: {(head.stderr or '').strip()}")
        self._aws("s3", "cp", self._url(key), str(local), "--only-show-errors")
        return True

    def release_versions(self) -> list:
        result = self._aws(
            "s3api", "list-objects-v2", "--bucket", self.bucket,
            "--prefix", RELEASES, "--delimiter", "/", "--output", "json",
        )
        doc = json.loads(result.stdout or "{}")
        names = [p["Prefix"][len(RELEASES):].rstrip("/") for p in doc.get("CommonPrefixes", [])]
        return [n for n in names if _STRICT_VERSION_RE.fullmatch(n)]

    def delete_release(self, version: str) -> None:
        folder = guard_release_dir(version)
        self._aws("s3", "rm", self._url(folder), "--recursive", "--only-show-errors")
        logger.info("deleted %s", folder)


# --- plans -----------------------------------------------------------------

def versioned_uploads(version: str, dist: Path, signed: Path, notes: Path) -> list:
    folder = guard_release_dir(version)
    uploads = []
    for path in sorted(p for p in dist.iterdir() if p.is_file()):
        uploads.append(Upload(path, folder + path.name, IMMUTABLE))
        uploads.append(Upload(signed / f"{path.name}.sig", folder + f"{path.name}.sig", IMMUTABLE))
    uploads.append(Upload(notes, folder + NOTES, IMMUTABLE))
    uploads.append(Upload(signed / MANIFEST, folder + MANIFEST, IMMUTABLE))
    uploads.append(Upload(signed / MANIFEST_SIG, folder + MANIFEST_SIG, IMMUTABLE))
    return uploads


def channel_manifest_uploads(manifest: Path, signature: Path) -> list:
    """Signature first, manifest last: the manifest is what switches clients."""
    return [Upload(signature, STABLE + MANIFEST_SIG, SHORT), Upload(manifest, STABLE + MANIFEST, SHORT)]


# --- public re-download check -----------------------------------------------

def _fetch(url: str, out, attempts: int = 3) -> None:
    for attempt in range(1, attempts + 1):
        try:
            request = urllib.request.Request(url, headers={"User-Agent": "device-handler-publish"})
            with urllib.request.urlopen(request, timeout=120) as response:
                out.seek(0)
                out.truncate()
                for chunk in iter(lambda: response.read(1024 * 1024), b""):
                    out.write(chunk)
            return
        except OSError as e:
            if attempt == attempts:
                raise StorageRefused(f"download of {url} failed: {e}") from e
            logger.warning("download of %s failed (%s), retrying", url, e)
            time.sleep(5 * attempt)


def _fetch_bytes(url: str) -> bytes:
    with tempfile.TemporaryFile() as f:
        _fetch(url, f)
        f.seek(0)
        return f.read()


def verify_public(base: str, version: str, keys) -> dict:
    """Download releases/<version>/ through the public address and verify
    the manifest copy and every file the way clients do."""
    folder = f"{base.rstrip('/')}/releases/{version}/"
    doc = release_verify.verify_manifest(_fetch_bytes(folder + MANIFEST), _fetch_bytes(folder + MANIFEST_SIG), keys)
    if doc["version"] != version:
        raise StorageRefused(f"public manifest copy is {doc['version']}, expected {version}")
    for name, entry in doc["files"].items():
        with tempfile.TemporaryFile() as f:
            _fetch(f"{base.rstrip('/')}/{entry['path']}", f)
            f.seek(0)
            release_verify.verify_open_file(f, entry, name)
    logger.info("public copy of %s verified (%d files)", version, len(doc["files"]))
    return doc


def wait_for_channel(base: str, expected: bytes, minutes: int = 6) -> bool:
    """The public stable manifest serves our bytes (CDN caches it briefly)."""
    deadline = time.monotonic() + minutes * 60
    while True:
        try:
            if _fetch_bytes(f"{base.rstrip('/')}/stable/{MANIFEST}") == expected:
                return True
        except StorageRefused as e:
            logger.warning("%s", e)
        if time.monotonic() > deadline:
            return False
        time.sleep(20)


# --- operations --------------------------------------------------------------

def _channel_version(storage: Storage, work: Path) -> tuple[Optional[str], int]:
    """(version, sequence) of the current stable manifest, (None, 0) if none."""
    local = work / "current-manifest.json"
    if not storage.get(STABLE + MANIFEST, local):
        return None, 0
    doc = release_verify.parse_manifest(local.read_bytes())
    return doc["version"], doc["sequence"]


def publish(
    storage: Storage, version: str, dist: Path, signed: Path, notes: Path, *,
    verify: Callable[[str], object], work: Path,
) -> None:
    current, current_sequence = _channel_version(storage, work)
    if current is not None and not release_verify.is_newer(version, current):
        raise StorageRefused(f"stable already serves {current}; {version} is not newer")
    doc = release_verify.parse_manifest((signed / MANIFEST).read_bytes())
    if release_verify.is_rollback(doc):
        raise StorageRefused("a normal publish never carries the rollback marker")
    if doc["sequence"] <= current_sequence:
        raise StorageRefused(
            f"new sequence {doc['sequence']} is not higher than stable's {current_sequence}",
        )
    for upload in versioned_uploads(version, dist, signed, notes):
        storage.put(upload)
    verify(version)
    folder = guard_release_dir(version)
    for name in STABLE_ALIASES:
        if (dist / name).is_file():
            storage.put(Upload(dist / name, STABLE + name, SHORT))
    for upload in channel_manifest_uploads(signed / MANIFEST, signed / MANIFEST_SIG):
        storage.put(upload)
    logger.info("stable now serves %s (%s)", version, folder)


def republish(
    storage: Storage, version: str, resign: Callable[[bytes, bytes, int], tuple], *,
    verify: Callable[[str], object], work: Path, now: Callable[[], int] = lambda: int(time.time()),
) -> bytes:
    """Point stable back at an earlier release: its manifest re-signed with a
    sequence above both the old one and the one stable serves now. Returns the
    new manifest bytes."""
    folder = guard_release_dir(version)
    old_manifest, old_sig = work / "old-manifest.json", work / "old-manifest.json.sig"
    if not (storage.get(folder + MANIFEST, old_manifest) and storage.get(folder + MANIFEST_SIG, old_sig)):
        raise StorageRefused(f"release {version} is not in storage")
    _, current_sequence = _channel_version(storage, work)
    old_sequence = release_verify.parse_manifest(old_manifest.read_bytes())["sequence"]
    sequence = max(now(), current_sequence + 1, old_sequence + 1)
    manifest, signature = resign(old_manifest.read_bytes(), old_sig.read_bytes(), sequence)
    doc = verify(version)
    for name in STABLE_ALIASES:
        if name in doc["files"]:
            storage.copy(folder + name, STABLE + name, SHORT)
    new_manifest, new_sig = work / "rollback-manifest.json", work / "rollback-manifest.json.sig"
    new_manifest.write_bytes(manifest)
    new_sig.write_bytes(signature)
    for upload in channel_manifest_uploads(new_manifest, new_sig):
        storage.put(upload)
    logger.info("stable rolled back to %s with sequence %s", version, sequence)
    return manifest


def prune(storage: Storage, keep: int = KEEP_VERSIONS, protect: Iterable[str] = ()) -> list:
    """Delete releases/<version>/ folders beyond the newest `keep` versions;
    versions in `protect` (the one just published, the one stable serves)
    always stay. Returns the deleted versions."""
    versions = sorted(storage.release_versions(), key=release_verify.parse_version)
    kept = set(versions[-keep:]) | set(protect) if keep > 0 else set(protect)
    deleted = []
    for version in versions:
        if version not in kept:
            storage.delete_release(version)
            deleted.append(version)
    return deleted


# --- CLI ---------------------------------------------------------------------

def _signer_resign():
    sys.path.insert(0, str(_REPO / "scripts"))
    import release_manifest
    from src.release_keys import TRUSTED_KEYS

    sign, public = release_manifest.load_signer(release_manifest._read_pem(None))
    return lambda manifest, sig, sequence: release_manifest.resign_manifest(
        manifest, sig, sequence, sign, public, TRUSTED_KEYS,
    )


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(description="Device Handler releases in our storage.")
    sub = parser.add_subparsers(dest="command", required=True)
    p_pub = sub.add_parser("publish")
    p_pub.add_argument("--version", required=True)
    p_pub.add_argument("--dist", required=True, type=Path)
    p_pub.add_argument("--signed", required=True, type=Path)
    p_pub.add_argument("--notes", required=True, type=Path)
    p_rep = sub.add_parser("republish")
    p_rep.add_argument("--version", required=True)
    p_prune = sub.add_parser("prune")
    p_prune.add_argument("--keep", type=int, default=KEEP_VERSIONS)
    p_prune.add_argument("--protect", action="append", default=[])
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s", stream=sys.stderr)

    from src.release_keys import TRUSTED_KEYS

    base = os.environ.get("DOWNLOADS_BASE") or release_verify.DOWNLOADS_BASE
    if base.rstrip("/") != release_verify.DOWNLOADS_BASE:
        logger.error("release storage step refused: DOWNLOADS_BASE must be %s", release_verify.DOWNLOADS_BASE)
        return 1
    verify = lambda version: verify_public(base, version, TRUSTED_KEYS)  # noqa: E731
    try:
        storage = AwsCliStorage(os.environ.get("SPACES_BUCKET", ""), os.environ.get("SPACES_REGION", ""))
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            if args.command == "publish":
                publish(storage, args.version, args.dist, args.signed, args.notes, verify=verify, work=work)
                expected = (args.signed / MANIFEST).read_bytes()
            elif args.command == "republish":
                expected = republish(storage, args.version, _signer_resign(), verify=verify, work=work)
            else:
                current, _ = _channel_version(storage, work)
                protect = args.protect + ([current] if current else [])
                logger.info("pruned releases: %s", prune(storage, args.keep, protect) or "none")
                return 0
        if not wait_for_channel(base, expected):
            print("::warning::the public stable manifest still serves older bytes (CDN cache)")
    except (StorageRefused, release_verify.ReleaseRejected, subprocess.CalledProcessError, OSError) as e:
        stderr = getattr(e, "stderr", "") or ""
        logger.error("release storage step refused: %s %s", e, stderr.strip())
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
