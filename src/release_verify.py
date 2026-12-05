"""Verify signed Device Handler releases: manifest signature, acceptance rules
and the SHA-256 + size of every downloaded file.

Standard library only, on purpose: the same file runs inside the manager, as a
CLI from the installed copy (`python -I src/release_verify.py ...`) and
injected into the installers, where no third-party package is available yet
(Termux, PowerShell 5.1 and macOS LibreSSL have no usable ed25519).

Signature scheme: ed25519 (RFC 8032), verify only. The signed bytes are the
exact published `manifest.json` bytes; nobody re-serialises before checking.
`manifest.json.sig` is JSON: {"key_id": "<id>", "sig": "<base64 of 64 bytes>"}.

Acceptance rules (every failure raises ReleaseRejected and nothing is used):
1. the signature is valid under a TRUSTED key_id (a table value that does not
   decode to a 32-byte public key is never trusted);
2. product and channel match, and the version kind matches the channel:
   beta carries only X.Y.Z-beta.N, stable only X.Y.Z;
3. the version is strictly newer than the installed one, when the caller
   passes `installed_version` (install/update paths: no downgrade, even with a
   replayed old manifest); a (re)install passes `not_older_than` instead,
   which also accepts the installed version itself but never an older one.
   One exception, a rollback: a LOWER version is accepted only when the
   signed manifest carries `"rollback": true` (set by the republish step,
   never by a normal publish) AND its sequence is strictly higher than the
   caller's known floor `min_sequence` (a floor of 0 = unknown, no rollback).
   The single decision is `version_rejection`;
4. the sequence is not lower than the last accepted one (`min_sequence`), so
   a replayed old manifest cannot freeze a client on an old release;
5. each downloaded file matches the size and SHA-256 the manifest names.
"""

from __future__ import annotations

import argparse
import ast
import base64
import binascii
import hashlib
import json
import logging
import os
import re
import sys
from pathlib import Path
from typing import Mapping, Optional

PRODUCT = "device-handler"
CHANNEL = "stable"
BETA_CHANNEL = "beta"
# The only channels a client may follow. Anything else falls back to stable
# (normalize_channel), so a typo can never point a machine at an unknown path.
CHANNELS = (CHANNEL, BETA_CHANNEL)
DOWNLOADS_BASE = "https://downloads.barhandler.com/device-handler"
MANIFEST_SCHEMA = 1

logger = logging.getLogger("release_verify")


class ReleaseRejected(Exception):
    """A manifest, signature or file failed a check. The message is the
    reason, safe to log (it never carries key material)."""


# ---------------------------------------------------------------------------
# ed25519 verification (RFC 8032 section 5.1.7), extended coordinates.
# ---------------------------------------------------------------------------

