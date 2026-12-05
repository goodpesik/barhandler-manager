import json

import pytest

from src.services.update_check import (
    load_sequence, read_capped, save_sequence, configured_channel,
    UpdateChecker, is_newer, _parse_version, _strip_v,
)


def test_strip_v():
    assert _strip_v("v0.3.28") == "0.3.28"
    assert _strip_v("0.3.28") == "0.3.28"


def test_parse_version_orders_betas_below_their_release():
    """Semver precedence: beta.1 < beta.2 < beta.10 < the release itself <
    the next patch; an unknown suffix ranks below every beta of that
    release, garbage below everything."""
    order = ["garbage", "2.2.9", "2.3.0-rc", "2.3.0-beta.1", "2.3.0-beta.2",
             "2.3.0-beta.10", "2.3.0", "2.3.1-beta.1", "2.3.1"]
    assert sorted(order, key=_parse_version) == order
    assert _parse_version("0.3.28") == (0, 3, 28, 1, 0)
    assert _parse_version("garbage") == (0, 0, 0, 0, 0)
    assert is_newer("2.3.0", "2.3.0-beta.2")
    assert not is_newer("2.3.0-beta.2", "2.3.0")
    # Build metadata is ignored for ordering (semver).
    assert _parse_version("2.3.0+dev") == _parse_version("2.3.0")
    assert _parse_version("2.3.0-beta.2+dev") == _parse_version("2.3.0-beta.2")


def test_is_newer():
    assert is_newer("0.3.28", "0.3.0")
    assert is_newer("1.0.0", "0.99.99")
    assert not is_newer("0.3.0", "0.3.0")
    assert not is_newer("0.3.0", "0.3.28")


def test_snapshot_shape_before_check():
    c = UpdateChecker(current_version="0.3.0")
    snap = c.snapshot()
    assert snap["version"] == "0.3.0"
    assert snap["latest_version"] is None
    assert snap["has_update"] is False
    assert snap["release_url"] is None
    assert snap["release_published_at"] is None
    assert snap["checked_at"] is None


def test_has_update_true_when_latest_newer():
    c = UpdateChecker(current_version="0.3.0")
    c.latest_version = "0.3.28"
    assert c.has_update is True


def test_has_update_false_when_same_or_older():
    c = UpdateChecker(current_version="0.3.28")
    c.latest_version = "0.3.28"
    assert c.has_update is False
    c.latest_version = "0.3.0"
    assert c.has_update is False


# --- signed manifest source ----------------------------------------------

import asyncio  # noqa: E402

from src.release_verify import ReleaseRejected  # noqa: E402
from tests._release_signing import Key, manifest_bytes  # noqa: E402


def _checker(key, state_path, payload):
    c = UpdateChecker(current_version="2.3.0", keys=key.table(), state_path=state_path)

    async def fetch(_channel):
        return payload

    c._fetch = fetch
    return c


def test_accepted_manifest_sets_release_and_persists_sequence(tmp_path):
    key, state = Key(), tmp_path / "update_state.json"
    m = manifest_bytes(version="3.0.0", sequence=500)
    c = _checker(key, state, (m, key.sig_doc(m)))
    asyncio.run(c.check_once())
    assert c.has_update is True
    assert c.release_url.endswith("/releases/3.0.0/notes.html")
    assert c.verified_manifest["sequence"] == 500

    old = manifest_bytes(version="3.1.0", sequence=499)
    restarted = _checker(key, state, (old, key.sig_doc(old)))
    asyncio.run(restarted.check_once())
    assert restarted.latest_version is None


def test_signed_rollback_is_offered_and_the_floor_waits_for_the_install(tmp_path):
    key, state = Key(), tmp_path / "update_state.json"
    state.write_text('{"sequence": 500}', encoding="utf-8")
    m = manifest_bytes(version="2.2.0", sequence=600, rollback=True)
    c = _checker(key, state, (m, key.sig_doc(m)))
    asyncio.run(c.check_once())
    assert c.has_update is True
    assert c.last_sequence == 500  # the install path still sees 600 > floor

    plain = manifest_bytes(version="2.2.0", sequence=600)
    c = _checker(key, state, (plain, key.sig_doc(plain)))
    asyncio.run(c.check_once())
    assert c.has_update is False


