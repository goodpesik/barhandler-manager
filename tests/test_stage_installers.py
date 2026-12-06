"""Staged installers: the embedded verifier is the shipped one, a download
that does not match the signed manifest is never handed on, and the
generated update.sh runs only a verified installer.

The shell parts run for real in bash against a local file:// "storage";
PowerShell is not available here, so install.ps1 is checked for its embedded
copy only."""

import hashlib
import importlib.util
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from tests._release_signing import Key, manifest_bytes

REPO = Path(__file__).resolve().parent.parent
VERIFIER = (REPO / "src" / "release_verify.py").read_text(encoding="utf-8")
KEYS = (REPO / "src" / "release_keys.py").read_text(encoding="utf-8")


def _stager():
    spec = importlib.util.spec_from_file_location("stage_installers", REPO / "scripts" / "stage_installers.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _bash(script: str, **env) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", "-c", "set -euo pipefail\n" + script],
        capture_output=True, text=True, env={"PATH": "/usr/bin:/bin", **env}, timeout=60,
    )


def _fetch_block(key: Key) -> str:
    keys_text = f"TRUSTED_KEYS = {key.table()!r}\n"
    fetch = (REPO / "installers" / "release-fetch.sh").read_text(encoding="utf-8")
    return _stager().staged_fetch_block(fetch, VERIFIER, keys_text)


def _serve(root: Path, key: Key, files: dict, served: dict, version="3.0.0") -> str:
    """A storage folder: signed stable/manifest.json naming `files`, and
    releases/<version>/ holding `served` (what the network hands out)."""
    entries = {
        name: {"path": f"releases/{version}/{name}", "size": len(body), "sha256": hashlib.sha256(body).hexdigest()}
        for name, body in files.items()
    }
    m = manifest_bytes(version=version, files=entries)
    (root / "stable").mkdir(parents=True)
    (root / "stable" / "manifest.json").write_bytes(m)
    (root / "stable" / "manifest.json.sig").write_bytes(key.sig_doc(m))
    (root / "releases" / version).mkdir(parents=True)
    for name, body in served.items():
        (root / "releases" / version / name).write_bytes(body)
    return root.as_uri()


def test_staged_installers_embed_the_shipped_verifier_and_keys_byte_for_byte(tmp_path):
    out = tmp_path / "dist"
    _stager().stage(out)
    for name in ("install.sh", "install-android.sh"):
        dest = tmp_path / name
        dest.mkdir()
        done = _bash(
            # The function ends right after the keys here-document (the key
            # table itself has a line starting with "}").
            f"source <(sed -n '/^write_release_verifier() {{/,/^BHM_RELEASE_KEYS_PY$/p' '{out / name}'; echo '}}')\n"
            f"write_release_verifier '{dest}'",
        )
        assert done.returncode == 0, done.stderr
        assert (dest / "release_verify.py").read_text(encoding="utf-8") == VERIFIER, name
        assert (dest / "release_keys.py").read_text(encoding="utf-8") == KEYS, name
    ps1 = (out / "install.ps1").read_text(encoding="utf-8")
    embedded = dict(re.findall(r"\$(verifier|keys) = @'\n(.*?)\n'@", ps1, re.DOTALL))
    assert embedded["verifier"] + "\n" == VERIFIER
    assert embedded["keys"] + "\n" == KEYS


def _fetch(tmp_path: Path, key: Key, base: str, floor: str = "", **env) -> tuple[subprocess.CompletedProcess, Path]:
    """Run the staged fetch_verified for the archive as an installer does
    (`floor` = the installed version, RELEASE_FLOOR); returns the run and the
    archive path it would hand on."""
    work = tmp_path / "work"
    work.mkdir()
    done = _bash(
        _fetch_block(key) + f"""
mkdir '{work}/verify'
write_release_verifier '{work}/verify'
RELEASE_VERIFY=('{sys.executable}' -I '{work}/verify/release_verify.py' --keys '{work}/verify/release_keys.py')
RELEASE_FLOOR='{floor}'
fetch_verified barhandler-manager.tar.gz '{work}'
""",
        BHM_DOWNLOADS_BASE=base, **env,
    )
    return done, work / "barhandler-manager.tar.gz"


