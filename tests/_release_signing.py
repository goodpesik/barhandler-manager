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


def manifest_bytes(version="3.0.0", sequence=100, channel="stable", product="device-handler", files=None) -> bytes:
    if files is None:
        files = {"install.sh": {"path": f"releases/{version}/install.sh", "size": 5, "sha256": hashlib.sha256(b"hello").hexdigest()}}
    return json.dumps({
        "schema": 1, "product": product, "channel": channel, "version": version,
        "sequence": sequence, "published_at": "2026-12-20T10:00:00Z",
        "notes_url": f"https://downloads.example/device-handler/releases/{version}/notes.html",
        "files": files,
    }).encode()
