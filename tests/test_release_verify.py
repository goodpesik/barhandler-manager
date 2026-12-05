"""Signed release verification: ed25519 core, manifest acceptance rules,
file checks, the CLI and the CI signer."""

import base64
import hashlib
import importlib.util
import json
from pathlib import Path

import pytest

from src import release_verify as rv
from src.release_keys import TRUSTED_KEYS
from src.release_verify import ReleaseRejected
from tests._release_signing import Key, manifest_bytes, sign

# RFC 8032 section 7.1, TEST 1-3: (secret seed, public key, message, signature).
RFC8032_VECTORS = [
    ("9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60",
     "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a", "",
     "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e065224901555fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b"),
    ("4ccd089b28ff96da9db6c346ec114e0f5b8a319f35aba624da8cf6ed4fb8a6fb",
     "3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c", "72",
     "92a009a9f0d4cab8720e820b5f642540a2b27b5416503f8fb3762223ebdb69da085ac1e43e15996e458f3613d0f11d8c387b2eaeb4302aeeb00d291612bb0c00"),
    ("c5aa8df43f9f837bedb7442f31dcb7b166d38535076f094b85ce3a2e0b4458f7",
     "fc51cd8e6218a1a38da47ed00230f0580816ed13ba3303ac5deb911548908025", "af82",
     "6291d657deec24024827e69c3abe01a30ce548a284743a445e3680d7db5ac3ac18ff9b538d16f290ae67f760984dc6594a7c15e9716ed28dc027beceea1ec40a"),
]


def _flip(data: bytes, index: int) -> bytes:
    return data[:index] + bytes([data[index] ^ 1]) + data[index + 1:]


@pytest.mark.parametrize("seed,pub,msg,sig", RFC8032_VECTORS)
def test_rfc8032_vectors_verify_and_any_flipped_bit_fails(seed, pub, msg, sig):
    seed, pub, msg, sig = (bytes.fromhex(x) for x in (seed, pub, msg, sig))
    assert sign(seed, msg) == sig  # pins the test signer to the RFC
    assert rv.ed25519_verify(pub, msg, sig)
    assert not rv.ed25519_verify(pub, msg + b"\x00", sig)
    assert not rv.ed25519_verify(pub, msg, _flip(sig, 40))
    assert not rv.ed25519_verify(_flip(pub, 0), msg, sig)


def test_signature_with_s_not_reduced_below_l_is_rejected():
    seed, pub, msg, sig = (bytes.fromhex(x) for x in RFC8032_VECTORS[1])
    s = int.from_bytes(sig[32:], "little") + rv._L
    assert not rv.ed25519_verify(pub, msg, sig[:32] + s.to_bytes(32, "little"))


def _y_encoding(y: int) -> bytes:
    return y.to_bytes(32, "little")


_IDENTITY = _y_encoding(1)  # the neutral point (x=0, y=1), canonical


def test_non_canonical_y_at_or_above_p_is_rejected_for_a_and_r():
    # With the neutral point as A, [S]B == R + [h]A reduces to [S]B == R, so
    # these signatures verify for any message when A and R are canonical.
    s = 5
    r = rv._encode_point(rv._scalar_mult(s, rv._BASE))
    sig = r + s.to_bytes(32, "little")
    assert rv.ed25519_verify(_IDENTITY, b"m", sig)
    assert not rv.ed25519_verify(_y_encoding(rv._P + 1), b"m", sig)  # A = neutral, y + p
    zero = (0).to_bytes(32, "little")
    assert rv.ed25519_verify(_IDENTITY, b"m", _IDENTITY + zero)
    assert not rv.ed25519_verify(_IDENTITY, b"m", _y_encoding(rv._P + 1) + zero)  # R = neutral, y + p


def test_a_or_r_not_on_the_curve_is_rejected():
    y = next(y for y in range(2, 100) if rv._recover_x(y, 0) is None)
    off_curve = _y_encoding(y)
    assert rv._decode_point(off_curve) is None
    seed, pub, msg, sig = (bytes.fromhex(x) for x in RFC8032_VECTORS[0])
    assert not rv.ed25519_verify(off_curve, msg, sig)
    assert not rv.ed25519_verify(pub, msg, off_curve + sig[32:])


def test_signature_with_s_equal_to_l_is_rejected():
    # S = L acts as S = 0: with A = R = neutral it would verify if accepted.
    assert rv.ed25519_verify(_IDENTITY, b"m", _IDENTITY + (0).to_bytes(32, "little"))
    assert not rv.ed25519_verify(_IDENTITY, b"m", _IDENTITY + rv._L.to_bytes(32, "little"))


def test_manifest_signed_by_a_trusted_key_is_accepted():
    key, m = Key(), manifest_bytes()
    doc = rv.verify_manifest(m, key.sig_doc(m), key.table())
    assert doc["version"] == "3.0.0"


def test_manifest_signed_by_another_key_under_a_trusted_id_is_rejected():
    trusted, attacker, m = Key(), Key(), manifest_bytes()
    with pytest.raises(ReleaseRejected, match="does not verify"):
        rv.verify_manifest(m, attacker.sig_doc(m), trusted.table())


