"""PET-972 — offline mode is switched on from Petshandler and kept here.

The online app takes a device token from the server and hands it to the
manager; the manager keeps the secrets and the rest of the config in private
files, and refuses to switch off (or to update) while
operations made offline have not reached the server.
"""

from __future__ import annotations

import json
import logging
import os
import re
import socket
import stat
import subprocess
import urllib.error
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from src.constants import DEFAULT_API_KEY
from src.server import create_app
from src.routes import offline as offline_routes
from src.services import offline_secrets, offline_service, offline_state

KEY = {"X-Api-Key": DEFAULT_API_KEY}
PAYLOAD = {
    "appid": "bark-01",
    "deviceId": "till-7f3a",
    "deviceToken": "pho_secret_token_value",
    "apiBase": "https://api.petshandler.com/api",
    "shopName": "Барк",
    "expiresAt": "2027-09-30T00:00:00.000Z",
}


class FakeService:
    """The supervisor, reduced to what the routes and the busy guard use."""

    def __init__(self, queued, running=True, sync_answer=None, port=9898, health=None, startup=None):
        self.queued = queued
        self.health = health or {}
        self.fiscal_calls = []
        self.fiscal_answer = (200, b'{"registers": []}')
        self.port = port
        self.stopped = 0
        self.synced = 0
        self.nudged = 0
        self.sync_answer = sync_answer
        self.state = offline_service.OfflineServiceState(
            running=running,
            startup=startup or offline_service.STARTUP_RUNNING,
            extra={"queued": queued, "dataAsOf": "2026-10-10T00:05:00.000Z"},
        )

    def activation_changed(self):
        """FC-829 — start the till for the new activation now."""
        self.nudged += 1

    async def run_forever(self):
        return None

    async def stop(self):
        return None

    async def stop_service(self):
        self.stopped += 1

    async def refresh(self):
        return None if self.queued is None else {"queued": self.queued, **self.health}

    async def fiscal(self, method, path, body):
        self.fiscal_calls.append((method, path, body))
        if isinstance(self.fiscal_answer, Exception):
            raise self.fiscal_answer
        return self.fiscal_answer

    async def sync_now(self):
        """PET-1057 — what the service answered, or None when it could not."""
        self.synced += 1
        return self.sync_answer


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(offline_state, "APP_DIR", tmp_path)
    monkeypatch.delenv("BHM_OFFLINE_CONFIG_FILE", raising=False)
    return tmp_path


def _client(config, monkeypatch, service):
    """The app with the given supervisor (None = a build without the runtime)."""
    # Petshandler's runtime only: the FitStudioCRM till (FC-798) has tests of its own.
    monkeypatch.setattr(
        offline_service, "node_path",
        lambda root=None: Path(__file__) if service and (root is None or root.name == "petshandler") else Path("/no/node"),
    )
    monkeypatch.setattr(offline_service, "OfflineService", lambda *a, **k: service)
    return TestClient(create_app(config))


@pytest.fixture
def client_for(config, monkeypatch, home):
    stack = []

    def make(service):
        p = [
            patch("src.devices.scan.discover_usb", return_value=[]),
            patch("src.devices.scan.discover_network", return_value=[]),
            patch("src.devices.scan.discover_bluetooth", return_value=[]),
        ]
        for x in p:
            x.start()
            stack.append(x)
        c = _client(config, monkeypatch, service)
        c.__enter__()
        stack.append(c)
        return c

    yield make
    for x in reversed(stack):
        if isinstance(x, TestClient):
            x.__exit__(None, None, None)
        else:
            x.stop()


def test_activation_keeps_secrets_apart_from_the_config(client_for, home):
    c = client_for(FakeService(0))
    r = c.post("/offline/activate", json=PAYLOAD, headers=KEY)
    assert r.status_code == 200, r.text
    assert "pho_" not in r.text and "dataKey" not in r.text

    config_file = home / "offline" / "bark-01" / "config.json"
    stored = config_file.read_text(encoding="utf-8")
    # The config file holds no secret at all.
    assert "pho_secret_token_value" not in stored and "dataKey" not in stored
    # Only this user may read it.
    assert stat.S_IMODE(os.stat(config_file).st_mode) == 0o600

    full = offline_state.current_config()
    assert full["deviceToken"] == "pho_secret_token_value"
    assert len(__import__("base64").b64decode(full["dataKey"])) == 32
    assert full["dataDir"] == str(home / "offline" / "bark-01" / "data")
    assert full["deviceId"] == "till-7f3a"


def test_a_new_token_keeps_the_data_key(client_for):
    c = client_for(FakeService(0))
    c.post("/offline/activate", json=PAYLOAD, headers=KEY)
    first = offline_state.current_config()["dataKey"]
    again = c.post("/offline/activate", json={**PAYLOAD, "deviceToken": "pho_renewed"}, headers=KEY)
    assert again.status_code == 200
    now = offline_state.current_config()
    # The local copy was encrypted with the first key: it must stay.
    assert now["dataKey"] == first and now["deviceToken"] == "pho_renewed"


def test_another_shop_cannot_take_over_an_active_till(client_for):
    c = client_for(FakeService(0))
    c.post("/offline/activate", json=PAYLOAD, headers=KEY)
    r = c.post("/offline/activate", json={**PAYLOAD, "appid": "other-shop"}, headers=KEY)
    assert r.status_code == 400
    assert offline_state.active_appid() == "bark-01"


@pytest.mark.parametrize(
    "bad",
    [
        {"appid": "../etc"},
        {"appid": "a b"},
        {"deviceId": "x;rm"},
        {"deviceToken": "not-a-device-token"},
        {"apiBase": "http://api.petshandler.com/api"},
        {"apiBase": "https://evil.example/steal"},
        # Only the product's own servers: the manager's API key is public.
        {"apiBase": "https://evil.com/api"},
        {"apiBase": "https://api.petshandler.com.evil.com/api"},
        {"apiBase": "https://api.petshandler.com:8443/api"},
        # A newline would split a `security -i` line into two commands.
        {"appid": "bark-01\n"},
        {"deviceId": "till\n"},
        # Other products join PRODUCTS first (FitStudio, BarHandler: planned).
        {"product": "barhandler"},
    ],
)
def test_what_cannot_activate_is_refused(client_for, bad):
    c = client_for(FakeService(0))
    r = c.post("/offline/activate", json={**PAYLOAD, **bad}, headers=KEY)
    assert r.status_code == 400
    assert offline_state.active_appid() is None


def test_the_routes_need_the_managers_key(client_for):
    c = client_for(FakeService(0))
    assert c.post("/offline/activate", json=PAYLOAD).status_code in (401, 403)
    assert c.get("/offline/status").status_code in (401, 403)


def test_a_build_without_the_runtime_says_so(client_for):
    c = client_for(None)
    r = c.post("/offline/activate", json=PAYLOAD, headers=KEY)
    assert r.status_code == 409
    assert c.get("/offline/status", headers=KEY).json()["available"] is False


def test_status_says_where_the_offline_till_is_served(client_for):
    """PET-1055 — so the dashboard's link does not know the port by heart."""
    c = client_for(FakeService(0, port=9899))
    c.post("/offline/activate", json=PAYLOAD, headers=KEY)
    assert c.get("/offline/status", headers=KEY).json()["service"]["port"] == 9899


def test_the_real_service_says_the_port_it_was_given():
    """The fake above proves the route; this proves there is anything to take."""
    svc = offline_service.OfflineService(lambda: None, argv=["node", "main.js"], port=9123)
    assert svc.port == 9123


def test_status_shows_the_shop_and_the_queue_but_no_secret(client_for):
    c = client_for(FakeService(3))
    c.post("/offline/activate", json=PAYLOAD, headers=KEY)
    body = c.get("/offline/status", headers=KEY).json()
    assert body["activated"] and body["appid"] == "bark-01" and body["shopName"] == "Барк"
    assert body["service"]["queued"] == 3
    assert "pho_" not in json.dumps(body)


@pytest.mark.parametrize(
    "startup",
    [
        offline_service.STARTUP_IDLE,
        offline_service.STARTUP_STARTING,
        offline_service.STARTUP_RUNNING,
        offline_service.STARTUP_FAILED,
    ],
)
def test_status_says_how_the_till_stands_beyond_running(client_for, startup):
    """FC-829 — the online app tells a till coming up from a till that failed."""
    c = client_for(FakeService(0, running=False, startup=startup))
    c.post("/offline/activate", json=PAYLOAD, headers=KEY)
    assert c.get("/offline/status", headers=KEY).json()["service"]["startup"] == startup


def test_switching_on_tells_the_supervisor_to_start_the_till_now(client_for):
    """FC-829 — the supervisor reads the activation at the top of its loop,
    which may be a wait away: the button would appear with that delay."""
    svc = FakeService(0)
    c = client_for(svc)
    assert c.post("/offline/activate", json=PAYLOAD, headers=KEY).status_code == 200
    assert svc.nudged == 1


def test_a_refused_activation_does_not_start_anything(client_for):
    svc = FakeService(0)
    c = client_for(svc)
    assert c.post("/offline/activate", json={"appid": "bark-01"}, headers=KEY).status_code == 400
    assert svc.nudged == 0


def test_switching_off_waits_for_the_queue(client_for, home):
    svc = FakeService(2)
    c = client_for(svc)
    c.post("/offline/activate", json=PAYLOAD, headers=KEY)
    r = c.post("/offline/deactivate", headers=KEY)
    assert r.status_code == 409
    assert offline_state.active_appid() == "bark-01"
    assert svc.stopped == 0


def _local_copy(home, statuses):
    """The offline service's local copy, as it lays out its queue (status in plain text)."""
    import sqlite3

    data = home / "offline" / "bark-01" / "data"
    data.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(data / "offline.sqlite")
    con.execute(
        "CREATE TABLE outbox (seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL UNIQUE, kind TEXT NOT NULL,"
        " occurred_at TEXT NOT NULL, payload BLOB NOT NULL, status TEXT NOT NULL DEFAULT 'queued', result BLOB,"
        " attempts INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL)"
    )
    for i, st in enumerate(statuses):
        con.execute(
            "INSERT INTO outbox (id, kind, occurred_at, payload, status, updated_at) VALUES (?, 'sale', 't', x'00', ?, 't')",
            (f"op{i}", st),
        )
    con.commit()
    con.close()


def test_a_silent_service_with_unsent_operations_on_disk_is_not_switched_off(client_for, home):
    """The service does not answer (no secrets, so it never started): the queue is read from disk."""
    svc = FakeService(None)
    c = client_for(svc)
    c.post("/offline/activate", json=PAYLOAD, headers=KEY)
    _local_copy(home, ["queued", "applied", "queued"])
    r = c.post("/offline/deactivate", headers=KEY)
    assert r.status_code == 409 and "2" in r.json()["detail"]["message"]
    assert offline_state.active_appid() == "bark-01"