_P = 2**255 - 19
_L = 2**252 + 27742317777372353535851937790883648493
_D = -121665 * pow(121666, _P - 2, _P) % _P
_SQRT_M1 = pow(2, (_P - 1) // 4, _P)


def _point_add(a: tuple, b: tuple) -> tuple:
    x1, y1, z1, t1 = a
    x2, y2, z2, t2 = b
    e = (y1 - x1) * (y2 - x2) % _P
    f = (y1 + x1) * (y2 + x2) % _P
    g = 2 * t1 * t2 * _D % _P
    h = 2 * z1 * z2 % _P
    e, f, g, h = f - e, h - g, h + g, f + e
    return (e * f % _P, g * h % _P, f * g % _P, e * h % _P)


def _scalar_mult(k: int, point: tuple) -> tuple:
    result = (0, 1, 1, 0)
    while k > 0:
        if k & 1:
            result = _point_add(result, point)
        point = _point_add(point, point)
        k >>= 1
    return result


def _point_equal(a: tuple, b: tuple) -> bool:
    x1, y1, z1, _ = a
    x2, y2, z2, _ = b
    return (x1 * z2 - x2 * z1) % _P == 0 and (y1 * z2 - y2 * z1) % _P == 0


def _recover_x(y: int, sign: int) -> Optional[int]:
    if y >= _P:
        return None
    x2 = (y * y - 1) * pow(_D * y * y + 1, _P - 2, _P) % _P
    if x2 == 0:
        return None if sign else 0
    x = pow(x2, (_P + 3) // 8, _P)
    if (x * x - x2) % _P != 0:
        x = x * _SQRT_M1 % _P
    if (x * x - x2) % _P != 0:
        return None
    if (x & 1) != sign:
        x = _P - x
    return x


def _decode_point(raw: bytes) -> Optional[tuple]:
    if len(raw) != 32:
        return None
    y = int.from_bytes(raw, "little")
    sign = y >> 255
    y &= (1 << 255) - 1
    x = _recover_x(y, sign)
    if x is None:
        return None
    return (x, y, 1, x * y % _P)


def _encode_point(point: tuple) -> bytes:
    x, y, z, _ = point
    zinv = pow(z, _P - 2, _P)
    x, y = x * zinv % _P, y * zinv % _P
    return int.to_bytes(y | ((x & 1) << 255), 32, "little")


_BASE_Y = 4 * pow(5, _P - 2, _P) % _P
_BASE = (_recover_x(_BASE_Y, 0), _BASE_Y, 1, _recover_x(_BASE_Y, 0) * _BASE_Y % _P)


def ed25519_verify(public_key: bytes, message: bytes, signature: bytes) -> bool:
    """True only when `signature` is a valid RFC 8032 ed25519 signature of
    `message` under `public_key` (32 raw bytes). Non-canonical encodings and
    S >= L are rejected."""
    if len(public_key) != 32 or len(signature) != 64:
        return False
    a = _decode_point(public_key)
    r = _decode_point(signature[:32])
    if a is None or r is None:
        return False
    s = int.from_bytes(signature[32:], "little")
    if s >= _L:
        return False
    h = int.from_bytes(
        hashlib.sha512(signature[:32] + public_key + message).digest(), "little",
    ) % _L
    return _point_equal(_scalar_mult(s, _BASE), _point_add(r, _scalar_mult(h, a)))


# ---------------------------------------------------------------------------
# Keys
# ---------------------------------------------------------------------------

def decode_public_key(value: str) -> Optional[bytes]:
    """Base64 of exactly 32 raw bytes -> the bytes.
    Anything else (a typo, a wrong length) -> None, which makes
    every signature under that key_id fail."""
    try:
        raw = base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError, TypeError):
        return None
    return raw if len(raw) == 32 else None


def trusted_key(keys: Mapping[str, str], key_id: str) -> bytes:
    if key_id not in keys:
        raise ReleaseRejected(f"signature key_id {key_id!r} is not trusted")
    raw = decode_public_key(keys[key_id])
    if raw is None:
        raise ReleaseRejected(
            f"trusted key {key_id!r} is not a valid public key",
        )
    return raw


def parse_signature(sig_bytes: bytes) -> tuple[str, bytes]:
    try:
        doc = json.loads(sig_bytes)
        key_id, sig_b64 = doc["key_id"], doc["sig"]
        sig = base64.b64decode(sig_b64, validate=True)
    except (ValueError, KeyError, TypeError, binascii.Error, RecursionError) as e:
        raise ReleaseRejected(f"signature file is malformed: {type(e).__name__}") from None
    if not isinstance(key_id, str) or len(sig) != 64:
        raise ReleaseRejected("signature file is malformed: bad key_id or length")
    return key_id, sig


def verify_signature(keys: Mapping[str, str], message: bytes, sig_bytes: bytes) -> str:
    """Check a detached signature document over `message`; returns the key_id."""
    key_id, sig = parse_signature(sig_bytes)
    if not ed25519_verify(trusted_key(keys, key_id), message, sig):
        raise ReleaseRejected(f"signature does not verify under key {key_id!r}")
    return key_id


# ---------------------------------------------------------------------------
# Manifest
# ---------------------------------------------------------------------------

# A release version: X.Y.Z, or the pre-release X.Y.Z-beta.N (N without
# leading zeros, so one release never has two spellings).
# re.ASCII: without it \d also matches non-ASCII digits (e.g. Arabic-Indic).
_STRICT_VERSION_RE = re.compile(r"\d+\.\d+\.\d+(?:-beta\.(?:0|[1-9]\d*))?", re.ASCII)
_VERSION_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)(.*)$", re.ASCII | re.DOTALL)
_BETA_SUFFIX_RE = re.compile(r"-beta\.(0|[1-9]\d*)", re.ASCII)
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
# A file name in a manifest: letters, digits, dot, dash, underscore; never
# starts with a dot (no ".", "..", hidden names). No %, ?, #, slash or
# backslash, so the name is safe both as a URL segment and as a local file.
_FILE_NAME_RE = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9._-]*")