def test_unknown_key_id_is_rejected():
    key, m = Key(), manifest_bytes()
    with pytest.raises(ReleaseRejected, match="not trusted"):
        rv.verify_manifest(m, key.sig_doc(m, key_id="dh-ci-9"), key.table())


def test_embedded_keys_are_valid_ed25519_points():
    assert set(TRUSTED_KEYS) == {"dh-ci-1", "dh-recovery-1"}
    for value in TRUSTED_KEYS.values():
        raw = rv.decode_public_key(value)
        assert raw is not None and len(raw) == 32
        assert rv._decode_point(raw) is not None


def test_embedded_keys_refuse_a_manifest_signed_by_any_other_key():
    key, m = Key(), manifest_bytes()
    for key_id in TRUSTED_KEYS:
        with pytest.raises(ReleaseRejected, match="does not verify"):
            rv.verify_manifest(m, key.sig_doc(m, key_id=key_id), TRUSTED_KEYS)


def test_a_table_value_that_is_not_a_public_key_refuses_every_manifest():
    key, m = Key(), manifest_bytes()
    for bad in ("not-a-key", base64.b64encode(bytes(31)).decode()):
        with pytest.raises(ReleaseRejected, match="not a valid public key"):
            rv.verify_manifest(m, key.sig_doc(m), {"dh-ci-1": bad})


@pytest.mark.parametrize("kwargs", [{"channel": "beta"}, {"product": "other"}])
def test_manifest_for_another_channel_or_product_is_rejected(kwargs):
    key = Key()
    m = manifest_bytes(**kwargs)
    with pytest.raises(ReleaseRejected, match="expected"):
        rv.verify_manifest(m, key.sig_doc(m), key.table())


def test_no_downgrade_and_no_lower_sequence():
    key, m = Key(), manifest_bytes(version="3.0.0", sequence=100)
    sig = key.sig_doc(m)
    with pytest.raises(ReleaseRejected, match="not newer"):
        rv.verify_manifest(m, sig, key.table(), installed_version="3.0.0")
    with pytest.raises(ReleaseRejected, match="lower than"):
        rv.verify_manifest(m, sig, key.table(), min_sequence=101)
    assert rv.verify_manifest(m, sig, key.table(), installed_version="2.9.9", min_sequence=100)


def test_reinstall_accepts_the_installed_version_but_never_an_older_one():
    key, m = Key(), manifest_bytes(version="3.0.0")
    sig = key.sig_doc(m)
    assert rv.verify_manifest(m, sig, key.table(), not_older_than="3.0.0")
    with pytest.raises(ReleaseRejected, match="older than installed"):
        rv.verify_manifest(m, sig, key.table(), not_older_than="3.0.1")


@pytest.mark.parametrize("installed", [
    {"installed_version": "3.0.0"}, {"not_older_than": "3.0.0"},
])
def test_lower_version_only_with_the_rollback_marker_and_a_higher_sequence(installed):
    key = Key()

    def check(min_sequence, **extra):
        m = manifest_bytes(version="2.3.0", sequence=600, **extra)
        return rv.verify_manifest(m, key.sig_doc(m), key.table(), min_sequence=min_sequence, **installed)

    assert check(500, rollback=True)["version"] == "2.3.0"
    for min_sequence, extra in ((500, {}), (500, {"rollback": "true"}), (600, {"rollback": True}),
                                (0, {"rollback": True})):
        with pytest.raises(ReleaseRejected):
            check(min_sequence, **extra)


@pytest.mark.parametrize("name,path", [
    ("install.sh", "stable/install.sh"),
    ("install.sh", "releases/3.0.0/../2.0.0/install.sh"),
    ("install.sh", "releases/3.0.0/%2e%2e/install.sh"),
    ("install.sh", "releases/3.0.0/install.sh?x=1"),
    ("install.sh", "releases/3.0.0/install.sh#x"),
    ("install.sh", "releases/3.0.0\\install.sh"),
    ("install.sh", "releases/3.0.0//install.sh"),
    ("install.sh", "releases/3.0.0/./install.sh"),
    ("install.sh", "releases/3.0.0/other.sh"),
    ("..", "releases/3.0.0/.."),
    ("a%2f", "releases/3.0.0/a%2f"),
    ("a\\b", "releases/3.0.0/a\\b"),
])
def test_signed_manifest_file_path_must_be_exactly_its_release_folder_and_name(name, path):
    key = Key()
    m = manifest_bytes(files={name: {"path": path, "size": 5, "sha256": "0" * 64}})
    with pytest.raises(ReleaseRejected, match="path other than"):
        rv.verify_manifest(m, key.sig_doc(m), key.table())


def test_deeply_nested_signature_json_is_a_rejection_not_a_crash():
    key = Key()
    with pytest.raises(ReleaseRejected, match="malformed"):
        rv.verify_manifest(manifest_bytes(), b"[" * 100000, key.table())