@pytest.mark.parametrize("statuses", [None, [], ["applied", "rejected"]])
def test_a_silent_service_with_nothing_unsent_is_switched_off(client_for, home, statuses):
    svc = FakeService(None)
    c = client_for(svc)
    c.post("/offline/activate", json=PAYLOAD, headers=KEY)
    if statuses is not None:
        _local_copy(home, statuses)
    assert c.post("/offline/deactivate", headers=KEY).status_code == 200
    assert offline_state.active_appid() is None


def test_an_update_waits_for_unsent_operations_on_disk_when_the_service_is_down(client_for, home):
    c = client_for(FakeService(None))
    c.post("/offline/activate", json=PAYLOAD, headers=KEY)
    _local_copy(home, ["queued", "queued", "queued", "applied"])
    body = c.get("/busy").json()
    assert body["busy"] is True and "3" in body["message"]


def test_a_copy_that_raises_an_os_error_is_switched_off_and_does_not_hold_an_update(client_for, home, monkeypatch, caplog):
    """Nothing can be read out of this copy, so nothing names anything as owed."""
    import sqlite3

    c = client_for(FakeService(None))
    c.post("/offline/activate", json=PAYLOAD, headers=KEY)
    _local_copy(home, ["queued"])

    def denied(*a, **k):
        raise PermissionError("denied")

    monkeypatch.setattr(sqlite3, "connect", denied)
    with caplog.at_level(logging.WARNING):
        assert c.post("/offline/deactivate", headers=KEY).status_code == 200
    assert offline_state.active_appid() is None
    assert any("could not be read" in m for m in caplog.messages), caplog.messages
    assert c.get("/busy").json()["busy"] is False


def test_an_unreadable_copy_does_not_hold_an_update(client_for, home):
    c = client_for(FakeService(None))
    c.post("/offline/activate", json=PAYLOAD, headers=KEY)
    data = home / "offline" / "bark-01" / "data"
    data.mkdir()
    (data / "offline.sqlite").write_bytes(b"not a database at all" * 100)
    assert c.get("/busy").json()["busy"] is False


def test_a_silent_service_and_an_unreadable_copy_are_switched_off(client_for, home, caplog):
    """A damaged copy says nothing about a queue or a document: it is not a refusal."""
    svc = FakeService(None)
    c = client_for(svc)
    c.post("/offline/activate", json=PAYLOAD, headers=KEY)
    data = home / "offline" / "bark-01" / "data"
    data.mkdir()
    (data / "offline.sqlite").write_bytes(b"not a database at all" * 100)
    with caplog.at_level(logging.WARNING):
        assert c.post("/offline/deactivate", headers=KEY).status_code == 200
    assert offline_state.active_appid() is None
    assert any("could not be read" in m for m in caplog.messages), caplog.messages


def test_switching_off_stops_the_service_and_removes_the_shop(client_for, home):
    svc = FakeService(0)
    c = client_for(svc)
    c.post("/offline/activate", json=PAYLOAD, headers=KEY)
    (home / "offline" / "bark-01" / "data").mkdir()
    (home / "offline" / "bark-01" / "data" / "offline.sqlite").write_text("x")
    r = c.post("/offline/deactivate", headers=KEY)
    assert r.status_code == 200
    assert svc.stopped == 1
    assert offline_state.active_appid() is None
    assert offline_state.current_config() is None
    assert not (home / "offline" / "bark-01").exists()


def test_an_update_waits_while_offline_sales_are_unsent(client_for):
    c = client_for(FakeService(4))
    body = c.get("/busy").json()
    assert body["busy"] is True
    assert "4" in body["message"] or any("4" in r for r in body.get("reasons", []))


def test_nothing_unsent_does_not_hold_an_update(client_for):
    c = client_for(FakeService(0))
    assert c.get("/busy").json()["busy"] is False


def test_secrets_are_one_private_file_and_no_system_store_is_asked(client_for, home, monkeypatch):
    """The Keychain locked after sleep and stopped the till: no system store at all."""
    import subprocess as sp

    def no_store(*a, **k):
        raise AssertionError(f"a system store was asked: {a}")

    monkeypatch.setattr(sp, "run", no_store)
    c = client_for(FakeService(0))
    assert c.post("/offline/activate", json=PAYLOAD, headers=KEY).status_code == 200
    kept = home / "offline" / "bark-01" / "secrets.b64"
    assert stat.S_IMODE(os.stat(kept).st_mode) == 0o600
    assert "pho_secret_token_value" not in kept.read_text()
    assert offline_state.current_config()["deviceToken"] == "pho_secret_token_value"
    # A new token for the same shop keeps the data key.
    key = offline_state.current_config()["dataKey"]
    c.post("/offline/activate", json={**PAYLOAD, "deviceToken": "pho_renewed"}, headers=KEY)
    assert offline_state.current_config()["dataKey"] == key
    assert offline_state.current_config()["deviceToken"] == "pho_renewed"


def test_the_product_is_recorded_and_its_runtime_used(client_for, home):
    from src.services.offline_service import runtime_dir

    c = client_for(FakeService(0))
    r = c.post("/offline/activate", json=PAYLOAD, headers=KEY)
    assert r.json()["product"] == "petshandler"
    assert c.get("/offline/status", headers=KEY).json()["product"] == "petshandler"
    assert offline_state.current_config()["staticDir"] == str(runtime_dir("petshandler") / "app")
    assert runtime_dir("petshandler").name == "petshandler"


# ---- PET-973: the browser settings snapshot ------------------------------


def test_the_online_apps_settings_are_kept_for_the_offline_build(client_for, home):
    c = client_for(FakeService(0))
    c.post("/offline/activate", json=PAYLOAD, headers=KEY)
    items = {"phm.manager.fiscalPrinter": "p1", "petshandler:lang": "uk"}
    r = c.post("/offline/local-settings", json={"appid": "bark-01", "items": items}, headers=KEY)
    assert r.status_code == 200 and r.json()["count"] == 2
    got = c.get("/offline/local-settings", headers=KEY).json()
    assert got["items"] == items and got["savedAt"] and got["id"]
    # A change is a new snapshot for the offline build.
    again = c.post("/offline/local-settings", json={"appid": "bark-01", "items": {**items, "petshandler:lang": "en"}}, headers=KEY)
    assert again.json()["id"] != got["id"]
    kept = home / "offline" / "bark-01" / "local-settings.json"
    assert stat.S_IMODE(os.stat(kept).st_mode) == 0o600


def test_settings_of_another_shop_or_before_activation_are_refused(client_for):
    c = client_for(FakeService(0))
    body = {"appid": "bark-01", "items": {"a": "b"}}
    assert c.post("/offline/local-settings", json=body, headers=KEY).status_code == 409
    c.post("/offline/activate", json=PAYLOAD, headers=KEY)
    other = {"appid": "other", "items": {"a": "b"}}
    assert c.post("/offline/local-settings", json=other, headers=KEY).status_code == 409
    assert c.get("/offline/local-settings", headers=KEY).status_code == 404


@pytest.mark.parametrize(
    "items",
    [
        ["not", "a", "dict"],
        {"key with spaces": "v"},
        {"k": 1},
        {"k": "x" * 70_000},
        # The manager's own address may only be this computer.
        {"phm.manager.url": "https://evil.example"},
        {"phm.manager.url": "http://localhost:9999\n"},
    ],
)
def test_settings_that_are_not_a_small_string_map_are_refused(client_for, items):
    c = client_for(FakeService(0))
    c.post("/offline/activate", json=PAYLOAD, headers=KEY)
    r = c.post("/offline/local-settings", json={"appid": "bark-01", "items": items}, headers=KEY)
    assert r.status_code == 409
    assert c.get("/offline/local-settings", headers=KEY).status_code == 404


def test_switching_off_removes_the_settings_too(client_for, home):
    c = client_for(FakeService(0))
    c.post("/offline/activate", json=PAYLOAD, headers=KEY)
    c.post("/offline/local-settings", json={"appid": "bark-01", "items": {"a": "b"}}, headers=KEY)
    c.post("/offline/deactivate", headers=KEY)
    assert c.get("/offline/local-settings", headers=KEY).status_code == 404



# ---- review round 1 (PET-972) --------------------------------------------


@pytest.mark.parametrize("api", ["https://api.petshandler.com/api", "https://api-dev.petshandler.com/api/", "https://API.petshandler.com/api"])
def test_the_products_own_servers_are_accepted(client_for, api):
    c = client_for(FakeService(0))
    assert c.post("/offline/activate", json={**PAYLOAD, "apiBase": api}, headers=KEY).status_code == 200


def test_secrets_that_will_not_delete_keep_the_shop_on(client_for, monkeypatch):
    c = client_for(FakeService(0))
    c.post("/offline/activate", json=PAYLOAD, headers=KEY)

    def refuse(appid, folder):
        raise OSError("secrets file could not be removed")

    monkeypatch.setattr(offline_secrets, "delete", refuse)
    r = c.post("/offline/deactivate", headers=KEY)
    assert r.status_code == 500
    # Nothing half-done: still active, secrets and data in place.
    assert offline_state.active_appid() == "bark-01"
    assert offline_state.current_config() is not None


def test_a_service_that_fails_to_stop_still_leaves_no_unreadable_data(client_for, home):
    svc = FakeService(0)

    async def broken_stop():
        raise OSError("terminate failed")

    svc.stop_service = broken_stop
    c = client_for(svc)
    c.post("/offline/activate", json=PAYLOAD, headers=KEY)
    (home / "offline" / "bark-01" / "data").mkdir()
    r = c.post("/offline/deactivate", headers=KEY)
    assert r.status_code == 200
    # The key is gone, so the copy it encrypted goes too.
    assert offline_state.active_appid() is None
    assert not (home / "offline" / "bark-01").exists()



def test_a_local_manager_address_is_kept(client_for):
    c = client_for(FakeService(0))
    c.post("/offline/activate", json=PAYLOAD, headers=KEY)
    for url in ("http://localhost:9999", "http://127.0.0.1:9999/"):
        r = c.post("/offline/local-settings", json={"appid": "bark-01", "items": {"phm.manager.url": url}}, headers=KEY)
        assert r.status_code == 200, url


# ---- review round 2 (PET-972 / PET-973) ------------------------------------


def test_a_copy_left_without_its_key_is_moved_aside_on_activation(client_for, home):
    c = client_for(FakeService(0))
    old = home / "offline" / "bark-01" / "data"
    old.mkdir(parents=True)
    (old / "offline.sqlite").write_text("encrypted with a key that is gone")
    r = c.post("/offline/activate", json=PAYLOAD, headers=KEY)
    assert r.status_code == 200
    # The new key never meets the old copy.
    assert not (home / "offline" / "bark-01" / "data").exists()
    aside = [p for p in (home / "offline" / "bark-01").iterdir() if p.name.startswith("data.unreadable-")]
    assert len(aside) == 1 and (aside[0] / "offline.sqlite").exists()