def is_strict_version(version: object) -> bool:
    """True for a release version: X.Y.Z or X.Y.Z-beta.N."""
    return isinstance(version, str) and _STRICT_VERSION_RE.fullmatch(version) is not None


def is_prerelease(version: str) -> bool:
    """True for X.Y.Z-beta.N; such a version is published only to beta."""
    return is_strict_version(version) and "-" in version


def parse_version(s: str) -> tuple[int, int, int, int, int]:
    """A sort key with semver precedence: X.Y.Z-beta.N < X.Y.Z-beta.N+1 <
    X.Y.Z. X.Y.Z -> (X, Y, Z, 1, 0); X.Y.Z-beta.N -> (X, Y, Z, 0, N). Build
    metadata (`+...`) is ignored for ordering, as in semver: 2.3.0+dev ranks
    as 2.3.0. Any other suffix ranks below every beta of that X.Y.Z, and
    anything without X.Y.Z -> all zeros, so a malformed local VERSION can
    never claim to be newer than a release."""
    m = _VERSION_RE.match((s or "").strip())
    if not m:
        return (0, 0, 0, 0, 0)
    core = (int(m.group(1)), int(m.group(2)), int(m.group(3)))
    suffix = m.group(4).split("+", 1)[0]
    if not suffix:
        return (*core, 1, 0)
    beta = _BETA_SUFFIX_RE.fullmatch(suffix)
    return (*core, 0, int(beta.group(1)) if beta else 0)


def normalize_channel(value: Optional[str]) -> str:
    """`value` when it names a known channel (case and surrounding spaces
    ignored); stable otherwise, with a warning for a non-empty unknown name."""
    name = (value or "").strip().lower()
    if name in CHANNELS:
        return name
    if name:
        logger.warning("unknown release channel %r, using %s", value, CHANNEL)
    return CHANNEL


def is_newer(latest: str, current: str) -> bool:
    return parse_version(latest) > parse_version(current)


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _check_file_entry(name: str, entry: object, version: str) -> None:
    if not isinstance(entry, dict):
        raise ReleaseRejected(f"manifest file {name!r} is not an object")
    expected = f"releases/{version}/{name}"
    if not (_FILE_NAME_RE.fullmatch(name) and entry.get("path") == expected):
        raise ReleaseRejected(f"manifest file {name!r} has a path other than releases/{version}/<name>")
    if not _is_int(entry.get("size")):
        raise ReleaseRejected(f"manifest file {name!r} has no valid size")
    sha = entry.get("sha256")
    if not (isinstance(sha, str) and _SHA256_RE.fullmatch(sha)):
        raise ReleaseRejected(f"manifest file {name!r} has no valid sha256")


def parse_manifest(manifest_bytes: bytes) -> dict:
    """Structural checks of a manifest whose signature already verified."""
    try:
        doc = json.loads(manifest_bytes)
    except (ValueError, RecursionError):
        raise ReleaseRejected("manifest is not valid JSON") from None
    if not isinstance(doc, dict) or doc.get("schema") != MANIFEST_SCHEMA:
        raise ReleaseRejected("manifest schema is not supported")
    version = doc.get("version")
    if not is_strict_version(version):
        raise ReleaseRejected("manifest version is not X.Y.Z or X.Y.Z-beta.N")
    if not _is_int(doc.get("sequence")):
        raise ReleaseRejected("manifest sequence is not a non-negative integer")
    files = doc.get("files")
    if not isinstance(files, dict) or not files:
        raise ReleaseRejected("manifest lists no files")
    for name, entry in files.items():
        _check_file_entry(name, entry, version)
    return doc


