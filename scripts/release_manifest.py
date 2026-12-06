"""Build and sign the release manifest for Device Handler (CI signer).

Runs in the publish workflow after the builds are staged in one folder:

    pip install cryptography
    DH_SIGNING_KEY="$(cat key.pem)" python scripts/release_manifest.py \
        --dist dist/ --version 3.0.0 --out out/

Owner emergency release with the offline recovery key:

    python scripts/release_manifest.py --key dh-recovery-1.pem ...

Writes into --out: manifest.json, manifest.json.sig and <file>.sig for every
file in --dist (all three in the {"key_id", "sig"} format of
src/release_verify.py). Refuses to sign when the key's public half is not one
of src/release_keys.py TRUSTED_KEYS, and before exiting re-checks its own
output with src/release_verify.py, the same code clients run: any mismatch is
exit 1 and nothing may be uploaded.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import logging
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Mapping, Optional

_REPO = Path(__file__).resolve().parent.parent
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from src import release_verify  # noqa: E402
from src.release_keys import TRUSTED_KEYS  # noqa: E402

logger = logging.getLogger("release_manifest")

Signer = Callable[[bytes], bytes]


class SigningRefused(Exception):
    pass


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def build_manifest(
    dist: Path, version: str, sequence: int, *,
    downloads_base: str = release_verify.DOWNLOADS_BASE,
    channel: str = release_verify.CHANNEL,
    published_at: Optional[str] = None,
) -> bytes:
    """Manifest bytes for every regular file in `dist` (sorted, so the same
    input gives the same bytes)."""
    files = {}
    for path in sorted(p for p in dist.iterdir() if p.is_file()):
        files[path.name] = {
            "path": f"releases/{version}/{path.name}",
            "size": path.stat().st_size,
            "sha256": _sha256(path),
        }
    if not files:
        raise SigningRefused(f"no files to sign in {dist}")
    doc = {
        "schema": release_verify.MANIFEST_SCHEMA,
        "product": release_verify.PRODUCT,
        "channel": channel,
        "version": version,
        "sequence": sequence,
        "published_at": published_at or _utc_now(),
        "notes_url": f"{downloads_base.rstrip('/')}/releases/{version}/notes.html",
        "files": files,
    }
    return serialize_manifest(doc)


def serialize_manifest(doc: Mapping) -> bytes:
    """The exact bytes that get signed and published (clients never
    re-serialise)."""
    return (json.dumps(doc, indent=2, sort_keys=False) + "\n").encode("utf-8")


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def key_id_for(public_key: bytes, keys: Mapping[str, str]) -> str:
    """The trusted key_id whose public half equals `public_key`."""
    for key_id, value in keys.items():
        if release_verify.decode_public_key(value) == public_key:
            return key_id
    raise SigningRefused("the signing key's public half is not in src/release_keys.py TRUSTED_KEYS")


def sig_document(key_id: str, signature: bytes) -> bytes:
    return (json.dumps({"key_id": key_id, "sig": base64.b64encode(signature).decode("ascii")}) + "\n").encode("ascii")


def sign_release(
    dist: Path, out: Path, version: str, sequence: int,
    sign: Signer, public_key: bytes, keys: Mapping[str, str], **manifest_kwargs,
) -> None:
    """Write manifest.json, its .sig and a detached .sig per file into `out`,
    then verify all of it with release_verify (SigningRefused /
    ReleaseRejected on any mismatch)."""
    key_id = key_id_for(public_key, keys)
    manifest = build_manifest(dist, version, sequence, **manifest_kwargs)
    out.mkdir(parents=True, exist_ok=True)
    (out / "manifest.json").write_bytes(manifest)
    (out / "manifest.json.sig").write_bytes(sig_document(key_id, sign(manifest)))
    for path in sorted(p for p in dist.iterdir() if p.is_file()):
        (out / f"{path.name}.sig").write_bytes(sig_document(key_id, sign(path.read_bytes())))
    self_check(dist, out, keys, manifest_kwargs.get("channel", release_verify.CHANNEL))


def resign_manifest(
    manifest: bytes, signature: bytes, sequence: int,
    sign: Signer, public_key: bytes, keys: Mapping[str, str], *,
    channel: str = release_verify.CHANNEL, published_at: Optional[str] = None,
) -> tuple[bytes, bytes]:
    """Rollback: the already published manifest of an earlier version, signed
    again with a NEW, higher sequence. The old signature must verify first
    (only a manifest we published is ever re-signed); version, files and
    hashes stay as they were. The new manifest carries `"rollback": true`,
    the only thing that lets a client take a LOWER version than it runs
    (a normal publish never sets it). Returns (manifest bytes, signature
    document)."""
    key_id = key_id_for(public_key, keys)
    doc = release_verify.verify_manifest(manifest, signature, keys, channel=channel)
    if sequence <= doc["sequence"]:
        raise SigningRefused(f"new sequence {sequence} is not higher than the old {doc['sequence']}")
    doc = {**doc, "sequence": sequence, "published_at": published_at or _utc_now(), "rollback": True}
    new_manifest = serialize_manifest(doc)
    new_signature = sig_document(key_id, sign(new_manifest))
    release_verify.verify_manifest(new_manifest, new_signature, keys, channel=channel, min_sequence=sequence)
    return new_manifest, new_signature


def self_check(dist: Path, out: Path, keys: Mapping[str, str], channel: str) -> None:
    doc = release_verify.verify_manifest(
        (out / "manifest.json").read_bytes(), (out / "manifest.json.sig").read_bytes(),
        keys, channel=channel,
    )
    for name, entry in doc["files"].items():
        path = dist / name
        release_verify.verify_file(path, entry, name)
        release_verify.verify_signature(keys, path.read_bytes(), (out / f"{name}.sig").read_bytes())


def load_signer(pem: bytes) -> tuple[Signer, bytes]:
    """(sign function, raw public key) from a PEM ed25519 private key.
    `cryptography` is needed only here, in CI or on the owner's machine."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    key = serialization.load_pem_private_key(pem, password=None)
    if not isinstance(key, Ed25519PrivateKey):
        raise SigningRefused("the signing key is not an ed25519 private key")
    public = key.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw,
    )
    return key.sign, public


def _read_pem(key_path: Optional[Path]) -> bytes:
    pem = key_path.read_bytes() if key_path else os.environ.get("DH_SIGNING_KEY", "").encode("ascii")
    if not pem.strip():
        raise SigningRefused("no signing key: pass --key or set DH_SIGNING_KEY")
    return pem


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(description="Build and sign the Device Handler release manifest.")
    parser.add_argument("--dist", required=True, type=Path, help="folder with every release file")
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--version", required=True)
    parser.add_argument("--sequence", type=int, default=None, help="default: current Unix time")
    parser.add_argument("--channel", default=release_verify.CHANNEL)
    parser.add_argument("--downloads-base", default=os.environ.get("DOWNLOADS_BASE") or release_verify.DOWNLOADS_BASE)
    parser.add_argument("--key", type=Path, default=None, help="PEM file; default: env DH_SIGNING_KEY")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s", stream=sys.stderr)

    try:
        sign, public = load_signer(_read_pem(args.key))
        sign_release(
            args.dist, args.out, args.version, args.sequence or int(time.time()),
            sign, public, TRUSTED_KEYS,
            channel=args.channel, downloads_base=args.downloads_base,
        )
    except (SigningRefused, release_verify.ReleaseRejected) as e:
        logger.error("release signing refused: %s", e)
        return 1
    logger.info("release %s signed and self-verified", args.version)
    return 0


if __name__ == "__main__":
    sys.exit(main())