def test_an_unreadable_secrets_file_stops_the_activation_and_moves_nothing(client_for, home):
    """A file that cannot be read now may hold the data key: it is not «no key»."""
    c = client_for(FakeService(0))
    assert c.post("/offline/activate", json=PAYLOAD, headers=KEY).status_code == 200
    shop = home / "offline" / "bark-01"
    (shop / "data").mkdir()
    (shop / "data" / "offline.sqlite").write_text("encrypted with the kept key")
    secrets = shop / "secrets.b64"
    kept = secrets.read_text()
    secrets.unlink()
    secrets.mkdir()  # reading it now fails with an OSError, not «not found»
    r = c.post("/offline/activate", json={**PAYLOAD, "deviceToken": "pho_renewed"}, headers=KEY)
    assert r.status_code == 500 and r.json()["detail"]["code"] == "secrets_unreadable"
    assert (shop / "data" / "offline.sqlite").exists()
    assert not [p for p in shop.iterdir() if p.name.startswith("data.unreadable-")]
    # Readable again: the same key, the copy untouched.
    secrets.rmdir()
    secrets.write_text(kept)
    assert c.post("/offline/activate", json={**PAYLOAD, "deviceToken": "pho_renewed"}, headers=KEY).status_code == 200
    assert offline_secrets._decode(secrets.read_text())["dataKey"] == offline_secrets._decode(kept)["dataKey"]
    assert (shop / "data" / "offline.sqlite").exists()


def test_current_config_says_unreadable_rather_than_not_activated(client_for, home):
    c = client_for(FakeService(0))
    c.post("/offline/activate", json=PAYLOAD, headers=KEY)
    secrets = home / "offline" / "bark-01" / "secrets.b64"
    secrets.unlink()
    secrets.mkdir()
    with pytest.raises(offline_secrets.SecretsUnreadable):
        offline_state.current_config()


@pytest.mark.parametrize("stored", ["[]", "{}", '{"apiBase": "https://api.petshandler.com/api"}'])
def test_an_incomplete_config_is_not_activated_rather_than_an_error(client_for, home, stored):
    c = client_for(FakeService(0))
    c.post("/offline/activate", json=PAYLOAD, headers=KEY)
    (home / "offline" / "bark-01" / "config.json").write_text(stored)
    assert offline_state.current_config() is None


def test_a_damaged_secrets_file_is_no_secrets(client_for, home):
    c = client_for(FakeService(0))
    c.post("/offline/activate", json=PAYLOAD, headers=KEY)
    (home / "offline" / "bark-01" / "secrets.b64").write_bytes(b"\xff\xfe not base64")
    assert offline_state.current_config() is None


def test_a_failed_write_leaves_no_temporary_file_with_a_secret(home, monkeypatch):
    folder = home / "offline" / "bark-01"

    def broken_replace(a, b):
        raise OSError("disk full")

    monkeypatch.setattr(offline_secrets.os, "replace", broken_replace)
    with pytest.raises(OSError):
        offline_secrets.save("bark-01", {"deviceToken": "pho_x", "dataKey": "k"}, folder)
    assert [p.name for p in folder.iterdir()] == []


def test_a_short_write_is_finished(home, monkeypatch):
    real_write = os.write
    monkeypatch.setattr(offline_secrets.os, "write", lambda fd, data: real_write(fd, bytes(data[:3])))
    folder = home / "offline" / "bark-01"
    offline_secrets.save("bark-01", {"deviceToken": "pho_x", "dataKey": "k"}, folder)
    assert offline_secrets.load("bark-01", folder) == {"deviceToken": "pho_x", "dataKey": "k"}


def test_a_lost_active_marker_does_not_throw_the_key_away(client_for, home):
    c = client_for(FakeService(0))
    c.post("/offline/activate", json=PAYLOAD, headers=KEY)
    key = offline_state.current_config()["dataKey"]
    (home / "offline" / "active.json").unlink()
    assert c.post("/offline/activate", json=PAYLOAD, headers=KEY).status_code == 200
    assert offline_state.current_config()["dataKey"] == key


def test_the_same_settings_keep_their_snapshot_id(client_for):
    c = client_for(FakeService(0))
    c.post("/offline/activate", json=PAYLOAD, headers=KEY)
    body = {"appid": "bark-01", "items": {"phm.manager.fiscalPrinter": "p1"}}
    first = c.post("/offline/local-settings", json=body, headers=KEY).json()["id"]
    # An online reload sends the same settings again: nothing new to apply.
    assert c.post("/offline/local-settings", json=body, headers=KEY).json()["id"] == first
    changed = {"appid": "bark-01", "items": {"phm.manager.fiscalPrinter": "p2"}}
    assert c.post("/offline/local-settings", json=changed, headers=KEY).json()["id"] != first



def test_an_activation_sent_twice_at_once_does_not_fail(home):
    import threading

    old = home / "offline" / "bark-01" / "data"
    old.mkdir(parents=True)
    (old / "offline.sqlite").write_text("x")
    errors = []

    def go():
        try:
            offline_state.activate(dict(PAYLOAD))
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=go) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert offline_state.active_appid() == "bark-01"


# PET-1057 — «Синхронізувати» from the shop's settings card.


def test_sync_now_runs_the_sync_and_answers_with_the_state_after_it(client_for):
    svc = FakeService(0, sync_answer={"ran": "push", "queued": 0, "dataAsOf": "old"})
    c = client_for(svc)
    r = c.post("/offline/sync", headers=KEY)
    assert svc.synced == 1
    assert r.status_code == 200
    # The «as of» is the one the state holds after the sync, not the one the
    # service answered with before it was refreshed.
    assert r.json() == {
        "ran": "push",
        "failed": False,
        "needsPairing": False,
        "dataAsOf": "2026-10-10T00:05:00.000Z",
        "queued": 0,
        # FC-845 — the operations alone, which is the number the card shows.
        "queuedOperations": 0,
    }


def test_sync_now_says_nothing_was_due_without_pretending_it_failed(client_for):
    svc = FakeService(0, sync_answer={"ran": None, "failed": False, "queued": 0})
    c = client_for(svc)
    r = c.post("/offline/sync", headers=KEY)
    assert [r.status_code, r.json()["ran"], r.json()["failed"]] == [200, None, False]


def test_sync_now_passes_on_a_device_refused_during_the_sync(client_for):
    """PET-1057 — the token was revoked a moment ago: syncing cannot help."""
    svc = FakeService(2, sync_answer={"ran": None, "failed": False, "needsPairing": True})
    c = client_for(svc)
    r = c.post("/offline/sync", headers=KEY)
    assert [r.status_code, r.json()["failed"], r.json()["needsPairing"]] == [200, False, True]


def test_sync_now_does_not_let_a_failed_try_read_as_nothing_to_send(client_for):
    """PET-1057 — the service does nothing for two very different reasons."""
    svc = FakeService(3, sync_answer={"ran": None, "failed": True})
    c = client_for(svc)
    r = c.post("/offline/sync", headers=KEY)
    assert [r.status_code, r.json()["ran"], r.json()["failed"]] == [200, None, True]


@pytest.mark.parametrize(
    "error",
    [
        # Reading the answer ran out of time: a bare TimeoutError.
        TimeoutError("timed out"),
        # Connecting ran out of time: urllib wraps it.
        urllib.error.URLError(socket.timeout("timed out")),
    ],
    ids=["reading", "connecting"],
)
def test_sync_now_calls_a_long_sync_running_rather_than_failed(monkeypatch, error):
    """A sync that outlives our patience is not a sync that went wrong."""

    def slow(req, timeout=None):
        raise error

    monkeypatch.setattr(offline_service.urllib.request, "urlopen", slow)
    assert offline_service._post_sync(9898) == {"ran": "running", "failed": False}


def test_sync_now_says_nothing_when_the_service_refused_the_call(monkeypatch):
    """A 409/503 from the service is a real answer «no», not «still going»."""

    def refused(req, timeout=None):
        raise urllib.error.HTTPError("http://127.0.0.1:9898/api/sync", 409, "conflict", {}, None)

    monkeypatch.setattr(offline_service.urllib.request, "urlopen", refused)
    assert offline_service._post_sync(9898) is None


def test_sync_now_says_nothing_when_the_service_really_refused(monkeypatch):
    def refused(req, timeout=None):
        raise ConnectionRefusedError("refused")

    monkeypatch.setattr(offline_service.urllib.request, "urlopen", refused)
    assert offline_service._post_sync(9898) is None


def test_sync_now_is_refused_while_the_service_is_not_running(client_for):
    svc = FakeService(0, running=False, sync_answer={"ran": "push"})
    c = client_for(svc)
    r = c.post("/offline/sync", headers=KEY)
    assert [r.status_code, r.json()["detail"]["code"]] == [409, "offline_not_running"]
    assert svc.synced == 0


def test_sync_now_says_so_when_the_service_could_not_be_asked(client_for):
    svc = FakeService(0, sync_answer=None)
    c = client_for(svc)
    r = c.post("/offline/sync", headers=KEY)
    assert [r.status_code, r.json()["detail"]["code"]] == [502, "offline_sync_failed"]


def test_sync_now_is_refused_by_a_build_without_the_runtime(client_for):
    c = client_for(None)
    r = c.post("/offline/sync", headers=KEY)
    assert [r.status_code, r.json()["detail"]["code"]] == [409, "offline_unavailable"]


def test_sync_now_needs_the_managers_key(client_for):
    svc = FakeService(0, sync_answer={"ran": "push"})
    c = client_for(svc)
    assert c.post("/offline/sync").status_code in (401, 403)
    assert svc.synced == 0


# PET-1088 — the key container of an offline register is uploaded, not typed.


def _activate(client):
    assert client.post("/offline/activate", json=PAYLOAD, headers=KEY).status_code == 200


def test_an_uploaded_key_is_kept_private_and_its_path_comes_back(client_for, home):
    c = client_for(FakeService(queued=0))
    _activate(c)
    r = c.post(
        "/offline/fiscal-key",
        json={"appid": PAYLOAD["appid"], "fileName": "Key-6.dat", "contentBase64": "a2V5LWJ5dGVz"},
        headers=KEY,
    )
    assert r.status_code == 200, r.text
    path = Path(r.json()["path"])
    assert path.read_bytes() == b"key-bytes"
    # Only this user may read a container that signs fiscal documents.
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert path.parent == offline_state.fiscal_keys_folder(PAYLOAD["appid"])


def test_the_key_outlives_offline_mode_being_switched_off(client_for, home):
    """A shop that switches offline mode off and on again keeps its keys.

    Everything beside the local copy goes with it, and a key container that
    went too would leave the registers naming a file that is not there —
    found out in the first shop without internet.
    """
    c = client_for(FakeService(queued=0))
    _activate(c)
    r = c.post(
        "/offline/fiscal-key",
        json={"appid": PAYLOAD["appid"], "fileName": "Key-6.dat", "contentBase64": "a2V5LWJ5dGVz"},
        headers=KEY,
    )
    path = Path(r.json()["path"])
    assert c.post("/offline/deactivate", headers=KEY).status_code == 200
    assert path.read_bytes() == b"key-bytes"