def is_rollback(manifest: Mapping) -> bool:
    """The manifest was signed by the republish step to send clients back."""
    return manifest.get("rollback") is True


def rollback_allowed(manifest: Mapping, installed: str, min_sequence: int) -> bool:
    """A lower version than `installed` may be taken: the manifest is a
    signed rollback and its sequence is strictly above the known floor."""
    return (
        is_rollback(manifest)
        and is_newer(installed, manifest["version"])
        and min_sequence > 0
        and manifest["sequence"] > min_sequence
    )


def version_rejection(
    manifest: Mapping,
    *,
    installed_version: Optional[str] = None,
    not_older_than: Optional[str] = None,
    min_sequence: int = 0,
) -> Optional[str]:
    """Why `manifest` may not be installed (rules 3 and 4), or None when it
    may. The one place every install/update path decides on version and
    sequence."""
    version, sequence = manifest["version"], manifest["sequence"]
    if sequence < min_sequence:
        return f"manifest sequence {sequence} is lower than the last accepted {min_sequence}"
    if installed_version is not None and not is_newer(version, installed_version) \
            and not rollback_allowed(manifest, installed_version, min_sequence):
        return f"manifest version {version} is not newer than installed {installed_version}"
    if not_older_than is not None and is_newer(not_older_than, version) \
            and not rollback_allowed(manifest, not_older_than, min_sequence):
        return f"manifest version {version} is older than installed {not_older_than}"
    return None


def manifest_digest(manifest_bytes: bytes) -> str:
    """SHA-256 (lowercase hex) of the exact manifest bytes: what a caller
    pins with `expected_sha256` / `--expect-sha256`."""
    return hashlib.sha256(manifest_bytes).hexdigest()


def verify_manifest(
    manifest_bytes: bytes,
    sig_bytes: bytes,
    keys: Mapping[str, str],
    *,
    product: str = PRODUCT,
    channel: str = CHANNEL,
    installed_version: Optional[str] = None,
    not_older_than: Optional[str] = None,
    min_sequence: int = 0,
    expected_sha256: Optional[str] = None,
) -> dict:
    """Apply every acceptance rule; return the parsed manifest. Raises
    ReleaseRejected (already logged at warning) on the first failure.
    With `expected_sha256` (the manager pins the manifest it decided to
    install) any other manifest bytes are refused before anything else."""
    try:
        if expected_sha256 is not None \
                and manifest_digest(manifest_bytes) != expected_sha256.strip().lower():
            raise ReleaseRejected("manifest is not the one the manager verified (sha256 differs)")
        key_id = verify_signature(keys, manifest_bytes, sig_bytes)
        doc = parse_manifest(manifest_bytes)
        if doc.get("product") != product or doc.get("channel") != channel:
            raise ReleaseRejected(
                f"manifest is for {doc.get('product')!r}/{doc.get('channel')!r}, expected {product!r}/{channel!r}",
            )
        if is_prerelease(doc["version"]) != (channel == BETA_CHANNEL):
            raise ReleaseRejected(f"version {doc['version']} does not belong on the {channel} channel")
        reason = version_rejection(
            doc, installed_version=installed_version,
            not_older_than=not_older_than, min_sequence=min_sequence,
        )
        if reason is not None:
            raise ReleaseRejected(reason)
    except ReleaseRejected as e:
        logger.warning("release manifest rejected: %s", e)
        raise
    logger.info(
        "release manifest verified: version=%s sequence=%s key=%s rollback=%s",
        doc["version"], doc["sequence"], key_id, is_rollback(doc),
    )
    return doc