def test_started_rollback_install_closes_the_gap_below_its_sequence(tmp_path):
    """Floor 500, rollback 2.2.0 at sequence 600 offered and its install
    started. Once 2.2.0 runs, the bad release's own manifest at sequence 550
    is refused before any network check raised the floor; a failed install
    (still on 2.3.0) can retry the same rollback."""
    key, state = Key(), tmp_path / "update_state.json"
    state.write_text('{"sequence": 500}', encoding="utf-8")
    rollback = manifest_bytes(version="2.2.0", sequence=600, rollback=True)
    c = _checker(key, state, (rollback, key.sig_doc(rollback)))
    asyncio.run(c.check_once())
    c.note_install_started(c.verified_manifest)

    failed = _checker(key, state, (rollback, key.sig_doc(rollback)))
    asyncio.run(failed.check_once())
    assert failed.last_sequence == 500 and failed.has_update is True

    bad = manifest_bytes(version="2.3.0", sequence=550)
    rolled_back = UpdateChecker(current_version="2.2.0", keys=key.table(), state_path=state)
    assert rolled_back.last_sequence == 600
    with pytest.raises(ReleaseRejected):
        rolled_back.verify(bad, key.sig_doc(bad))
    assert load_sequence(state) == 600


def test_rejected_manifest_leaves_no_update(tmp_path):
    key, attacker = Key(), Key()
    m = manifest_bytes(version="9.0.0")
    c = _checker(key, tmp_path / "s.json", (m, attacker.sig_doc(m)))
    asyncio.run(c.check_once())
    assert c.snapshot()["has_update"] is False
    assert not (tmp_path / "s.json").exists()


class _ChunkedStream:
    """aiohttp StreamReader stand-in: hands the body out in fixed chunks."""

    def __init__(self, body: bytes, chunk: int):
        self._body, self._chunk = body, chunk

    async def read(self, n: int) -> bytes:
        part = self._body[:min(n, self._chunk)]
        self._body = self._body[len(part):]
        return part


def test_body_in_several_chunks_is_read_whole_and_the_cap_holds_across_chunks():
    body = bytes(range(256)) * 40  # 10240 bytes
    assert asyncio.run(read_capped(_ChunkedStream(body, 1000), 10240)) == body
    assert asyncio.run(read_capped(_ChunkedStream(body, 1000), 10239)) is None


def test_corrupt_state_file_does_not_lower_the_floor(tmp_path):
    key, state = Key(), tmp_path / "update_state.json"
    m = manifest_bytes(version="3.0.0", sequence=500)
    asyncio.run(_checker(key, state, (m, key.sig_doc(m))).check_once())
    state.write_text("{broken", encoding="utf-8")
    old = manifest_bytes(version="3.1.0", sequence=499)
    restarted = _checker(key, state, (old, key.sig_doc(old)))
    assert restarted.last_sequence == 500
    asyncio.run(restarted.check_once())
    assert restarted.latest_version is None
    (tmp_path / "update_state.json.bak").write_text('{"sequence": 7}', encoding="utf-8")
    state.write_text('{"sequence": 500}', encoding="utf-8")
    assert _checker(key, state, None).last_sequence == 500  # a stale mirror never wins


@pytest.mark.parametrize("mirror_text", [None, "{broken", '{"sequence": 7}'])
def test_missing_corrupt_or_stale_copy_is_repaired_on_load(tmp_path, mirror_text):
    state, mirror = tmp_path / "update_state.json", tmp_path / "update_state.json.bak"
    state.write_text('{"sequence": 500}', encoding="utf-8")
    if mirror_text is not None:
        mirror.write_text(mirror_text, encoding="utf-8")
    assert load_sequence(state) == 500
    assert json.loads(mirror.read_text(encoding="utf-8")) == {"sequence": 500}
    state.write_text("{broken", encoding="utf-8")
    assert load_sequence(state) == 500
    assert json.loads(state.read_text(encoding="utf-8")) == {"sequence": 500}


