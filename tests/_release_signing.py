"""Test-only ed25519 signer (RFC 8032 section 5.1.6) and helpers to build
signed manifests with throwaway keys. The RFC vectors in
test_release_verify.py pin both this signer and the verifier."""

import base64
import hashlib
import json
import os

from src import release_verify as rv


def public_key(seed: bytes) -> bytes:
    a = _secret_scalar(seed)
    return rv._encode_point(rv._scalar_mult(a, rv._BASE))


def _secret_scalar(seed: bytes) -> int:
    h = bytearray(hashlib.sha512(seed).digest()[:32])
    h[0] &= 248
    h[31] &= 127
    h[31] |= 64
    return int.from_bytes(h, "little")


def sign(seed: bytes, message: bytes) -> bytes:
    a = _secret_scalar(seed)
    prefix = hashlib.sha512(seed).digest()[32:]
    pub = rv._encode_point(rv._scalar_mult(a, rv._BASE))
    r = int.from_bytes(hashlib.sha512(prefix + message).digest(), "little") % rv._L
    big_r = rv._encode_point(rv._scalar_mult(r, rv._BASE))
    k = int.from_bytes(hashlib.sha512(big_r + pub + message).digest(), "little") % rv._L
    s = (r + k * a) % rv._L
    return big_r + s.to_bytes(32, "little")


class Key:
    """A throwaway key pair; `table(key_id)` is a TRUSTED_KEYS-style dict."""

    def __init__(self):
        self.seed = os.urandom(32)
        self.public = public_key(self.seed)

    def b64(self) -> str:
        return base64.b64encode(self.public).decode()

    def table(self, key_id: str = "dh-ci-1") -> dict:
        return {key_id: self.b64()}

    def sig_doc(self, message: bytes, key_id: str = "dh-ci-1") -> bytes:
        return json.dumps({"key_id": key_id, "sig": base64.b64encode(sign(self.seed, message)).decode()}).encode()


def manifest_bytes(version="3.0.0", sequence=100, channel="stable", product="device-handler", files=None,
                   **extra) -> bytes:
    if files is None:
        files = {"install.sh": {"path": f"releases/{version}/install.sh", "size": 5, "sha256": hashlib.sha256(b"hello").hexdigest()}}
    return json.dumps({
        "schema": 1, "product": product, "channel": channel, "version": version,
        "sequence": sequence, "published_at": "2026-12-20T10:00:00Z",
        "notes_url": f"https://downloads.example/device-handler/releases/{version}/notes.html",
        "files": files, **extra,
    }).encode()


def verified_stub(folder, body: bytes = b"verified release bytes"):
    """A stand-in for system._verified_release_file: writes `body` under the
    requested name in `folder` and returns it with a matching entry."""
    async def _verified(_request, name):
        path = folder / name
        path.write_bytes(body)
        manifest = {"version": "3.0.0", "sequence": 100, "manifest_sha256": "ab" * 32}
        return path, manifest, {"size": len(body), "sha256": hashlib.sha256(body).hexdigest()}
    return _verified


def decided_manifest_stub(monkeypatch, version="3.0.0") -> None:
    """Stand in for release_download.verified_manifest when the installed
    update helper does the download itself: the route still decides (and
    pins) the manifest first."""
    from src.services import release_download

    async def _decided(_installed, *, min_sequence=0, channel="stable"):
        return {"version": version, "sequence": 100, release_download.MANIFEST_SHA256: "ab" * 32}

    monkeypatch.setattr(release_download, "verified_manifest", _decided)


def serve_release(monkeypatch, files: dict, *, version="3.0.0", trusted=True, served=None) -> list:
    """Stand in for our storage at the network boundary: a manifest naming
    `files` (name -> bytes), signed by a throwaway key that is trusted only
    when `trusted`; downloads hand out `served` (default: the same bytes).
    Returns the list of file names downloaded."""
    from src import release_keys
    from src.services import release_download, update_check

    key = Key()
    entries = {
        name: {"path": f"releases/{version}/{name}", "size": len(body), "sha256": hashlib.sha256(body).hexdigest()}
        for name, body in files.items()
    }
    manifest = manifest_bytes(version=version, files=entries)
    monkeypatch.setattr(release_keys, "TRUSTED_KEYS", key.table() if trusted else Key().table())

    async def fetch(_base, _channel):
        return manifest, key.sig_doc(manifest)

    downloaded: list = []
    bodies = files if served is None else served

    async def download(url, out, _max_bytes):
        name = url.rsplit("/", 1)[-1]
        downloaded.append(name)
        out.write(bodies[name])

    monkeypatch.setattr(update_check, "fetch_signed_manifest", fetch)
    monkeypatch.setattr(release_download, "download", download)
    return downloaded