def test_two_different_keys_under_one_name_do_not_replace_each_other(client_for, home):
    """Every shop's container is called the same: the content names the file."""
    c = client_for(FakeService(queued=0))
    _activate(c)
    first = c.post(
        "/offline/fiscal-key",
        json={"appid": PAYLOAD["appid"], "fileName": "Key-6.dat", "contentBase64": "a2V5LW9uZQ=="},
        headers=KEY,
    ).json()["path"]
    second = c.post(
        "/offline/fiscal-key",
        json={"appid": PAYLOAD["appid"], "fileName": "Key-6.dat", "contentBase64": "a2V5LXR3bw=="},
        headers=KEY,
    ).json()["path"]
    assert first != second
    assert Path(first).read_bytes() == b"key-one"
    assert Path(second).read_bytes() == b"key-two"
    # Two names that are not ASCII flatten to the same string: the content
    # still keeps them apart.
    cyrillic_one = c.post(
        "/offline/fiscal-key",
        json={"appid": PAYLOAD["appid"], "fileName": "Ключ.dat", "contentBase64": "a2V5LXRocmVl"},
        headers=KEY,
    ).json()["path"]
    assert cyrillic_one not in (first, second)

    # The same container again lands on itself and costs nothing.
    again = c.post(
        "/offline/fiscal-key",
        json={"appid": PAYLOAD["appid"], "fileName": "Key-6.dat", "contentBase64": "a2V5LW9uZQ=="},
        headers=KEY,
    ).json()["path"]
    assert again == first


def test_a_long_name_keeps_the_extension_it_came_with(client_for, home):
    c = client_for(FakeService(queued=0))
    _activate(c)
    r = c.post(
        "/offline/fiscal-key",
        json={
            "appid": PAYLOAD["appid"],
            "fileName": "K" * 120 + ".dat",
            "contentBase64": "a2V5LWJ5dGVz",
        },
        headers=KEY,
    )
    assert r.status_code == 200, r.text
    assert r.json()["name"].endswith(".dat")


def test_a_name_cannot_put_the_key_outside_its_folder(client_for, home):
    c = client_for(FakeService(queued=0))
    _activate(c)
    r = c.post(
        "/offline/fiscal-key",
        json={
            "appid": PAYLOAD["appid"],
            "fileName": "../../../../tmp/Key-6.dat",
            "contentBase64": "a2V5LWJ5dGVz",
        },
        headers=KEY,
    )
    assert r.status_code == 200, r.text
    path = Path(r.json()["path"])
    assert path.parent == offline_state.fiscal_keys_folder(PAYLOAD["appid"])
    # Nothing of the path it came with is left; the content names it.
    assert path.name.endswith("-Key-6.dat")
    assert ".." not in path.name


@pytest.mark.parametrize(
    "body",
    [
        {"fileName": "Key-6.dat", "contentBase64": ""},
        {"fileName": "Key-6.dat", "contentBase64": "not base64 at all!!"},
        # Characters that are not base64 at all, in a string that would decode
        # once they were quietly dropped: a container is taken as it was sent
        # or not at all.
        {"fileName": "Key-6.dat", "contentBase64": "a2V5!!LWJ5dGVz"},
        {"fileName": "", "contentBase64": "a2V5LWJ5dGVz"},
        {"fileName": "...", "contentBase64": "a2V5LWJ5dGVz"},
    ],
)
def test_what_is_not_a_key_file_is_refused(client_for, home, body):
    c = client_for(FakeService(queued=0))
    _activate(c)
    r = c.post("/offline/fiscal-key", json={"appid": PAYLOAD["appid"], **body}, headers=KEY)
    assert r.status_code == 400, r.text


def test_a_key_for_another_shop_is_refused(client_for, home):
    c = client_for(FakeService(queued=0))
    _activate(c)
    r = c.post(
        "/offline/fiscal-key",
        json={"appid": "another-shop", "fileName": "Key-6.dat", "contentBase64": "a2V5LWJ5dGVz"},
        headers=KEY,
    )
    assert r.status_code == 400, r.text
    assert not offline_state.fiscal_keys_folder("another-shop").exists()


def test_a_key_bigger_than_a_container_is_refused(client_for, home):
    import base64

    c = client_for(FakeService(queued=0))
    _activate(c)
    too_big = base64.b64encode(b"x" * (offline_state.FISCAL_KEY_MAX_BYTES + 1)).decode()
    r = c.post(
        "/offline/fiscal-key",
        json={"appid": PAYLOAD["appid"], "fileName": "Key-6.dat", "contentBase64": too_big},
        headers=KEY,
    )
    assert r.status_code == 400, r.text


# ---- whether the client app offers offline mode at all ----------------------
#
# Offline mode is off on Petshandler's production for now, and the dashboard
# must not show it there. The app says with every request whether it offers the
# mode; the manager keeps the last word.


def test_offline_is_not_offered_until_the_app_says_so(client_for):
    c = client_for(FakeService(0))
    assert c.get("/offline/status", headers=KEY).json()["offered"] is False


def test_the_app_saying_it_offers_offline_is_remembered(client_for):
    c = client_for(FakeService(0))
    c.get("/health", headers={**KEY, "X-Offline-Offered": "1"})
    assert c.get("/offline/status", headers=KEY).json()["offered"] is True
    # A request without the header (another product, an older app) changes nothing.
    c.get("/health", headers=KEY)
    assert c.get("/offline/status", headers=KEY).json()["offered"] is True
    # The app stopped offering it.
    c.get("/health", headers={**KEY, "X-Offline-Offered": "0"})
    assert c.get("/offline/status", headers=KEY).json()["offered"] is False


def test_a_caller_without_the_key_is_not_listened_to(client_for):
    c = client_for(FakeService(0))
    c.get("/health", headers={"X-Offline-Offered": "1"})
    c.get("/health", headers={"X-Api-Key": "wrong", "X-Offline-Offered": "1"})
    assert c.get("/offline/status", headers=KEY).json()["offered"] is False


def _no_discovery():
    return (
        patch("src.devices.scan.discover_usb", return_value=[]),
        patch("src.devices.scan.discover_network", return_value=[]),
        patch("src.devices.scan.discover_bluetooth", return_value=[]),
    )


def test_the_last_word_survives_a_restart(config, monkeypatch, home):
    a, b, c3 = _no_discovery()
    with a, b, c3:
        with _client(config, monkeypatch, FakeService(0)) as c:
            c.get("/health", headers={**KEY, "X-Offline-Offered": "1"})
        with _client(config, monkeypatch, FakeService(0)) as c:
            assert c.get("/offline/status", headers=KEY).json()["offered"] is True


def test_a_broken_offer_file_keeps_offline_hidden(config, monkeypatch, home):
    Path(config["server"]["offline_offer_path"]).write_text("{not json", encoding="utf-8")
    a, b, c3 = _no_discovery()
    with a, b, c3:
        with _client(config, monkeypatch, FakeService(0)) as c:
            assert c.get("/offline/status", headers=KEY).json()["offered"] is False


def test_only_one_or_zero_is_a_word():
    from src.services.offline_offer import parse_header
    assert parse_header("1") is True
    assert parse_header("true") is True
    assert parse_header("0") is False
    assert parse_header("") is None
    assert parse_header("yes") is None
    assert parse_header(None) is None


@pytest.mark.parametrize(
    "health",
    [{"fiscalPending": 2, "fiscalSessions": []}, {"fiscalPending": 0, "fiscalSessions": ["s-1"]}],
)
def test_switching_off_waits_for_the_tax_service(client_for, home, health):
    """A document signed offline and not yet sent would go with the local copy."""
    svc = FakeService(0, health=health)
    c = client_for(svc)
    c.post("/offline/activate", json=PAYLOAD, headers=KEY)
    r = c.post("/offline/deactivate", headers=KEY)
    assert r.status_code == 409
    assert offline_state.active_appid() == "bark-01"
    assert svc.stopped == 0


def test_switching_off_goes_once_the_tax_service_has_everything(client_for, home):
    svc = FakeService(0, health={"fiscalPending": 0, "fiscalSessions": []})
    c = client_for(svc)
    c.post("/offline/activate", json=PAYLOAD, headers=KEY)
    assert c.post("/offline/deactivate", headers=KEY).status_code == 200
    assert offline_state.active_appid() is None


def _fiscal_copy(home, docs, pending=None, sessions=0, folder="offline", appid="bark-01"):
    """The offline service's copy as it lays out fiscal state (counts in the clear)."""
    import sqlite3

    data = home / folder / appid / "data"
    data.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(data / "offline.sqlite")
    con.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    con.execute("CREATE TABLE entity (kind TEXT NOT NULL, id TEXT NOT NULL, at TEXT, data BLOB NOT NULL, PRIMARY KEY (kind, id))")
    con.execute("INSERT INTO entity VALUES ('product', 'p1', NULL, x'00')")
    con.execute("INSERT INTO meta VALUES ('fiscalOfflineSessionX', 'not a session')")
    for i in range(docs):
        con.execute("INSERT INTO entity VALUES ('fiscalDocument', ?, NULL, x'00')", (f"d{i}",))
    if pending is not None:
        con.execute("INSERT INTO meta VALUES ('fiscalPending', ?)", (str(pending),))
    for i in range(sessions):
        con.execute("INSERT INTO meta VALUES (?, 'sealed')", (f"fiscalOfflineSession:r{i}",))
    con.commit()
    con.close()


@pytest.mark.parametrize(
    "docs, pending, sessions, code",
    [
        (3, 2, 0, 409),  # two of three still owed
        (3, 0, 0, 200),  # all sent: not stuck because documents were ever signed
        (0, 0, 1, 409),  # a session still open
        # Documents with no count of unsent ones beside them: the rows are
        # readable and nothing says they reached the tax service, so they are
        # owed — a till from a build that keeps no count is not switched off.
        (1, None, 0, 409),
        (0, None, 0, 200),  # an older service that never signed anything
    ],
)
def test_a_silent_service_is_judged_by_the_counts_on_disk(client_for, home, docs, pending, sessions, code):
    svc = FakeService(None)
    c = client_for(svc)
    c.post("/offline/activate", json=PAYLOAD, headers=KEY)
    _fiscal_copy(home, docs, pending, sessions)
    assert c.post("/offline/deactivate", headers=KEY).status_code == code