@pytest.mark.parametrize("tampered", [False, True])
def test_installer_hands_on_only_an_archive_that_matches_the_signed_manifest(tmp_path, tampered):
    key = Key()
    archive = b"release archive bytes"
    base = _serve(tmp_path / "srv", key, {"barhandler-manager.tar.gz": archive},
                  {"barhandler-manager.tar.gz": b"release archive bytez" if tampered else archive})
    done, got = _fetch(tmp_path, key, base)
    assert (done.returncode == 0) is not tampered, done.stderr
    assert got.exists() is not tampered


@pytest.mark.parametrize("tamper", ["manifest", "signature"])
def test_a_tampered_manifest_or_signature_downloads_and_hands_on_nothing(tmp_path, tamper):
    key = Key()
    archive = b"release archive bytes"
    base = _serve(tmp_path / "srv", key, {"barhandler-manager.tar.gz": archive},
                  {"barhandler-manager.tar.gz": archive})
    stable = tmp_path / "srv" / "stable"
    manifest = (stable / "manifest.json").read_bytes()
    if tamper == "manifest":
        (stable / "manifest.json").write_bytes(manifest.replace(b'"sequence": 100', b'"sequence": 900'))
    else:
        # Same key id, signed by a key that is not the trusted one.
        (stable / "manifest.json.sig").write_bytes(Key().sig_doc(manifest))
    done, got = _fetch(tmp_path, key, base)
    assert done.returncode != 0
    assert not got.exists()


@pytest.mark.parametrize("min_sequence,accepted", [("100", True), ("101", False), ("", True)])
def test_the_sequence_floor_from_the_manager_is_enforced(tmp_path, min_sequence, accepted):
    """The served manifest has sequence 100; BHM_MIN_SEQUENCE is the last
    one the manager accepted."""
    key = Key()
    archive = b"release archive bytes"
    base = _serve(tmp_path / "srv", key, {"barhandler-manager.tar.gz": archive},
                  {"barhandler-manager.tar.gz": archive})
    done, got = _fetch(tmp_path, key, base, BHM_MIN_SEQUENCE=min_sequence)
    assert (done.returncode == 0) is accepted, done.stderr
    assert got.exists() is accepted


@pytest.mark.parametrize("pinned", [True, False])
def test_a_pinned_manifest_is_the_only_one_taken(tmp_path, pinned):
    """BHM_EXPECT_MANIFEST_SHA256 = the manifest the manager verified. Any
    other manifest bytes are refused before a release file is requested."""
    key = Key()
    archive = b"release archive bytes"
    base = _serve(tmp_path / "srv", key, {"barhandler-manager.tar.gz": archive},
                  {"barhandler-manager.tar.gz": archive})
    served = (tmp_path / "srv" / "stable" / "manifest.json").read_bytes()
    pin = hashlib.sha256(served if pinned else served + b" ").hexdigest()
    work, requests = tmp_path / "work", tmp_path / "requests.log"
    work.mkdir()
    done = _bash(
        _fetch_block(key) + f"""
eval "real_$(declare -f release_download)"
release_download() {{ echo "$1" >> '{requests}'; real_release_download "$@"; }}
mkdir '{work}/verify'
write_release_verifier '{work}/verify'
RELEASE_VERIFY=('{sys.executable}' -I '{work}/verify/release_verify.py' --keys '{work}/verify/release_keys.py')
RELEASE_FLOOR=""
fetch_verified barhandler-manager.tar.gz '{work}'
""",
        BHM_DOWNLOADS_BASE=base, BHM_EXPECT_MANIFEST_SHA256=pin,
    )
    fetched_files = [u for u in requests.read_text().split() if "/releases/" in u]
    assert (done.returncode == 0) is pinned, done.stderr
    assert (work / "barhandler-manager.tar.gz").exists() is pinned
    assert bool(fetched_files) is pinned


