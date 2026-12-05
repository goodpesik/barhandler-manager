"""Staged installers: the embedded verifier is the shipped one, a download
that does not match the signed manifest is never handed on, and the
generated update.sh runs only a verified installer.

The shell parts run for real in bash against a local file:// "storage";
PowerShell is not available here, so install.ps1 is checked for its embedded
copy only."""

import hashlib
import importlib.util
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


@pytest.mark.parametrize("tampered", [False, True])
def test_installer_hands_on_only_an_archive_that_matches_the_signed_manifest(tmp_path, tampered):
    key = Key()
    archive = b"release archive bytes"
    base = _serve(tmp_path / "srv", key, {"barhandler-manager.tar.gz": archive},
                  {"barhandler-manager.tar.gz": b"release archive bytez" if tampered else archive})
    work = tmp_path / "work"
    work.mkdir()
    done = _bash(
        _fetch_block(key) + f"""
mkdir '{work}/verify'
write_release_verifier '{work}/verify'
RELEASE_VERIFY=('{sys.executable}' -I '{work}/verify/release_verify.py' --keys '{work}/verify/release_keys.py')
RELEASE_FLOOR=""
fetch_verified barhandler-manager.tar.gz '{work}'
""",
        BHM_DOWNLOADS_BASE=base,
    )
    assert (done.returncode == 0) is not tampered, done.stderr
    assert (work / "barhandler-manager.tar.gz").exists() is not tampered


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
    install_dir = tmp_path / "inst"
    (install_dir / "src").mkdir(parents=True)
    (install_dir / "src" / "release_verify.py").write_text(VERIFIER, encoding="utf-8")
    (install_dir / "src" / "release_keys.py").write_text(f"TRUSTED_KEYS = {key.table()!r}\n", encoding="utf-8")
    (install_dir / ".venv" / "bin").mkdir(parents=True)
    (install_dir / ".venv" / "bin" / "python").symlink_to(sys.executable)
    (install_dir / "VERSION").write_text(installed + "\n")
    made = _bash(
        _fetch_block(key) + f"""
INSTALL_DIR='{install_dir}'
write_update_helper "$INSTALL_DIR/update.sh" install.sh '#!/usr/bin/env bash' /usr/local/bin
""",
    )
    assert made.returncode == 0, made.stderr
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