def test_a_till_the_guard_would_hold_for_good_is_switched_off_on_an_explicit_force(
    client_for, home, caplog,
):
    """FC-844 — document rows, no count of unsent ones, and a service that will not start.

    The refusal is right and stays: nothing on disk says those documents
    reached the tax service. What must not stay is the dead end — the refusal
    tells the till to go back online, and going back online needs the very
    service that switching off would remove. The way out is asked for on
    purpose, and what is given up is written down before the copy goes.
    """
    c = client_for(FakeService(None))
    c.post("/offline/activate", json=PAYLOAD, headers=KEY)
    _fiscal_copy(home, docs=3, pending=None)
    with caplog.at_level(logging.WARNING):
        r = c.post("/offline/deactivate", headers=KEY)
    assert r.status_code == 409 and "3" in r.json()["detail"]["message"]
    assert offline_state.active_appid() == "bark-01"
    # The refusal says which count holds the till, that the count of unsent
    # documents is the thing missing, and how it is cleared.
    refusal = [m for m in caplog.messages if "refused" in m]
    assert any(
        "fiscal document rows on disk 3" in m
        and "count of unsent documents on disk absent" in m
        and "force=1" in m
        for m in refusal
    ), refusal
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        forced = c.post("/offline/deactivate?force=1", headers=KEY)
    assert forced.status_code == 200 and forced.json() == {"ok": True, "forced": True}
    assert offline_state.active_appid() is None
    # The success of an irreversible switch-off, with what it gave up and
    # which register it was: a bare «forced off» answers no one.
    done = [m for m in caplog.messages if "FORCED and done" in m]
    assert len(done) == 1, caplog.messages
    assert "3 fiscal document rows" in done[0] and "till-7f3a" in done[0], done[0]


@pytest.mark.parametrize("query", ["", "?force=0", "?force=maybe", "?force="])
def test_only_the_explicit_word_forces_the_switch_off(client_for, home, query):
    """Everything that is not the word is an ordinary call, answered as before."""
    c = client_for(FakeService(None))
    c.post("/offline/activate", json=PAYLOAD, headers=KEY)
    _fiscal_copy(home, docs=1, pending=None)
    assert c.post(f"/offline/deactivate{query}", headers=KEY).status_code == 409
    assert offline_state.active_appid() == "bark-01"


def test_a_queue_that_cannot_be_sent_is_a_dead_end_the_same_force_clears(client_for, home):
    """FC-844 — the override is not about fiscal rows alone.

    Operations waiting for the server are cleared by the service sending
    them, so a service that will not start holds this refusal just as
    permanently. One flag answers every count the guard has.
    """
    c = client_for(FakeService(None))
    c.post("/offline/activate", json=PAYLOAD, headers=KEY)
    _local_copy(home, ["queued", "queued"])
    assert c.post("/offline/deactivate", headers=KEY).status_code == 409
    assert c.post("/offline/deactivate", json={"force": True}, headers=KEY).status_code == 200
    assert offline_state.active_appid() is None


def test_a_silent_service_and_a_copy_that_cannot_be_read_go_through(client_for, home, caplog):
    """Neither the queue nor the fiscal state can be read: nothing to refuse for.

    The till has no service to ask and no copy to be judged by, so a refusal
    here is a refusal for good.
    """
    svc = FakeService(None)
    c = client_for(svc)
    c.post("/offline/activate", json=PAYLOAD, headers=KEY)
    data = home / "offline" / "bark-01" / "data"
    data.mkdir(parents=True, exist_ok=True)
    (data / "offline.sqlite").write_bytes(b"this is not a database" * 100)
    with caplog.at_level(logging.WARNING):
        assert c.post("/offline/deactivate", headers=KEY).status_code == 200
    assert offline_state.active_appid() is None
    assert any("could not be read" in m for m in caplog.messages), caplog.messages
    assert any("could not be judged" in m for m in caplog.messages), caplog.messages


def _copy_with_an_unreadable_queue(home, pending=0, folder="offline", appid="bark-01"):
    """A copy whose fiscal state reads and whose `outbox` has no `status`."""
    import sqlite3

    data = home / folder / appid / "data"
    data.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(data / "offline.sqlite")
    con.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    con.execute("INSERT INTO meta VALUES ('fiscalPending', ?)", (str(pending),))
    con.execute("CREATE TABLE outbox (id TEXT PRIMARY KEY, payload BLOB NOT NULL)")
    con.commit()
    con.close()


def test_a_queue_that_cannot_be_read_goes_through_while_a_queue_with_items_refuses(client_for, home, caplog):
    """The same split as the fiscal state: owed refuses, unreadable goes on."""
    c = client_for(FakeService(None))
    c.post("/offline/activate", json=PAYLOAD, headers=KEY)
    _copy_with_an_unreadable_queue(home)
    with caplog.at_level(logging.WARNING):
        assert c.post("/offline/deactivate", headers=KEY).status_code == 200
    assert offline_state.active_appid() is None
    assert any(
        "queue of the local copy could not be read" in m for m in caplog.messages
    ), caplog.messages


def test_a_queue_that_reads_with_operations_waiting_still_refuses(client_for, home):
    """The refusal stays for what it protects: operations the server never got."""
    c = client_for(FakeService(None))
    c.post("/offline/activate", json=PAYLOAD, headers=KEY)
    _local_copy(home, ["queued", "queued", "applied"])
    r = c.post("/offline/deactivate", headers=KEY)
    assert r.status_code == 409 and "2" in r.json()["detail"]["message"]
    assert offline_state.active_appid() == "bark-01"


def test_the_online_app_reaches_the_registers_through_the_manager(client_for):
    svc = FakeService(0)
    c = client_for(svc)
    c.post("/offline/activate", json=PAYLOAD, headers=KEY)
    svc.fiscal_answer = (400, b'{"code": "KEY_REFUSED"}')
    r = c.put("/offline/fiscal/registers/r-1", json={"name": "Каса 1"}, headers=KEY)
    assert r.status_code == 400 and r.json() == {"code": "KEY_REFUSED"}
    method, path, body = svc.fiscal_calls[-1]
    assert (method, path, json.loads(body)) == ("PUT", "/registers/r-1", {"name": "Каса 1"})
    assert c.get("/offline/fiscal", headers=KEY).status_code == 400
    assert svc.fiscal_calls[-1] == ("GET", "", None)


def test_the_registers_are_closed_without_the_key_activation_or_a_plain_path(client_for):
    svc = FakeService(0)
    c = client_for(svc)
    assert c.get("/offline/fiscal").status_code in (401, 403)
    assert c.get("/offline/fiscal", headers=KEY).status_code == 409
    c.post("/offline/activate", json=PAYLOAD, headers=KEY)
    assert c.get("/offline/fiscal/registers/..%2F..%2Fsync", headers=KEY).status_code == 400
    assert svc.fiscal_calls == []
    # A line break in the path is never passed on to the service.
    c.get("/offline/fiscal/registers/r-1%0A", headers=KEY)
    assert all("\n" not in path for _, path, _ in svc.fiscal_calls)
    svc.fiscal_answer = OSError("refused")
    assert c.get("/offline/fiscal", headers=KEY).status_code == 503


@pytest.mark.parametrize("health", [{}, {"fiscalPending": None}, {"fiscalPending": True}])
def test_a_service_that_does_not_say_what_it_owes_is_judged_by_the_disk(client_for, home, health):
    """An older service answers /health without the count: the disk is asked instead."""
    svc = FakeService(0, health=health)
    c = client_for(svc)
    c.post("/offline/activate", json=PAYLOAD, headers=KEY)
    _fiscal_copy(home, docs=2, pending=2)
    r = c.post("/offline/deactivate", headers=KEY)
    assert r.status_code == 409 and "2" in r.json()["detail"]["message"]
    assert offline_state.active_appid() == "bark-01"



# ---- FC-798: the FitStudioCRM till beside the Petshandler one ------------

FIT = {
    "product": "fitstudiocrm",
    "appid": "studio-01",
    "deviceId": "till-fit-1",
    "deviceToken": "fso_secret_token_value",
    "apiBase": "https://api.fitshandler.com",
    "shopName": "Студія",
    "expiresAt": "2027-09-30T00:00:00.000Z",
}


@pytest.fixture
def both_for(config, monkeypatch, home):
    """The app with both products' runtimes: one fake supervisor per product."""
    stack = []

    def make(pets, fit):
        fakes = {"petshandler": pets, "fitstudiocrm": fit}
        monkeypatch.setattr(offline_service, "node_path", lambda root=None: Path(__file__))
        monkeypatch.setattr(offline_service, "OfflineService", lambda *a, product="petshandler", **k: fakes[product])
        for x in (
            patch("src.devices.scan.discover_usb", return_value=[]),
            patch("src.devices.scan.discover_network", return_value=[]),
            patch("src.devices.scan.discover_bluetooth", return_value=[]),
        ):
            x.start()
            stack.append(x)
        c = TestClient(create_app(config))
        c.__enter__()
        stack.append(c)
        return c

    yield make
    for x in reversed(stack):
        if isinstance(x, TestClient):
            x.__exit__(None, None, None)
        else:
            x.stop()


def test_both_tills_are_activated_side_by_side_in_folders_of_their_own(both_for, home):
    c = both_for(FakeService(0), FakeService(0, port=9899))
    assert c.post("/offline/activate", json=PAYLOAD, headers=KEY).status_code == 200
    assert c.post("/offline/activate", json=FIT, headers=KEY).status_code == 200
    assert offline_state.active_appid() == "bark-01"
    assert offline_state.active_appid("fitstudiocrm") == "studio-01"
    assert (home / "offline-fitstudiocrm" / "studio-01" / "config.json").exists()
    assert not (home / "offline" / "studio-01").exists()
    fit = offline_state.current_config("fitstudiocrm")
    assert fit["deviceToken"] == "fso_secret_token_value" and fit["apiBase"] == "https://api.fitshandler.com"
    assert fit["dataDir"] == str(home / "offline-fitstudiocrm" / "studio-01" / "data")
    assert fit["staticDir"] == str(offline_service.runtime_dir("fitstudiocrm") / "app")
    # Petshandler's config is exactly what its service always got.
    assert set(offline_state.current_config()) == {
        "appid", "apiBase", "deviceId", "deviceToken", "dataKey", "dataDir", "staticDir",
    }
    assert offline_state.current_config()["dataKey"] != fit["dataKey"]


def test_the_fit_till_gets_its_number_one_when_not_given(both_for):
    c = both_for(FakeService(0), FakeService(0, port=9899))
    c.post("/offline/activate", json=FIT, headers=KEY)
    assert offline_state.current_config("fitstudiocrm")["deviceNumber"] == 1
    r = c.post("/offline/activate", json={**FIT, "deviceNumber": 3}, headers=KEY)
    assert r.json()["deviceNumber"] == 3
    assert offline_state.current_config("fitstudiocrm")["deviceNumber"] == 3
    assert c.get("/offline/status?product=fitstudiocrm", headers=KEY).json()["deviceNumber"] == 3