def test_an_unstaged_installer_verifies_nothing(tmp_path):
    """The installers in git hold the marker where the verifier goes; run as
    the verifier, it refuses even a validly signed manifest."""
    ps1 = (REPO / "installers" / "install.ps1").read_text(encoding="utf-8")
    fetch = (REPO / "installers" / "release-fetch.sh").read_text(encoding="utf-8")
    unstaged = dict(re.findall(r"\$(verifier|keys) = @'\n(.*?)\n'@", ps1, re.DOTALL))["verifier"]
    assert unstaged == "@@RELEASE_VERIFY_PY@@"
    assert "<<'BHM_RELEASE_VERIFY_PY'\n@@RELEASE_VERIFY_PY@@\nBHM_RELEASE_VERIFY_PY" in fetch
    key = Key()
    m = manifest_bytes()
    (tmp_path / "manifest.json").write_bytes(m)
    (tmp_path / "manifest.json.sig").write_bytes(key.sig_doc(m))
    (tmp_path / "release_keys.py").write_text(f"TRUSTED_KEYS = {key.table()!r}\n", encoding="utf-8")
    (tmp_path / "release_verify.py").write_text(unstaged + "\n", encoding="utf-8")
    done = subprocess.run(
        [sys.executable, "-I", str(tmp_path / "release_verify.py"), "--manifest", str(tmp_path / "manifest.json"),
         "--sig", str(tmp_path / "manifest.json.sig"), "--keys", str(tmp_path / "release_keys.py")],
        capture_output=True, text=True, timeout=60,
    )
    assert done.returncode != 0
    assert done.stdout == ""


def test_staged_powershell_installer_is_pure_ascii_and_non_ascii_is_refused(tmp_path):
    """install.ps1 is served without BOM and may run as a file under Windows
    PowerShell 5.1 (ANSI code page); the update.ps1 it writes is its text."""
    stager = _stager()
    stager.stage(tmp_path)
    assert (tmp_path / "install.ps1").read_bytes().isascii()
    ps1 = (REPO / "installers" / "install.ps1").read_text(encoding="utf-8")
    with pytest.raises(stager.StagingRefused):
        stager.stage_powershell(ps1.replace("Write-Host", "Write-Host \u2014", 1), VERIFIER, KEYS)


def _script_install(tmp_path: Path, key: Key) -> Path:
    """A script install trusting `key`, with the update.sh the staged
    installer writes."""
    install_dir = tmp_path / "inst"
    (install_dir / "src").mkdir(parents=True)
    (install_dir / "src" / "release_verify.py").write_text(VERIFIER, encoding="utf-8")
    (install_dir / "src" / "release_keys.py").write_text(f"TRUSTED_KEYS = {key.table()!r}\n", encoding="utf-8")
    (install_dir / ".venv" / "bin").mkdir(parents=True)
    (install_dir / ".venv" / "bin" / "python").symlink_to(sys.executable)
    made = _bash(
        _fetch_block(key) + f"""
INSTALL_DIR='{install_dir}'
write_update_helper "$INSTALL_DIR/update.sh" install.sh '#!/usr/bin/env bash' /usr/local/bin
""",
    )
    assert made.returncode == 0, made.stderr
    return install_dir


