"""Stage the installers of a release: put the release verifier, the trusted
key table and the download address into install.sh, install-android.sh and
install.ps1.

Runs in the publish workflow before the installers are uploaded:

    python scripts/stage_installers.py --out dist/ [--channel beta]

`--channel` is the channel the staged installers follow when the person
running them names none (beta installers are served from beta/).

Single source: the installers embed src/release_verify.py and
src/release_keys.py byte for byte (bash: quoted here-documents, PowerShell:
single-quoted here-strings), so they run the very verifier and key table
the manager runs; there is no copy of either in git. The two shell
installers also get installers/release-fetch.sh, their shared verified
download. The installers in git hold only marker lines; unstaged, they
install nothing.

Refuses (exit 1, nothing written) when a marker is missing or doubled, when
an embedded file would end its here-document early, or when the staged
install.ps1 is not pure ASCII (it is served without BOM, and Windows
PowerShell 5.1 reads such a script in the ANSI code page).
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path
from typing import Optional

_REPO = Path(__file__).resolve().parent.parent
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from src import release_verify  # noqa: E402

SHELL_INSTALLERS = ("install.sh", "install-android.sh")
POWERSHELL_INSTALLER = "install.ps1"

FETCH_MARKER = "# @@RELEASE_FETCH_SH@@"
VERIFY_MARKER = "@@RELEASE_VERIFY_PY@@"
KEYS_MARKER = "@@RELEASE_KEYS_PY@@"
BASE_TOKEN = "@@DOWNLOADS_BASE@@"
CHANNEL_TOKEN = "@@RELEASE_CHANNEL@@"
SHELL_DELIMITERS = ("BHM_RELEASE_VERIFY_PY", "BHM_RELEASE_KEYS_PY")

# Put inside quotes in bash and PowerShell: no quote, $, backtick or space.
_SAFE_VALUE_RE = re.compile(r"[A-Za-z0-9:/._-]+")


class StagingRefused(Exception):
    pass


def _replace_line(text: str, marker: str, content: str) -> str:
    lines = text.split("\n")
    hits = [i for i, line in enumerate(lines) if line == marker]
    if len(hits) != 1:
        raise StagingRefused(f"marker {marker!r} found {len(hits)} times, expected once")
    lines[hits[0]] = content[:-1] if content.endswith("\n") else content
    return "\n".join(lines)


def _replace_token(text: str, token: str, value: str) -> str:
    if text.count(token) != 1:
        raise StagingRefused(f"token {token!r} found {text.count(token)} times, expected once")
    if not _SAFE_VALUE_RE.fullmatch(value):
        raise StagingRefused(f"value for {token!r} has characters unsafe inside quotes")
    return text.replace(token, value)


def _refuse_line(content: str, label: str, bad) -> None:
    for line in content.split("\n"):
        if bad(line):
            raise StagingRefused(f"{label} has a line that would end its here-document early")


def staged_fetch_block(
    fetch: str, verifier: str, keys: str, *,
    base: str = release_verify.DOWNLOADS_BASE, channel: str = release_verify.CHANNEL,
) -> str:
    """installers/release-fetch.sh with the verifier, keys and address in it."""
    for content, label in ((verifier, "release_verify.py"), (keys, "release_keys.py")):
        _refuse_line(content, label, lambda line: line in SHELL_DELIMITERS)
    block = _replace_line(fetch, VERIFY_MARKER, verifier)
    block = _replace_line(block, KEYS_MARKER, keys)
    block = _replace_token(block, BASE_TOKEN, base)
    return _replace_token(block, CHANNEL_TOKEN, channel)


def stage_shell(installer: str, fetch_block: str) -> str:
    return _replace_line(installer, FETCH_MARKER, fetch_block)


def stage_powershell(
    installer: str, verifier: str, keys: str, *,
    base: str = release_verify.DOWNLOADS_BASE, channel: str = release_verify.CHANNEL,
) -> str:
    for content, label in ((verifier, "release_verify.py"), (keys, "release_keys.py")):
        _refuse_line(content, label, lambda line: line.startswith("'@"))
    text = installer.removeprefix("﻿")  # served for `irm | iex`, no BOM
    text = _replace_line(text, VERIFY_MARKER, verifier)
    text = _replace_line(text, KEYS_MARKER, keys)
    text = _replace_token(text, BASE_TOKEN, base)
    text = _replace_token(text, CHANNEL_TOKEN, channel)
    if not text.isascii():
        line = next(n for n, row in enumerate(text.split("\n"), 1) if not row.isascii())
        raise StagingRefused(f"staged {POWERSHELL_INSTALLER} is not ASCII (line {line}), PowerShell 5.1 would misread it")
    return text


def stage(
    out: Path, repo: Path = _REPO, keys: Optional[str] = None, channel: str = release_verify.CHANNEL,
) -> list[Path]:
    """Write the three staged installers into `out`; returns their paths.
    `keys` replaces the text of src/release_keys.py (tests only)."""
    if channel not in release_verify.CHANNELS:
        raise StagingRefused(f"channel {channel!r} is not one of {', '.join(release_verify.CHANNELS)}")
    read = lambda rel: (repo / rel).read_text(encoding="utf-8")  # noqa: E731
    verifier = read("src/release_verify.py")
    keys = read("src/release_keys.py") if keys is None else keys
    fetch_block = staged_fetch_block(read("installers/release-fetch.sh"), verifier, keys, channel=channel)
    staged = {name: stage_shell(read(f"installers/{name}"), fetch_block) for name in SHELL_INSTALLERS}
    staged[POWERSHELL_INSTALLER] = stage_powershell(
        read(f"installers/{POWERSHELL_INSTALLER}"), verifier, keys, channel=channel,
    )
    out.mkdir(parents=True, exist_ok=True)
    written = []
    for name, text in staged.items():
        path = out / name
        path.write_bytes(text.encode("utf-8"))
        if name in SHELL_INSTALLERS:
            path.chmod(0o755)
        written.append(path)
    return written


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(description="Stage the Device Handler installers for a release.")
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--channel", default=release_verify.CHANNEL)
    args = parser.parse_args(argv)
    try:
        for path in stage(args.out, channel=args.channel):
            print(f"staged {path}")
    except (StagingRefused, OSError) as e:
        print(f"staging refused: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