@pytest.mark.parametrize("bad", [
    {"deviceNumber": 0},
    {"deviceNumber": 100},
    {"deviceNumber": "2"},
    {"deviceNumber": True},
    {"deviceToken": "pho_a_petshandler_token"},
    {"apiBase": "https://api.fitshandler.com/api"},
    {"apiBase": "https://api.petshandler.com"},
])
def test_what_cannot_activate_the_fit_till_is_refused(both_for, bad):
    c = both_for(FakeService(0), FakeService(0, port=9899))
    r = c.post("/offline/activate", json={**FIT, **bad}, headers=KEY)
    assert r.status_code == 400
    assert offline_state.active_appid("fitstudiocrm") is None


def test_the_fit_till_accepts_its_dev_server(both_for):
    c = both_for(FakeService(0), FakeService(0, port=9899))
    r = c.post("/offline/activate", json={**FIT, "apiBase": "https://api-dev.fitstudiocrm.com/"}, headers=KEY)
    assert r.status_code == 200


def test_status_and_sync_go_to_the_products_own_service(both_for):
    pets, fit = FakeService(1), FakeService(5, port=9899, sync_answer={"ran": "synced", "failed": False})
    c = both_for(pets, fit)
    c.post("/offline/activate", json=FIT, headers=KEY)
    body = c.get("/offline/status?product=fitstudiocrm", headers=KEY).json()
    assert body["activated"] and body["appid"] == "studio-01"
    assert body["service"]["port"] == 9899 and body["service"]["queued"] == 5
    assert "fso_" not in json.dumps(body)
    # Petshandler's status is untouched by the other till.
    assert c.get("/offline/status", headers=KEY).json()["activated"] is False
    assert c.post("/offline/sync?product=fitstudiocrm", headers=KEY).status_code == 200
    assert (fit.synced, pets.synced) == (1, 0)


def test_an_unknown_product_is_refused(both_for):
    c = both_for(FakeService(0), FakeService(0, port=9899))
    assert c.get("/offline/status?product=other", headers=KEY).status_code == 400


def test_switching_the_fit_till_off_leaves_the_petshandler_one(both_for, home):
    pets, fit = FakeService(0), FakeService(0, port=9899)
    c = both_for(pets, fit)
    c.post("/offline/activate", json=PAYLOAD, headers=KEY)
    c.post("/offline/activate", json=FIT, headers=KEY)
    assert c.post("/offline/deactivate?product=fitstudiocrm", headers=KEY).status_code == 200
    assert (fit.stopped, pets.stopped) == (1, 0)
    assert offline_state.active_appid("fitstudiocrm") is None
    assert not (home / "offline-fitstudiocrm" / "studio-01").exists()
    assert offline_state.active_appid() == "bark-01"
    assert offline_state.current_config() is not None


def test_the_fit_till_is_not_switched_off_while_its_queue_waits(both_for):
    fit = FakeService(2, port=9899)
    c = both_for(FakeService(0), fit)
    c.post("/offline/activate", json=FIT, headers=KEY)
    r = c.post("/offline/deactivate?product=fitstudiocrm", headers=KEY)
    assert r.status_code == 409 and "2" in r.json()["detail"]["message"]
    assert fit.stopped == 0 and offline_state.active_appid("fitstudiocrm") == "studio-01"


def test_an_update_waits_for_the_fit_tills_queue(both_for):
    c = both_for(FakeService(0), FakeService(6, port=9899))
    body = c.get("/busy").json()
    assert body["busy"] is True and "FitStudioCRM" in body["message"] and "6" in body["message"]


def test_the_fit_apps_word_on_offline_mode_is_its_own(both_for):
    c = both_for(FakeService(0), FakeService(0, port=9899))
    c.get("/devices", headers={**KEY, "X-Offline-Offered": "1", "X-Offline-Product": "fitstudiocrm"})
    assert c.get("/offline/status?product=fitstudiocrm", headers=KEY).json()["offered"] is True
    assert c.get("/offline/status", headers=KEY).json()["offered"] is False


# ---- FC-844: the registers of the FitStudioCRM till, and an uploaded key ----


def test_the_fit_card_reaches_its_own_registers_through_the_manager(both_for):
    """The online card calls the manager; the manager calls that till's service."""
    pets, fit = FakeService(0), FakeService(0, port=9899)
    c = both_for(pets, fit)
    c.post("/offline/activate", json=FIT, headers=KEY)
    r = c.patch(
        "/offline/fiscal/registers/r-1?product=fitstudiocrm",
        json={"name": "Каса 1"},
        headers=KEY,
    )
    assert r.status_code == 200, r.text
    method, path, body = fit.fiscal_calls[-1]
    assert (method, path, json.loads(body)) == ("PATCH", "/registers/r-1", {"name": "Каса 1"})
    assert c.get("/offline/fiscal?product=fitstudiocrm", headers=KEY).status_code == 200
    assert fit.fiscal_calls[-1] == ("GET", "", None)
    # The call went to the till it named, and the other one is not activated.
    assert pets.fiscal_calls == []
    assert c.get("/offline/fiscal", headers=KEY).status_code == 409


@pytest.mark.parametrize(
    "method, path",
    [
        # Not a register route of either service.
        ("GET", "/health"),
        ("POST", "/registers/r-1/sync"),
        ("POST", "/registers/r-1/grant/again"),
        # A register route, with a method it does not take.
        ("DELETE", ""),
        ("PUT", "/lookup"),
        # A path that climbs out of the register it names.
        ("GET", "/registers/..%2F..%2Fsync"),
    ],
)
def test_only_the_named_register_routes_are_passed_on(both_for, method, path):
    """A pass-through that forwards anything forwards the next route the service grows."""
    fit = FakeService(0, port=9899)
    c = both_for(FakeService(0), fit)
    c.post("/offline/activate", json=FIT, headers=KEY)
    r = c.request(method, f"/offline/fiscal{path}?product=fitstudiocrm", headers=KEY)
    assert r.status_code == 400, r.text
    assert fit.fiscal_calls == []


@pytest.mark.parametrize(
    "method, path",
    [
        ("POST", "/lookup"),
        ("POST", "/registers"),
        ("POST", "/cashier-key/prepare"),
        ("POST", "/registers/r-1/cashier-key/check"),
        ("POST", "/registers/r-1/grant"),
        ("POST", "/registers/r-1/device"),
        ("POST", "/registers/r-1/return-online"),
        ("POST", "/registers/r-1/discard-test-session"),
        ("POST", "/registers/r-1/shift/close"),
        ("POST", "/registers/r-1/registration/submit"),
        ("GET", "/registers/r-1/registration"),
    ],
)
def test_every_register_route_of_the_service_is_passed_on(client_for, method, path):
    """The whole surface the cards use, not only the routes one of them calls."""
    svc = FakeService(0)
    c = client_for(svc)
    c.post("/offline/activate", json=PAYLOAD, headers=KEY)
    r = c.request(method, f"/offline/fiscal{path}", headers=KEY, json={} if method == "POST" else None)
    assert r.status_code == 200, r.text
    assert svc.fiscal_calls[-1][:2] == (method, path)


#: Every route the manager forwards to the offline service: each register
#: route with each method it takes (built from the manager's own list, so a
#: route added there is covered here too), and the sync.
FORWARDED = [
    (method, "/offline/fiscal" + re.sub(re.escape(offline_routes._REGISTER_ID), "r-1", pattern))
    for pattern, methods in offline_routes._FISCAL_ROUTES
    for method in sorted(methods)
] + [("POST", "/offline/sync")]

OUR_PAGE = "https://work.petshandler.com"


def test_the_forwarded_list_names_every_register_route_and_method():
    assert len(FORWARDED) == 22
    assert ("DELETE", "/offline/fiscal/registers/r-1/registration/submissions/r-1") in FORWARDED
    assert ("POST", "/offline/fiscal/registers/r-1/registration/submit") in FORWARDED
    assert ("DELETE", "/offline/fiscal/registers/r-1") in FORWARDED


def _forwarded(svc):
    return len(svc.fiscal_calls) + svc.synced


def _activated(client_for):
    svc = FakeService(0, sync_answer={"ran": "ok"})
    c = client_for(svc)
    assert c.post("/offline/activate", json=PAYLOAD, headers=KEY).status_code == 200
    return svc, c


def _call(c, method, path, headers):
    return c.request(method, path, headers=headers, json={} if method in ("POST", "PUT", "PATCH") else None)


@pytest.mark.parametrize("method, path", FORWARDED)
@pytest.mark.parametrize(
    "headers, status",
    [
        # A page that is not on the list, the key in hand.
        ({**KEY, "Origin": "https://evil.example"}, 403),
        # A page that took the manager's name through its own DNS (rebinding).
        ({**KEY, "Origin": OUR_PAGE, "Host": "rebind.attacker.example"}, 403),
        # Our own page without the key.
        ({"Origin": OUR_PAGE}, 401),
    ],
    ids=["foreign-origin", "foreign-host", "no-key"],
)
def test_a_forwarded_route_refuses_before_anything_is_forwarded(client_for, method, path, headers, status):
    svc, c = _activated(client_for)
    r = _call(c, method, path, headers)
    assert r.status_code == status, r.text
    assert _forwarded(svc) == 0


@pytest.mark.parametrize("method, path", FORWARDED)
@pytest.mark.parametrize("origin", [OUR_PAGE, "http://localhost:9999", None], ids=["product", "dashboard", "no-origin"])
def test_a_forwarded_route_lets_our_pages_through(client_for, method, path, origin):
    svc, c = _activated(client_for)
    headers = {**KEY, **({"Origin": origin, "Host": "localhost:9999"} if origin else {})}
    r = _call(c, method, path, headers)
    assert r.status_code == 200, r.text
    assert _forwarded(svc) == 1


def test_the_managers_own_page_on_ipv6_loopback_is_its_own_origin(client_for):
    """[::1] is not on the CORS list, but a page served by the manager itself is."""
    svc, c = _activated(client_for)
    ok = c.get("/offline/fiscal", headers={**KEY, "Origin": "http://[::1]:9999", "Host": "[::1]:9999"})
    assert ok.status_code == 200, ok.text
    other_port = c.get("/offline/fiscal", headers={**KEY, "Origin": "http://[::1]:8000", "Host": "[::1]:9999"})
    assert other_port.status_code == 403
    assert _forwarded(svc) == 1


def test_an_uploaded_key_goes_to_the_folder_of_the_till_it_is_for(both_for, home):
    c = both_for(FakeService(0), FakeService(0, port=9899))
    c.post("/offline/activate", json=FIT, headers=KEY)
    r = c.post(
        "/offline/fiscal-key?product=fitstudiocrm",
        json={"appid": FIT["appid"], "fileName": "Key-6.dat", "contentBase64": "a2V5LWJ5dGVz"},
        headers=KEY,
    )
    assert r.status_code == 200, r.text
    path = Path(r.json()["path"])
    assert path.read_bytes() == b"key-bytes"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert path.parent == offline_state.fiscal_keys_folder(FIT["appid"], "fitstudiocrm")
    assert home / "offline-fitstudiocrm" in path.parents
    # The Petshandler till is not activated here, so nothing is kept for it.
    refused = c.post(
        "/offline/fiscal-key",
        json={"appid": PAYLOAD["appid"], "fileName": "Key-6.dat", "contentBase64": "a2V5LWJ5dGVz"},
        headers=KEY,
    )
    assert refused.status_code == 400, refused.text
    assert not offline_state.fiscal_keys_folder(PAYLOAD["appid"]).exists()


