"""Release version rules of the publish workflow and the version-bump check.

    git tag --list 'v*' | python scripts/release_version.py check --version 2.3.0-beta.1 [--channel beta]
    git tag --list 'v*' | python scripts/release_version.py previous --version 2.3.0

`check` prints the release channel (exit 0) or refuses (exit 1):
- VERSION is X.Y.Z (channel stable) or X.Y.Z-beta.N (channel beta); a
  `--channel` that is given must match it;
- the version is not tagged yet and is above the highest tag of its own
  channel (semver order: X.Y.Z-beta.N < X.Y.Z), so a stable hotfix can
  still follow a beta of the next version;
- a beta is also above the highest stable tag (a beta of an already
  released version could never be installed).

`previous` prints the tag the release notes start from: the highest stable
tag below a stable version (its notes cover the whole beta cycle), the
highest tag of any kind below a beta. Empty when there is none.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Iterable, Optional

_REPO = Path(__file__).resolve().parent.parent
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from src import release_verify  # noqa: E402


class VersionRefused(Exception):
    pass


def channel_for(version: str) -> str:
    return release_verify.BETA_CHANNEL if release_verify.is_prerelease(version) else release_verify.CHANNEL


def _tagged_versions(tags: Iterable[str]) -> list:
    versions = (t.strip().removeprefix("v") for t in tags)
    return [v for v in versions if release_verify.is_strict_version(v)]


def _highest(versions: Iterable[str]) -> Optional[str]:
    return max(versions, key=release_verify.parse_version, default=None)


def check(version: str, tags: Iterable[str], channel: str = "") -> str:
    """The channel `version` is published to; VersionRefused with the
    reason otherwise."""
    if not release_verify.is_strict_version(version):
        raise VersionRefused(f"VERSION must be X.Y.Z or X.Y.Z-beta.N, got {version!r}")
    derived = channel_for(version)
    if channel and channel != derived:
        raise VersionRefused(f"channel {channel} needs a {'X.Y.Z-beta.N' if channel == 'beta' else 'X.Y.Z'} VERSION, got {version}")
    tagged = _tagged_versions(tags)
    if version in tagged:
        raise VersionRefused(f"v{version} is already tagged; bump VERSION")
    same = _highest(v for v in tagged if channel_for(v) == derived)
    if same is not None and not release_verify.is_newer(version, same):
        raise VersionRefused(f"VERSION {version} is not above the latest {derived} tag v{same}; bump VERSION")
    if derived == release_verify.BETA_CHANNEL:
        stable = _highest(v for v in tagged if channel_for(v) == release_verify.CHANNEL)
        if stable is not None and not release_verify.is_newer(version, stable):
            raise VersionRefused(f"beta {version} is not above the latest stable tag v{stable}")
    return derived


def previous_tag(version: str, tags: Iterable[str]) -> str:
    below = [v for v in _tagged_versions(tags) if release_verify.is_newer(version, v)]
    if channel_for(version) == release_verify.CHANNEL:
        below = [v for v in below if channel_for(v) == release_verify.CHANNEL]
    highest = _highest(below)
    return f"v{highest}" if highest else ""


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(description="Device Handler release version rules.")
    parser.add_argument("command", choices=("check", "previous"))
    parser.add_argument("--version", required=True)
    parser.add_argument("--channel", default="")
    args = parser.parse_args(argv)
    tags = sys.stdin.read().split()
    try:
        if args.command == "check":
            print(check(args.version, tags, args.channel.strip()))
        else:
            print(previous_tag(args.version, tags))
    except VersionRefused as e:
        print(f"::error::{e}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