def file_entry(manifest: dict, name: str) -> dict:
    entry = manifest["files"].get(name)
    if entry is None:
        reason = f"manifest {manifest['version']} has no file {name!r}"
        logger.warning("release file rejected: %s", reason)
        raise ReleaseRejected(reason)
    return entry


def verify_open_file(f, entry: Mapping, name: str = "") -> None:
    """The open binary file `f` must have exactly the size and SHA-256 of
    `entry`. It is read from its start and left at offset 0, so the caller
    can use these very bytes through the same handle, whatever happens to the
    file name afterwards."""
    label = name or Path(entry.get("path", "")).name
    try:
        size = os.fstat(f.fileno()).st_size
        if size != entry["size"]:
            raise ReleaseRejected(f"{label}: size {size} != manifest {entry['size']}")
        f.seek(0)
        digest = hashlib.sha256()
        read = 0
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            read += len(chunk)
            digest.update(chunk)
        if read != entry["size"]:
            raise ReleaseRejected(f"{label}: read {read} bytes != manifest {entry['size']}")
        if digest.hexdigest() != entry["sha256"]:
            raise ReleaseRejected(f"{label}: sha256 does not match the manifest")
        f.seek(0)
    except OSError as e:
        reason = f"{label}: cannot read file ({type(e).__name__})"
        logger.warning("release file rejected: %s", reason)
        raise ReleaseRejected(reason) from None
    except ReleaseRejected as e:
        logger.warning("release file rejected: %s", e)
        raise
    logger.info("release file verified: %s (%d bytes)", label, size)


def verify_file(path: Path, entry: Mapping, name: str = "") -> None:
    """The file at `path` must have exactly the size and SHA-256 of `entry`."""
    label = name or Path(entry.get("path", "")).name
    try:
        f = path.open("rb")
    except OSError as e:
        reason = f"{label}: cannot read file ({type(e).__name__})"
        logger.warning("release file rejected: %s", reason)
        raise ReleaseRejected(reason) from None
    with f:
        verify_open_file(f, entry, label)


# ---------------------------------------------------------------------------
# CLI: exit 0 = accepted, 1 = rejected.
# ---------------------------------------------------------------------------

def load_keys_file(path: Path) -> dict:
    """Read the TRUSTED_KEYS literal from a release_keys.py without importing
    or executing it (the CLI runs under `python -I`, so `src` is not on
    sys.path)."""
    tree = ast.parse(path.read_text(encoding="utf-8"), str(path))
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "TRUSTED_KEYS" for t in node.targets
        ):
            return dict(ast.literal_eval(node.value))
    raise OSError(f"no TRUSTED_KEYS in {path.name}")


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(description="Verify a signed Device Handler release.")
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--sig", required=True, type=Path)
    parser.add_argument("--keys", type=Path, default=Path(__file__).with_name("release_keys.py"))
    parser.add_argument("--channel", default=CHANNEL)
    parser.add_argument("--installed", default=None, help="accept only a version newer than this")
    parser.add_argument("--not-older-than", default=None, help="accept this version or a newer one (reinstall)")
    parser.add_argument("--min-sequence", type=int, default=0)
    parser.add_argument("--expect-sha256", default=None, help="accept only manifest bytes with this SHA-256")
    parser.add_argument("--file", type=Path, default=None)
    parser.add_argument("--name", default=None, help="file name in the manifest (default: basename of --file)")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s", stream=sys.stderr)
    try:
        manifest = verify_manifest(
            args.manifest.read_bytes(), args.sig.read_bytes(), load_keys_file(args.keys),
            channel=args.channel, installed_version=args.installed,
            not_older_than=args.not_older_than,
            min_sequence=args.min_sequence, expected_sha256=args.expect_sha256,
        )
        if args.file is not None:
            name = args.name or args.file.name
            verify_file(args.file, file_entry(manifest, name), name)
    except ReleaseRejected:
        return 1
    except OSError as e:
        logger.warning("release check failed: cannot read input (%s)", type(e).__name__)
        return 1
    print(manifest["version"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