@pytest.mark.parametrize("file_name", ["setup.exe", "key", "Key-6.dat.txt", "run.sh", "notes.docx"])
def test_a_file_kind_the_fiscal_stack_does_not_read_is_refused(client_for, home, file_name):
    """And refused BEFORE anything is written: the folder is not even made."""
    c = client_for(FakeService(queued=0))
    _activate(c)
    r = c.post(
        "/offline/fiscal-key",
        json={"appid": PAYLOAD["appid"], "fileName": file_name, "contentBase64": "a2V5LWJ5dGVz"},
        headers=KEY,
    )
    assert r.status_code == 400, r.text
    assert not offline_state.fiscal_keys_folder(PAYLOAD["appid"]).exists()


@pytest.mark.parametrize("file_name", ["Key-6.dat", "cashier.PFX", "bank.jks", "owner.cer", "key.p12"])
def test_the_container_kinds_this_stack_reads_are_taken(client_for, home, file_name):
    c = client_for(FakeService(queued=0))
    _activate(c)
    r = c.post(
        "/offline/fiscal-key",
        json={"appid": PAYLOAD["appid"], "fileName": file_name, "contentBase64": "a2V5LWJ5dGVz"},
        headers=KEY,
    )
    assert r.status_code == 200, r.text
    assert Path(r.json()["path"]).read_bytes() == b"key-bytes"


def test_the_fit_till_is_not_switched_off_with_documents_the_tax_service_has_not_got(both_for, home):
    """Its registers sign on this computer: a wipe loses their fiscal numbers.

    The service cannot be asked here, which is the dangerous case — the counts
    the copy keeps in the clear are what is left to judge by.
    """
    fit = FakeService(None, port=9899)
    c = both_for(FakeService(0), fit)
    c.post("/offline/activate", json=FIT, headers=KEY)
    _fiscal_copy(home, docs=3, pending=2, folder="offline-fitstudiocrm", appid="studio-01")
    r = c.post("/offline/deactivate?product=fitstudiocrm", headers=KEY)
    assert r.status_code == 409 and "2" in r.json()["detail"]["message"]
    assert fit.stopped == 0 and offline_state.active_appid("fitstudiocrm") == "studio-01"
    assert (home / "offline-fitstudiocrm" / "studio-01" / "data").exists()


# ---- FC-844, review round: the pass-through, the body cap, a copy that
# ---- cannot be judged ------------------------------------------------------


@pytest.mark.parametrize(
    "method, path",
    [
        # A dot segment where a register id belongs, in each of the three
        # shapes the list has: a route after the id, the id alone with the
        # methods that save or remove a register, and a longer tail.
        ("POST", "/registers/%2e%2e/grant"),
        ("POST", "/registers/%2e/shift"),
        ("DELETE", "/registers/%2e%2e"),
        ("PUT", "/registers/%2e%2e"),
        ("PATCH", "/registers/%2e"),
        ("POST", "/registers/%2e%2e/registration/submit"),
        # A client that does not normalise sends the segment as it stands.
        ("POST", "/registers/..%2Fgrant"),
        # An id that starts with a dot is not one the service hands out.
        ("DELETE", "/registers/.hidden"),
    ],
)
def test_a_dot_segment_is_not_a_register_id(client_for, method, path):
    """A list that lets dots be an id names routes it never meant to name.

    `/registers/../grant` full-matches the grant route and `/registers/..` the
    route that removes a register; whoever normalises the path next — the
    offline service, or anything in front of it — lands the call outside the
    list altogether.
    """
    svc = FakeService(0)
    c = client_for(svc)
    _activate(c)
    r = c.request(method, f"/offline/fiscal{path}", headers=KEY, json={} if method != "DELETE" else None)
    assert r.status_code == 400, r.text
    assert svc.fiscal_calls == []


@pytest.mark.parametrize(
    "path",
    ["/registers/..", "/registers/.", "/registers/../grant", "/registers/./shift", "/registers/../registration"],
)
def test_no_route_pattern_takes_a_dot_segment_as_a_register_id(path):
    """The list is closed on its own, not only because the path guard runs first."""
    from src.routes import offline as offline_routes

    assert not any(pattern.fullmatch(path) for pattern, _ in offline_routes._FISCAL_ALLOWED)


def test_the_path_is_made_safe_where_it_is_pasted_into_the_service_url():
    """The next pattern added to the route list cannot put a dot segment on the wire."""
    with patch("urllib.request.urlopen", side_effect=AssertionError("nothing may be sent")):
        for path in [
            "/registers/../grant",
            "/registers/..",
            "/registers/.",
            "/registers/.hidden",
            "registers/r-1",
            "/registers//r-1",
            "/registers/r-1?product=fitstudiocrm",
            "/registers/r-1\n/grant",
        ]:
            with pytest.raises(ValueError):
                offline_service._call_fiscal(9898, "POST", path, b"{}")
    assert offline_service.safe_fiscal_path("") == ""
    assert offline_service.safe_fiscal_path("/registers/r-1/grant") == "/registers/r-1/grant"


def _post_in_chunks(app, path, chunks, headers):
    """One request whose body arrives in pieces, and how many were asked for.

    The test client hands the whole body over before the app runs, so it
    cannot tell a body refused while it arrives from one buffered and then
    measured. The app is called with a `receive` of our own instead, and what
    it did not ask for is what it never held.
    """
    import asyncio

    asked = {"chunks": 0}
    answers: list[dict] = []

    async def receive():
        if asked["chunks"] >= len(chunks):
            return {"type": "http.disconnect"}
        body = chunks[asked["chunks"]]
        asked["chunks"] += 1
        return {"type": "http.request", "body": body, "more_body": asked["chunks"] < len(chunks)}

    async def send(message):
        answers.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "POST",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "scheme": "http",
        "client": ("127.0.0.1", 50000),
        "server": ("127.0.0.1", 80),
        "headers": headers,
    }
    asyncio.run(app(scope, receive, send))
    status = next(m["status"] for m in answers if m["type"] == "http.response.start")
    return status, asked["chunks"]