def test_save_fsyncs_the_temp_file_before_the_rename(tmp_path, monkeypatch):
    import os

    events, real_fsync, real_replace = [], os.fsync, os.replace
    monkeypatch.setattr(os, "fsync", lambda fd: (events.append("fsync"), real_fsync(fd))[1])
    monkeypatch.setattr(os, "replace", lambda a, b: (events.append("replace"), real_replace(a, b))[1])
    assert save_sequence(tmp_path / "update_state.json", 5)
    # Per copy: the temp file, the rename, then the directory (POSIX).
    assert events == ["fsync", "replace", "fsync"] * 2


@pytest.mark.parametrize("env,config,expected", [
    ({"BHM_CHANNEL": "beta"}, {"release_channel": "stable"}, "beta"),   # env wins
    ({}, {"release_channel": " Beta "}, "beta"),
    ({}, {"release_channel": "nightly"}, "stable"),
    ({"BHM_CHANNEL": "../stable"}, {"release_channel": "beta"}, "stable"),
    ({"BHM_CHANNEL": " "}, {"release_channel": "beta"}, "beta"),
    ({}, {}, "stable"),
])
def test_channel_is_stable_unless_beta_is_named(env, config, expected):
    assert configured_channel(config, env) == expected


@pytest.mark.parametrize("installed,beta_version,expected", [
    ("2.3.0-beta.1", "2.3.0-beta.2", "2.3.0"),        # stable newer than the last beta
    ("2.2.1", "2.4.0-beta.1", "2.4.0-beta.1"),       # beta newer than stable
])
def test_beta_machine_reads_beta_and_stable_and_takes_the_highest(tmp_path, installed, beta_version, expected):
    key = Key()
    served = {
        "beta": manifest_bytes(version=beta_version, sequence=500, channel="beta"),
        "stable": manifest_bytes(version="2.3.0", sequence=600),
    }
    asked = []

    async def fetch(channel):
        asked.append(channel)
        return served[channel], key.sig_doc(served[channel])

    for channel in ("beta", "stable"):
        c = UpdateChecker(current_version=installed, keys=key.table(),
                          state_path=tmp_path / f"{channel}.json", channel=channel)
        c._fetch = fetch
        asyncio.run(c.check_once())
        if channel == "beta":
            assert (c.latest_version, c.has_update) == (expected, True)
    assert asked == ["beta", "stable", "stable"]  # a stable machine never reads beta


def test_older_stable_on_a_beta_machine_is_not_reported_as_latest(tmp_path):
    """Beta 2.3.0-beta.2 installed, the beta manifest unreachable, stable
    holds 2.2.1 signed later: its sequence raises the floor, but the latest
    release shown stays the running version."""
    key = Key()
    stable = manifest_bytes(version="2.2.1", sequence=600)

    async def fetch(channel):
        return (stable, key.sig_doc(stable)) if channel == "stable" else None

    c = UpdateChecker(current_version="2.3.0-beta.2", keys=key.table(),
                      state_path=tmp_path / "s.json", channel="beta")
    c._fetch = fetch
    asyncio.run(c.check_once())
    assert (c.latest_version, c.has_update, c.release_url) == ("2.3.0-beta.2", False, None)
    assert c.last_sequence == 600


def test_a_manifest_below_the_floor_is_reported_once_per_sequence(tmp_path, caplog):
    key, state = Key(), tmp_path / "s.json"
    state.write_text('{"sequence": 700}', encoding="utf-8")
    served = {"stable": manifest_bytes(version="2.3.0", sequence=600)}

    async def fetch(channel):
        m = served.get(channel)
        return (m, key.sig_doc(m)) if m else None

    c = UpdateChecker(current_version="2.4.0-beta.1", keys=key.table(), state_path=state, channel="beta")
    c._fetch = fetch
    caplog.set_level("WARNING", logger="update_check")
    for _ in range(3):
        asyncio.run(c.check_once())
    served["stable"] = manifest_bytes(version="2.3.1", sequence=650)
    asyncio.run(c.check_once())
    skipped = [r for r in caplog.records if "manifest skipped" in r.getMessage()]
    assert len(skipped) == 2
    assert c.latest_version is None and c.last_sequence == 700
