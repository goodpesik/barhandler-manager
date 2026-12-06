"""scripts/release_storage.py: the shared-bucket prefix guard, the publish
order, retention and the rollback re-signing."""

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

from src import release_verify as rv
from tests._release_signing import Key, manifest_bytes, sign

_SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"


def _load(name):
    if str(_SCRIPTS) not in sys.path:
        sys.path.insert(0, str(_SCRIPTS))
    spec = importlib.util.spec_from_file_location(name, _SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


rs = _load("release_storage")
rm = _load("release_manifest")


class FakeStorage:
    """In-memory bucket; records every write in order and applies the same
    key guards as the real one."""

    def __init__(self, objects=None, versions=()):
        self.objects = dict(objects or {})
        self.versions = list(versions)
        self.events = []
        self.deleted = []

    def put(self, upload):
        rs.guard_key(upload.key)
        self.objects[upload.key] = upload.local.read_bytes()
        self.events.append(upload.key)

    def copy(self, src_key, dst_key, cache_control):
        self.objects[rs.guard_key(dst_key)] = self.objects[rs.guard_key(src_key)]
        self.events.append(dst_key)

    def get(self, key, local):
        if rs.guard_key(key) not in self.objects:
            return False
        local.write_bytes(self.objects[key])
        return True

    def release_versions(self):
        return list(self.versions)

    def delete_release(self, version):
        rs.guard_release_dir(version)
        self.deleted.append(version)


def test_aws_storage_refuses_every_key_outside_its_prefix(tmp_path):
    calls = []
    storage = rs.AwsCliStorage("petshandler", "sfo3", run=lambda cmd, **kw: calls.append(cmd))
    local = tmp_path / "f"
    local.write_bytes(b"x")
    for key in ("petshandler/uploads/a.png", "device-handler/../uploads/a.png",
                "device-handler//a", "/device-handler/a", "device-handler/"):
        with pytest.raises(rs.StorageRefused):
            storage.put(rs.Upload(local, key, rs.SHORT))
        with pytest.raises(rs.StorageRefused):
            storage.copy("device-handler/releases/3.0.0/a", key, rs.SHORT)
    for version in ("../uploads", "3.0", "", "3.0.0/../../x"):
        with pytest.raises(rs.StorageRefused):
            storage.delete_release(version)
    assert calls == []

    storage.put(rs.Upload(local, "device-handler/stable/install.sh", rs.SHORT))
    storage.delete_release("2.3.0")
    assert "s3://petshandler/device-handler/stable/install.sh" in calls[0]
    assert "s3://petshandler/device-handler/releases/2.3.0/" in calls[1]


def _release(tmp_path, version="3.0.0", **manifest_extra):
    dist, signed = tmp_path / "dist", tmp_path / "signed"
    dist.mkdir()
    signed.mkdir()
    for name in ("device-handler-setup.exe", "install.sh", "barhandler-manager.tar.gz"):
        (dist / name).write_bytes(name.encode())
        (signed / f"{name}.sig").write_bytes(b"{}")
    (signed / "manifest.json").write_bytes(manifest_bytes(version=version, sequence=700, **manifest_extra))
    (signed / "manifest.json.sig").write_bytes(b"sig")
    notes = tmp_path / "notes.html"
    notes.write_bytes(b"<p>notes</p>")
    return dist, signed, notes


def test_publish_switches_the_channel_manifest_last_after_the_public_check(tmp_path):
    storage = FakeStorage()
    dist, signed, notes = _release(tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    rs.publish(storage, "3.0.0", dist, signed, notes,
               verify=lambda v: storage.events.append(f"verify {v}"), work=work)

    events = storage.events
    checked = events.index("verify 3.0.0")
    assert all(e.startswith("device-handler/releases/3.0.0/") for e in events[:checked])
    assert len(events[:checked]) == 3 * 2 + 3
    assert events[checked + 1:-2] == ["device-handler/stable/install.sh", "device-handler/stable/device-handler-setup.exe"]
    assert events[-2:] == ["device-handler/stable/manifest.json.sig", "device-handler/stable/manifest.json"]


def test_publish_refuses_a_version_not_newer_than_the_channel(tmp_path):
    storage = FakeStorage({"device-handler/stable/manifest.json": manifest_bytes(version="3.0.0")})
    dist, signed, notes = _release(tmp_path)
    with pytest.raises(rs.StorageRefused):
        rs.publish(storage, "3.0.0", dist, signed, notes, verify=lambda v: None, work=tmp_path)
    assert storage.events == []


@pytest.mark.parametrize("stable_sequence,extra", [(700, {}), (100, {"rollback": True})])
def test_publish_refuses_a_sequence_not_above_stable_or_a_rollback_marker(tmp_path, stable_sequence, extra):
    storage = FakeStorage({"device-handler/stable/manifest.json": manifest_bytes(version="2.3.0", sequence=stable_sequence)})
    dist, signed, notes = _release(tmp_path, **extra)
    with pytest.raises(rs.StorageRefused):
        rs.publish(storage, "3.0.0", dist, signed, notes, verify=lambda v: None, work=tmp_path)
    assert storage.events == []


def test_aws_storage_refuses_a_bucket_other_than_petshandler():
    with pytest.raises(rs.StorageRefused):
        rs.AwsCliStorage("petshandler-backups", "sfo3", run=lambda cmd, **kw: None)


def test_prune_keeps_the_newest_ten_and_the_protected_ones():
    versions = [f"2.{minor}.0" for minor in range(1, 14)] + ["3.0.0"]  # 14, semver order != text order
    storage = FakeStorage(versions=versions)
    deleted = rs.prune(storage, keep=10, protect=["2.2.0"])
    assert deleted == ["2.1.0", "2.3.0", "2.4.0"]


def test_beta_publish_writes_only_beta_and_its_release_folder(tmp_path):
    stable = manifest_bytes(version="2.2.1", sequence=600)
    storage = FakeStorage({"device-handler/stable/manifest.json": stable})
    dist, signed, notes = _release(tmp_path, version="2.3.0-beta.1", channel="beta")
    work = tmp_path / "work"
    work.mkdir()
    rs.publish(storage, "2.3.0-beta.1", dist, signed, notes, verify=lambda v: None, work=work, channel="beta")

    assert not [e for e in storage.events if not e.startswith(("device-handler/beta/", "device-handler/releases/2.3.0-beta.1/"))]
    assert "device-handler/beta/install.sh" in storage.events
    assert storage.events[-2:] == ["device-handler/beta/manifest.json.sig", "device-handler/beta/manifest.json"]
    assert storage.objects["device-handler/stable/manifest.json"] == stable


@pytest.mark.parametrize("version,manifest_channel,channel", [
    ("3.0.0", "beta", "beta"),                # a stable version is never a beta
    ("3.0.0-beta.1", "beta", "stable"),       # a beta never reaches stable
    ("3.0.0-beta.1", "stable", "beta"),       # signed for another channel
])
def test_publish_refuses_a_version_or_manifest_of_the_other_channel(tmp_path, version, manifest_channel, channel):
    storage = FakeStorage()
    dist, signed, notes = _release(tmp_path, version=version, channel=manifest_channel)
    with pytest.raises(rs.StorageRefused):
        rs.publish(storage, version, dist, signed, notes, verify=lambda v: None, work=tmp_path, channel=channel)
    assert storage.events == []


def test_beta_release_folders_pass_the_guards_and_nothing_else_does():
    assert rs.guard_release_dir("2.3.0-beta.1") == "device-handler/releases/2.3.0-beta.1/"
    for bad in ("2.3.0-beta.1/../../x", "2.3.0-rc.1", "2.3.0-beta.", "2.3.0-beta.01", "../2.3.0", "2.3.0-beta.1/"):
        with pytest.raises(rs.StorageRefused):
            rs.guard_release_dir(bad)
    for bad in ("alpha", "../stable", "", "releases"):
        with pytest.raises(rs.StorageRefused):
            rs.channel_prefix(bad)


def test_prune_keeps_every_version_a_channel_manifest_names(tmp_path):
    versions = [f"2.{minor}.0" for minor in range(1, 6)] + ["2.6.0-beta.1", "2.6.0-beta.2", "3.0.0-beta.1"]
    storage = FakeStorage({
        "device-handler/stable/manifest.json": manifest_bytes(version="2.1.0"),
        "device-handler/beta/manifest.json": manifest_bytes(version="2.6.0-beta.1", channel="beta"),
    }, versions=versions)
    deleted = rs.prune_releases(storage, tmp_path, keep=2, protect=["2.5.0"])
    # newest two: 3.0.0-beta.1, 2.6.0-beta.2; protected: 2.5.0; served: 2.1.0, 2.6.0-beta.1
    assert deleted == ["2.2.0", "2.3.0", "2.4.0"]


def test_republish_resigns_the_old_release_with_a_higher_sequence(tmp_path):
    key = Key()
    old = manifest_bytes(version="2.3.0", sequence=100)
    bad = manifest_bytes(version="3.0.0", sequence=500)
    storage = FakeStorage({
        "device-handler/releases/2.3.0/manifest.json": old,
        "device-handler/releases/2.3.0/manifest.json.sig": key.sig_doc(old),
        "device-handler/releases/2.3.0/install.sh": b"hello",
        "device-handler/stable/manifest.json": bad,
    })
    resign = lambda m, s, seq: rm.resign_manifest(  # noqa: E731
        m, s, seq, lambda b: sign(key.seed, b), key.public, key.table())
    published = rs.republish(storage, "2.3.0", resign, verify=lambda v: rv.parse_manifest(old),
                             work=tmp_path, now=lambda: 50)

    doc = rv.verify_manifest(published, storage.objects["device-handler/stable/manifest.json.sig"],
                             key.table(), min_sequence=501)
    assert (doc["version"], doc["sequence"], doc["rollback"]) == ("2.3.0", 501, True)
    assert rv.verify_manifest(published, storage.objects["device-handler/stable/manifest.json.sig"],
                              key.table(), installed_version="3.0.0", min_sequence=500)
    assert doc["files"] == rv.parse_manifest(old)["files"]
    assert storage.objects["device-handler/stable/manifest.json"] == published
    assert storage.objects["device-handler/stable/install.sh"] == b"hello"
    assert storage.events[-1] == "device-handler/stable/manifest.json"


def test_resign_refuses_a_sequence_that_does_not_grow():
    key = Key()
    old = manifest_bytes(version="2.3.0", sequence=100)
    with pytest.raises(rm.SigningRefused):
        rm.resign_manifest(old, key.sig_doc(old), 100, lambda b: sign(key.seed, b), key.public, key.table())


def test_aws_storage_get_treats_only_a_missing_object_as_absent(tmp_path):
    def run(cmd, **kw):
        return subprocess.CompletedProcess(
            cmd, 1, "", "An error occurred (403) when calling the HeadObject operation: Forbidden",
        )
    with pytest.raises(rs.StorageRefused, match="lacks read/list permission"):
        rs.AwsCliStorage("petshandler", "sfo3", run=run).get("device-handler/stable/manifest.json", tmp_path / "m")


@pytest.mark.parametrize("base", [
    "https://downloads.example.com/device-handler",
    "http://downloads.barhandler.com/device-handler",
])
def test_main_refuses_any_downloads_base_but_ours(monkeypatch, base):
    monkeypatch.setenv("DOWNLOADS_BASE", base)
    monkeypatch.setattr(rs, "AwsCliStorage", lambda *a: pytest.fail("storage reached"))
    assert rs.main(["prune"]) == 1


@pytest.mark.parametrize("stderr,expected", [
    ("An error occurred (404) when calling the HeadObject operation: Not Found", False),
    ("An error occurred (NoSuchKey) when calling the HeadObject operation: none", False),
    ("Could not connect to the endpoint URL: 404 retries left", rs.StorageRefused),
])
def test_aws_storage_get_reads_the_missing_key_from_the_head_object_error(tmp_path, stderr, expected):
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 254, "", stderr)
    storage = rs.AwsCliStorage("petshandler", "sfo3", run=run)
    if expected is False:
        assert storage.get("device-handler/stable/manifest.json", tmp_path / "m") is False
    else:
        with pytest.raises(expected):
            storage.get("device-handler/stable/manifest.json", tmp_path / "m")
    assert len(calls) == 1 and "head-object" in calls[0]