@pytest.mark.parametrize("served_ok,installed,runs", [
    (True, "2.9.0", True),
    (False, "2.9.0", False),   # installer bytes differ from the manifest
    (True, "3.0.1", False),    # release older than the installed version
])
def test_update_helper_runs_only_a_verified_installer(tmp_path, served_ok, installed, runs):
    key = Key()
    ran = tmp_path / "ran"
    installer = f'#!/bin/bash\necho "$@" > "{ran}"\n'.encode()
    base = _serve(tmp_path / "srv", key, {"install.sh": installer},
                  {"install.sh": installer if served_ok else installer + b"echo tampered\n"})
    install_dir = _script_install(tmp_path, key)
    (install_dir / "VERSION").write_text(installed + "\n")
    done = subprocess.run(
        ["bash", str(install_dir / "update.sh")], capture_output=True, text=True, timeout=60,
        env={"PATH": "/usr/bin:/bin", "BHM_DOWNLOADS_BASE": base, "TMPDIR": str(tmp_path)},
    )
    assert (done.returncode == 0) is runs, done.stderr
    assert ran.exists() is runs
    if runs:
        assert ran.read_text().strip() == "--force"


def test_staging_refuses_a_file_that_would_end_its_here_document_early():
    stager = _stager()
    fetch = (REPO / "installers" / "release-fetch.sh").read_text(encoding="utf-8")
    with pytest.raises(stager.StagingRefused):
        stager.staged_fetch_block(fetch, VERIFIER + "BHM_RELEASE_VERIFY_PY\n", KEYS)
    ps1 = (REPO / "installers" / "install.ps1").read_text(encoding="utf-8")
    with pytest.raises(stager.StagingRefused):
        stager.stage_powershell(ps1, VERIFIER, KEYS + "'@\n")


def test_update_helper_finds_a_temp_folder_without_tmpdir(tmp_path):
    """Termux: no /tmp and, in the service context, no TMPDIR; the helper
    falls back to $PREFIX/tmp."""
    key = Key()
    ran = tmp_path / "ran"
    installer = f'#!/bin/bash\necho "$0" > "{ran}"\n'.encode()
    base = _serve(tmp_path / "srv", key, {"install.sh": installer}, {"install.sh": installer})
    install_dir = _script_install(tmp_path, key)
    prefix = tmp_path / "usr"
    (prefix / "tmp").mkdir(parents=True)
    done = subprocess.run(
        ["bash", str(install_dir / "update.sh")], capture_output=True, text=True, timeout=60,
        env={"PATH": "/usr/bin:/bin", "BHM_DOWNLOADS_BASE": base, "PREFIX": str(prefix)},
    )
    assert done.returncode == 0, done.stderr
    assert Path(ran.read_text().strip()).parent.parent == prefix / "tmp"


def test_update_helper_skips_a_temp_folder_it_cannot_write(tmp_path):
    """TMPDIR exists but is read-only: the helper falls through to the next
    candidate ($PREFIX/tmp here) instead of giving up."""
    if os.geteuid() == 0:
        pytest.skip("root writes into a read-only folder")
    key = Key()
    ran = tmp_path / "ran"
    installer = f'#!/bin/bash\necho "$0" > "{ran}"\n'.encode()
    base = _serve(tmp_path / "srv", key, {"install.sh": installer}, {"install.sh": installer})
    install_dir = _script_install(tmp_path, key)
    locked = tmp_path / "locked"
    locked.mkdir()
    locked.chmod(0o500)
    prefix = tmp_path / "usr"
    (prefix / "tmp").mkdir(parents=True)
    try:
        done = subprocess.run(
            ["bash", str(install_dir / "update.sh")], capture_output=True, text=True, timeout=60,
            env={"PATH": "/usr/bin:/bin", "BHM_DOWNLOADS_BASE": base,
                 "TMPDIR": str(locked), "PREFIX": str(prefix)},
        )
    finally:
        locked.chmod(0o700)
    assert done.returncode == 0, done.stderr
    assert Path(ran.read_text().strip()).parent.parent == prefix / "tmp"