def test_a_key_upload_over_the_cap_is_refused_before_the_whole_body_is_read(client_for, home):
    """A cap checked after the body is buffered is not a cap on memory.

    The whole body is in memory by then, and a copy of it again as soon as a
    field is taken out of it — half a gigabyte of either costs the same.
    """
    c = client_for(FakeService(queued=0))
    _activate(c)
    cap = offline_state.FISCAL_KEY_MAX_REQUEST_BYTES
    piece = b"A" * (64 * 1024)
    chunks = [b'{"appid": "bark-01", "fileName": "Key-6.dat", "contentBase64": "']
    chunks += [piece] * (cap * 4 // len(piece))
    chunks += [b'"}']
    status, asked = _post_in_chunks(
        c.app,
        "/offline/fiscal-key",
        chunks,
        [(b"host", b"127.0.0.1"), (b"content-type", b"application/json"), (b"x-api-key", DEFAULT_API_KEY.encode())],
    )
    assert status == 413
    # It was refused while the body was still arriving: the rest was never
    # asked for.
    assert asked * len(piece) < cap + 2 * len(piece), asked
    assert not offline_state.fiscal_keys_folder(PAYLOAD["appid"]).exists()


def test_a_declared_length_over_the_cap_is_refused_without_reading_the_body(client_for, home):
    """A body that says how big it is costs nothing to refuse: it is not read at all."""
    c = client_for(FakeService(queued=0))
    _activate(c)
    status, asked = _post_in_chunks(
        c.app,
        "/offline/fiscal-key",
        [b'{"appid": "bark-01", "fileName": "Key-6.dat", "contentBase64": "AAAA"}'],
        [
            (b"host", b"127.0.0.1"),
            (b"content-type", b"application/json"),
            (b"content-length", str(offline_state.FISCAL_KEY_MAX_REQUEST_BYTES + 1).encode()),
            (b"x-api-key", DEFAULT_API_KEY.encode()),
        ],
    )
    assert status == 413
    assert asked == 0
    assert not offline_state.fiscal_keys_folder(PAYLOAD["appid"]).exists()


def test_the_routes_that_take_a_small_object_have_a_cap_of_their_own(client_for, home):
    from src.routes import offline as offline_routes

    c = client_for(FakeService(queued=0))
    _activate(c)
    oversized = b"A" * (offline_routes.MAX_BODY_BYTES + 1)
    r = c.post("/offline/local-settings", content=oversized, headers={**KEY, "Content-Type": "application/json"})
    assert r.status_code == 413, r.text
    assert r.json()["detail"]["code"] == "body_too_large"


def _fit_copy_without_kind(home, appid="studio-01"):
    """A copy whose `entity` table does not carry `kind`: «no such column»."""
    import sqlite3

    data = home / "offline-fitstudiocrm" / appid / "data"
    data.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(data / "offline.sqlite")
    con.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    con.execute("CREATE TABLE entity (id TEXT PRIMARY KEY, data BLOB NOT NULL)")
    con.execute("CREATE TABLE outbox (id TEXT PRIMARY KEY, status TEXT NOT NULL)")
    con.commit()
    con.close()


@pytest.mark.parametrize(
    "copy_on_disk, code",
    [
        ("a table without the kind column", 200),
        ("documents with no count of unsent ones", 409),
        ("documents the tax service has not got", 409),
    ],
)
def test_a_fit_copy_that_cannot_be_judged_does_not_refuse_the_switch_off_for_good(
    both_for, home, caplog, copy_on_disk, code,
):
    """«I cannot read this» must not mean «forbidden», or the till never goes off.

    The refusal is there for documents the tax service has not got, and it
    stays for them — including documents with no count of unsent ones, which
    is the same rule as on the other product's till. A copy out of which not
    even the document rows can be read is a dependency that cannot be judged,
    and a till whose service never comes up again has nothing but that copy,
    so refusing there leaves no way out at all.
    """
    fit = FakeService(None, port=9899)
    c = both_for(FakeService(0), fit)
    c.post("/offline/activate", json=FIT, headers=KEY)
    if copy_on_disk == "a table without the kind column":
        _fit_copy_without_kind(home)
    else:
        pending = 2 if copy_on_disk == "documents the tax service has not got" else None
        _fiscal_copy(home, docs=2, pending=pending, folder="offline-fitstudiocrm", appid="studio-01")
    with caplog.at_level(logging.WARNING):
        r = c.post("/offline/deactivate?product=fitstudiocrm", headers=KEY)
    assert r.status_code == code, r.text
    if code == 200:
        assert offline_state.active_appid("fitstudiocrm") is None
        # What could not be read is named, so a shop asking about a fiscal
        # number later can be answered.
        assert any("could not be judged" in m for m in caplog.messages), caplog.messages
    else:
        assert offline_state.active_appid("fitstudiocrm") == "studio-01"
        assert fit.stopped == 0


# ---- PET-1728: signing and destructive routes need a paired browser --------

from src.services.fiscal_pairing import verifier_of  # noqa: E402

#: Written out by hand, not read from the manager's table: every route that
#: signs with the shop's key or removes a register's data. A route moved to
#: OPEN in the table no longer matches this list and the check below fails.
PAIRED_ROUTES = [
    ("POST", "/offline/fiscal/lookup"),
    ("DELETE", "/offline/fiscal/registers/r-1"),
    ("POST", "/offline/fiscal/registers/r-1/cashier-key/check"),
    ("POST", "/offline/fiscal/registers/r-1/grant"),
    ("POST", "/offline/fiscal/registers/r-1/device"),
    ("POST", "/offline/fiscal/registers/r-1/return-online"),
    ("POST", "/offline/fiscal/registers/r-1/discard-test-session"),
    ("POST", "/offline/fiscal/registers/r-1/shift"),
    ("POST", "/offline/fiscal/registers/r-1/shift/close"),
    ("POST", "/offline/fiscal/registers/r-1/registration/payer"),
    ("POST", "/offline/fiscal/registers/r-1/registration/submit"),
    ("POST", "/offline/fiscal/registers/r-1/registration/receipt"),
    ("POST", "/offline/fiscal/registers/r-1/registration/refresh"),
    ("DELETE", "/offline/fiscal/registers/r-1/registration/submissions/r-1"),
]
OPEN_ROUTES = [route for route in FORWARDED if route not in PAIRED_ROUTES and route[1] != "/offline/sync"]
OWN_PAGE = {"Origin": "http://localhost:9999", "Host": "localhost:9999"}
SECRET = "a" * 43


def test_every_register_route_is_classified_and_signing_ones_need_a_pairing():
    needs = [need for _, methods in offline_routes._FISCAL_ROUTES for need in methods.values()]
    assert set(needs) == {offline_routes.OPEN, offline_routes.PAIRED}
    in_the_table = {
        (method, "/offline/fiscal" + re.sub(re.escape(offline_routes._REGISTER_ID), "r-1", pattern))
        for pattern, methods in offline_routes._FISCAL_ROUTES
        for method, need in methods.items()
        if need == offline_routes.PAIRED
    }
    assert in_the_table == set(PAIRED_ROUTES)
    assert len(PAIRED_ROUTES) == 14 and len(OPEN_ROUTES) == 7
    assert ("PUT", "/offline/fiscal/registers/r-1") in OPEN_ROUTES


@pytest.fixture
def strict(config):
    config["server"]["enforce_strict_checks"] = True
    return config


def _pair(c, origin=OUR_PAGE, product="petshandler"):
    asked = c.post(
        f"/offline/pairing?product={product}",
        json={"label": "Каса 1", "verifier": verifier_of(SECRET)},
        headers={**KEY, "Origin": origin},
    )
    assert asked.status_code == 200, asked.text
    pending = asked.json()
    approved = c.post(f"/offline/pairing/{pending['id']}/approve", headers={**KEY, **OWN_PAGE})
    assert approved.status_code == 200, approved.text
    return f"{pending['id']}.{SECRET}"


@pytest.mark.parametrize("method, path", PAIRED_ROUTES)
def test_a_signing_route_without_a_pairing_is_refused_before_anything_is_forwarded(strict, client_for, method, path):
    svc, c = _activated(client_for)
    r = _call(c, method, path, {**KEY, "Origin": OUR_PAGE})
    assert r.status_code == 403 and r.json()["detail"]["code"] == "fiscal_pairing_required", r.text
    assert _forwarded(svc) == 0
    header = _pair(c)
    ok = _call(c, method, path, {**KEY, "Origin": OUR_PAGE, "X-Fiscal-Pairing": header})
    assert ok.status_code == 200, ok.text
    assert _forwarded(svc) == 1


@pytest.mark.parametrize("method, path", OPEN_ROUTES)
def test_setup_routes_need_no_pairing(strict, client_for, method, path):
    svc, c = _activated(client_for)
    assert _call(c, method, path, {**KEY, "Origin": OUR_PAGE}).status_code == 200
    assert _forwarded(svc) == 1


def test_with_the_strict_checks_off_an_unpaired_call_goes_through_and_is_logged_once(
    client_for, caplog, monkeypatch,
):
    monkeypatch.setattr(offline_routes, "_WOULD_REFUSE_LOGGED", set())
    svc, c = _activated(client_for)
    caplog.set_level(logging.WARNING, logger="src.routes.offline")
    for _ in range(2):
        r = c.post("/offline/fiscal/registers/r-1/shift/close", json={}, headers={**KEY, "Origin": OUR_PAGE})
        assert r.status_code == 200
    assert _forwarded(svc) == 2
    lines = [m for m in caplog.messages if "would refuse" in m]
    assert len(lines) == 1 and "/shift/close" in lines[0] and "r-1" not in lines[0]


@pytest.mark.parametrize(
    "headers",
    [
        {"Origin": OUR_PAGE},
        {"Origin": "http://localhost:4200", "Host": "localhost:9999"},
        {"Origin": "http://127.0.0.1:9898", "Host": "localhost:9999"},
        {},
    ],
    ids=["product-page", "local-dev-server", "offline-till", "no-origin"],
)
def test_only_the_managers_own_page_approves_a_pairing(client_for, headers):
    _svc, c = _activated(client_for)
    asked = c.post(
        "/offline/pairing", json={"verifier": verifier_of(SECRET)}, headers={**KEY, "Origin": OUR_PAGE},
    ).json()
    r = c.post(f"/offline/pairing/{asked['id']}/approve", headers={**KEY, **headers})
    assert r.status_code == 403, r.text
    waiting = c.post("/offline/pairing-requests", headers={**KEY, **OWN_PAGE}).json()["requests"]
    assert [w["id"] for w in waiting] == [asked["id"]]
    state = c.get(f"/offline/pairing/{asked['id']}", headers={**KEY, "Origin": OUR_PAGE}).json()
    assert state == {"status": "pending"}


def test_a_page_on_this_machine_cannot_ask_for_a_pairing(client_for):
    _svc, c = _activated(client_for)
    r = c.post(
        "/offline/pairing", json={"verifier": verifier_of(SECRET)},
        headers={**KEY, "Origin": "http://localhost:4200"},
    )
    assert r.status_code == 403 and r.json()["detail"]["code"] == "fiscal_pairing_origin_not_allowed"


def test_switching_offline_mode_off_removes_the_pairings_of_that_till(strict, client_for):
    svc, c = _activated(client_for)
    header = _pair(c)
    assert c.post("/offline/deactivate", headers=KEY).status_code == 200
    assert c.post("/offline/activate", json=PAYLOAD, headers=KEY).status_code == 200
    r = c.post(
        "/offline/fiscal/registers/r-1/grant", json={},
        headers={**KEY, "Origin": OUR_PAGE, "X-Fiscal-Pairing": header},
    )
    assert r.status_code == 403 and r.json()["detail"]["code"] == "fiscal_pairing_unknown"
    assert _forwarded(svc) == 0


def test_a_revoke_that_cannot_be_saved_answers_an_error_and_keeps_the_pairing(strict, client_for, monkeypatch):
    svc, c = _activated(client_for)
    header = _pair(c)
    store = c.app.state.fiscal_pairings
    real_save, disk_full = store._save, [True]
    monkeypatch.setattr(store, "_save", lambda: False if disk_full[0] else real_save())
    r = c.delete(f"/offline/pairings/{header.split('.')[0]}", headers={**KEY, **OWN_PAGE})
    assert r.status_code == 500 and r.json()["detail"]["code"] == "fiscal_pairing_save_failed", r.text
    disk_full[0] = False
    ok = c.post(
        "/offline/fiscal/registers/r-1/grant", json={},
        headers={**KEY, "Origin": OUR_PAGE, "X-Fiscal-Pairing": header},
    )
    assert ok.status_code == 200, ok.text
    assert _forwarded(svc) == 1


def _grant(c, header):
    return c.post(
        "/offline/fiscal/registers/r-1/grant", json={},
        headers={**KEY, "Origin": OUR_PAGE, "X-Fiscal-Pairing": header},
    )


def test_a_switch_off_whose_pairing_removal_cannot_be_saved_still_switches_off_and_warns(
    strict, client_for, monkeypatch, caplog,
):
    svc, c = _activated(client_for)
    _pair(c)
    monkeypatch.setattr(c.app.state.fiscal_pairings, "_save", lambda: False)
    caplog.set_level(logging.WARNING, logger="src.routes.offline")
    r = c.post("/offline/deactivate", headers=KEY)
    assert r.status_code == 200, r.text
    assert offline_state.active_appid("petshandler") is None
    assert any("browser pairings could not be removed" in m for m in caplog.messages), caplog.messages


def test_switching_on_again_drops_a_pairing_a_failed_switch_off_left_behind(strict, client_for, monkeypatch):
    svc, c = _activated(client_for)
    header = _pair(c)
    store = c.app.state.fiscal_pairings
    real_save, disk_full = store._save, [True]
    monkeypatch.setattr(store, "_save", lambda: False if disk_full[0] else real_save())
    assert c.post("/offline/deactivate", headers=KEY).status_code == 200
    # Still unsaved: switching on is refused and offline mode stays off.
    refused = c.post("/offline/activate", json=PAYLOAD, headers=KEY)
    assert refused.status_code == 500 and refused.json()["detail"]["code"] == "fiscal_pairing_save_failed"
    assert offline_state.active_appid("petshandler") is None
    disk_full[0] = False
    assert c.post("/offline/activate", json=PAYLOAD, headers=KEY).status_code == 200
    r = _grant(c, header)
    assert r.status_code == 403 and r.json()["detail"]["code"] == "fiscal_pairing_unknown", r.text
    assert _forwarded(svc) == 0


def test_an_activation_sent_again_while_on_keeps_the_pairings(strict, client_for):
    svc, c = _activated(client_for)
    header = _pair(c)
    assert c.post("/offline/activate", json=PAYLOAD, headers=KEY).status_code == 200
    assert _grant(c, header).status_code == 200
    assert _forwarded(svc) == 1


def test_the_dashboard_cannot_be_framed(client_for):
    c = client_for(FakeService(0))
    r = c.get("/")
    assert r.headers["x-frame-options"] == "DENY"
    assert "frame-ancestors 'none'" in r.headers["content-security-policy"]
