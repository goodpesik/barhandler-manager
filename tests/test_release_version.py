"""scripts/release_version.py: which VERSION may be published to which
channel, and where the release notes start."""

import importlib.util
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parent.parent / "scripts" / "release_version.py"
_spec = importlib.util.spec_from_file_location("release_version", _PATH)
release_version = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(release_version)

TAGS = ["v2.2.0", "v2.2.1", "v2.3.0-beta.1", "not-a-version"]


@pytest.mark.parametrize("version,channel,expected", [
    ("2.3.0-beta.2", "", "beta"),
    ("2.3.0", "", "stable"),          # a release is above its betas
    ("2.2.2", "stable", "stable"),    # a stable hotfix may follow the next version's beta
    ("2.3.0-beta.1", "", None),       # already tagged
    ("2.3.0-beta.0", "", None),       # below the latest beta
    ("2.2.1-beta.1", "", None),       # a beta of a released version
    ("2.2.1", "", None),              # not above the latest stable
    ("2.4.0", "beta", None),          # channel does not match VERSION
    ("2.4.0-beta.1", "stable", None),
    ("2.4", "", None),
])
def test_check_decides_the_channel_or_refuses(version, channel, expected):
    if expected is None:
        with pytest.raises(release_version.VersionRefused):
            release_version.check(version, TAGS, channel)
    else:
        assert release_version.check(version, TAGS, channel) == expected


def test_notes_of_a_stable_release_cover_the_whole_beta_cycle():
    assert release_version.previous_tag("2.3.0", TAGS) == "v2.2.1"
    assert release_version.previous_tag("2.3.0-beta.2", TAGS) == "v2.3.0-beta.1"
    assert release_version.previous_tag("2.0.0", TAGS) == ""