def test_powershell_installer_passes_the_sequence_floor_to_the_verifier():
    """PowerShell cannot run here: check that Get-VerifiedRelease (copied into
    update.ps1 as is) adds --min-sequence from BHM_MIN_SEQUENCE, only for a
    plain number, and hands those arguments to the verifier."""
    ps1 = (REPO / "installers" / "install.ps1").read_text(encoding="utf-8")
    body = ps1[ps1.index("function Get-VerifiedRelease {"):]
    body = body[:body.index("\n}\n")]
    line = next(x for x in body.splitlines() if "--min-sequence" in x)
    assert "$floorArgs += @('--min-sequence', \"$env:BHM_MIN_SEQUENCE\")" in line
    guard = re.search(r"-match '([^']+)'", line).group(1)
    assert re.fullmatch(guard, "42")
    for bad in ("", "4a", "1; rm", "1" * 19):
        assert not re.fullmatch(guard, bad), bad
    assert re.search(r"--manifest \$manifest --sig \$sig @floorArgs", body)
    # The channel set first must survive the floor: every later line appends.
    assigned = [x.strip() for x in body.splitlines() if re.search(r"\$floorArgs \+?= ", x)]
    assert assigned[0] == "$floorArgs = @('--channel', $Channel)"
    assert all("$floorArgs += @(" in x for x in assigned[1:]) and len(assigned) == 4


def _serve_beta(root: Path, key: Key, body: bytes, version="3.0.0-beta.1") -> str:
    entries = {"barhandler-manager.tar.gz": {
        "path": f"releases/{version}/barhandler-manager.tar.gz", "size": len(body),
        "sha256": hashlib.sha256(body).hexdigest(),
    }}
    m = manifest_bytes(version=version, channel="beta", files=entries)
    (root / "beta").mkdir(parents=True)
    (root / "beta" / "manifest.json").write_bytes(m)
    (root / "beta" / "manifest.json.sig").write_bytes(key.sig_doc(m))
    (root / "releases" / version).mkdir(parents=True)
    (root / "releases" / version / "barhandler-manager.tar.gz").write_bytes(body)
    return root.as_uri()


@pytest.mark.parametrize("channel_env,floor,fetched", [
    ("beta", "", True),
    ("beta", "3.0.0-beta.1", True),    # an update over an install: channel AND floor reach the verifier
    ("beta", "3.0.0-beta.2", False),   # the floor still holds on beta
    ("", "", False),
    ("nightly", "", False),
])
def test_installer_reads_and_verifies_the_beta_manifest_only_on_the_beta_channel(tmp_path, channel_env, floor, fetched):
    """A stable-staged installer on BHM_CHANNEL=beta reads beta/ and asks
    the verifier for the beta channel, with the installed version as floor
    when there is one; without it (or with an unknown name, which means
    stable) it reads stable/, where nothing is published here."""
    key = Key()
    base = _serve_beta(tmp_path / "srv", key, b"beta archive")
    done, got = _fetch(tmp_path, key, base, floor=floor, BHM_CHANNEL=channel_env)
    assert (done.returncode == 0) is fetched, done.stderr
    assert got.exists() is fetched


@pytest.mark.parametrize("args,env,saved", [
    ("--force --channel beta", {}, "beta"),      # chosen by the person: saved
    ("--channel=beta", {}, "beta"),
    ("--force", {"BHM_CHANNEL": "beta"}, None),   # an update run: config.yaml stays as it was
    ("--force", {}, None),                        # stable default: nothing written
])
def test_installer_saves_only_a_chosen_channel_into_config(tmp_path, args, env, saved):
    install_dir = tmp_path / "inst"
    install_dir.mkdir()
    config = "server:\n  port: 9999\n# release_channel: comment stays\nrelease_channel: stable\n"
    (install_dir / "config.yaml").write_text(config)
    done = _bash(
        f"set -- {args}\nINSTALL_DIR='{install_dir}'\n" + _fetch_block(Key())
        + "\nsave_release_channel\necho \"channel=$RELEASE_CHANNEL\"",
        **env,
    )
    assert done.returncode == 0, done.stderr
    text = (install_dir / "config.yaml").read_text()
    if saved is None:
        assert text == config
    else:
        assert text == config.replace("release_channel: stable\n", "") + f"release_channel: {saved}\n"
    assert f"channel={saved or env.get('BHM_CHANNEL', 'stable')}" in done.stdout