def test_file_size_or_hash_mismatch_is_rejected(tmp_path):
    entry = json.loads(manifest_bytes())["files"]["install.sh"]
    f = tmp_path / "install.sh"
    f.write_bytes(b"hello")
    rv.verify_file(f, entry)
    f.write_bytes(b"hellO")
    with pytest.raises(ReleaseRejected, match="sha256"):
        rv.verify_file(f, entry)
    f.write_bytes(b"hello!")
    with pytest.raises(ReleaseRejected, match="size"):
        rv.verify_file(f, entry)


def _write_release(tmp_path, key, payload=b"hello"):
    m = manifest_bytes()
    (tmp_path / "manifest.json").write_bytes(m)
    (tmp_path / "manifest.json.sig").write_bytes(key.sig_doc(m))
    (tmp_path / "keys.py").write_text(f"TRUSTED_KEYS = {key.table()!r}\n")
    (tmp_path / "install.sh").write_bytes(payload)
    return ["--manifest", str(tmp_path / "manifest.json"), "--sig", str(tmp_path / "manifest.json.sig"),
            "--keys", str(tmp_path / "keys.py"), "--file", str(tmp_path / "install.sh")]


def test_cli_exit_code_follows_the_file_check(tmp_path):
    key = Key()
    assert rv.main(_write_release(tmp_path, key)) == 0
    assert rv.main(_write_release(tmp_path, key, payload=b"evil!")) == 1


def test_cli_reads_the_shipped_key_table_without_importing_it():
    keys = rv.load_keys_file(Path(rv.__file__).with_name("release_keys.py"))
    assert keys == TRUSTED_KEYS


# --- CI signer (scripts/release_manifest.py) ------------------------------

def _signer_module():
    path = Path(__file__).resolve().parent.parent / "scripts" / "release_manifest.py"
    spec = importlib.util.spec_from_file_location("release_manifest", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _dist(tmp_path):
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "install.sh").write_bytes(b"#!/bin/sh\n")
    (dist / "device-handler-setup.exe").write_bytes(b"MZ" + bytes(100))
    return dist


def test_signer_output_verifies_with_the_client_verifier(tmp_path):
    rm, key = _signer_module(), Key()
    dist, out = _dist(tmp_path), tmp_path / "out"
    rm.sign_release(dist, out, "3.0.0", 7, lambda b: sign(key.seed, b), key.public, key.table())
    doc = rv.verify_manifest((out / "manifest.json").read_bytes(), (out / "manifest.json.sig").read_bytes(), key.table())
    assert doc["files"]["device-handler-setup.exe"]["path"] == "releases/3.0.0/device-handler-setup.exe"
    exe = dist / "device-handler-setup.exe"
    assert rv.verify_signature(key.table(), exe.read_bytes(), (out / "device-handler-setup.exe.sig").read_bytes()) == "dh-ci-1"


def test_signer_refuses_a_key_missing_from_the_table(tmp_path):
    rm, key, other = _signer_module(), Key(), Key()
    with pytest.raises(rm.SigningRefused):
        rm.sign_release(_dist(tmp_path), tmp_path / "out", "3.0.0", 7,
                        lambda b: sign(key.seed, b), key.public, other.table())


def test_signer_self_check_fails_when_signatures_do_not_match(tmp_path):
    rm, key, other = _signer_module(), Key(), Key()
    with pytest.raises(ReleaseRejected):
        rm.sign_release(_dist(tmp_path), tmp_path / "out", "3.0.0", 7,
                        lambda b: sign(other.seed, b), key.public, key.table())


def test_version_with_non_ascii_digits_is_rejected():
    key, m = Key(), manifest_bytes(version="3.١.0")  # Arabic-Indic digit one
    with pytest.raises(ReleaseRejected, match="not X.Y.Z"):
        rv.verify_manifest(m, key.sig_doc(m), key.table())


def test_beta_to_stable_upgrade_is_allowed_and_an_older_beta_is_refused():
    key = Key()
    stable = manifest_bytes(version="2.3.0", sequence=600)
    assert rv.verify_manifest(stable, key.sig_doc(stable), key.table(),
                              installed_version="2.3.0-beta.2", min_sequence=500)
    beta = manifest_bytes(version="2.3.0-beta.2", sequence=700, channel="beta")
    with pytest.raises(ReleaseRejected, match="not newer"):
        rv.verify_manifest(beta, key.sig_doc(beta), key.table(), channel="beta", installed_version="2.3.0")
    assert rv.verify_manifest(beta, key.sig_doc(beta), key.table(), channel="beta",
                              installed_version="2.3.0-beta.1", min_sequence=600)


@pytest.mark.parametrize("version,channel", [
    ("2.3.0", "beta"), ("2.3.0-beta.1", "stable"), ("2.3.0-beta.01", "beta"), ("2.3.0-rc.1", "beta"),
])
def test_version_kind_must_match_its_channel(version, channel):
    key, m = Key(), manifest_bytes(version=version, channel=channel)
    with pytest.raises(ReleaseRejected):
        rv.verify_manifest(m, key.sig_doc(m), key.table(), channel=channel)
