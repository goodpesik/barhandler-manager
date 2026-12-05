"""Shared fixtures.

The whole test suite runs against an in-process FastAPI app — no
sockets, no real USB. `client` uses FastAPI's `TestClient` (which
wraps `httpx`) so each test gets an isolated lifespan: the printer
registry loads from a tmp_path-backed `printers.json` and discovery
returns whatever the test stubs out.
"""

from __future__ import annotations

from pathlib import Path
from typing import Iterator
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from src.constants import DEFAULT_API_KEY
from src.server import create_app


@pytest.fixture(autouse=True)
def testclient_host_is_local():
    """TestClient sends `Host: testserver`; the manager refuses any Host that
    is not this machine. Count TestClient's name as local for the suite —
    the Host check itself is tested with explicit foreign Host headers.

    Uses its own patcher, not the `monkeypatch` fixture: an autouse fixture
    that requests `monkeypatch` sets it up before `client`, so a test that
    monkeypatches something `client` already patched would restore
    `client`'s mock after `client` has gone, leaking it into later tests."""
    from src.services import local_host_guard
    with pytest.MonkeyPatch.context() as patcher:
        patcher.setattr(
            local_host_guard, "LOCAL_HOST_NAMES",
            local_host_guard.LOCAL_HOST_NAMES | {"testserver"},
        )
        yield


@pytest.fixture(autouse=True)
def loopback_devices_allowed():
    """The emulator round trips register devices at 127.0.0.1, which the
    manager allows only with the emulator/test opt-in. Tests of the refusal
    remove it with `monkeypatch.delenv`."""
    from src.services.device_address import LOOPBACK_OPT_IN_ENV
    with pytest.MonkeyPatch.context() as patcher:
        patcher.setenv(LOOPBACK_OPT_IN_ENV, "1")
        yield


@pytest.fixture(autouse=True)
def no_lan_sweep_for_moved_terminals():
    """A terminal that fails with nothing sent is looked up in the local
    subnets (PET-1759). The suite opens no sockets on the LAN, so that
    sweep finds nothing unless a test supplies its own."""
    with patch(
        "src.services.terminal_relocation.sweep_for_terminal", return_value=[],
    ) as sweep:
        yield sweep


@pytest.fixture
def auth_headers() -> dict:
    """Send the real product handshake on every authenticated call —
    keeps tests honest about which routes are gated."""
    return {"X-Api-Key": DEFAULT_API_KEY}


@pytest.fixture
def tmp_registry(tmp_path: Path) -> Path:
    """Isolated `printers.json` per test so state doesn't bleed."""
    return tmp_path / "printers.json"


@pytest.fixture
def tmp_terminal_registry(tmp_path: Path) -> Path:
    """Isolated `terminals.json` per test."""
    return tmp_path / "terminals.json"


@pytest.fixture
def config(tmp_registry: Path, tmp_terminal_registry: Path, tmp_path: Path) -> dict:
    return {
        "server": {
            "port": 9999,
            "registry_path": str(tmp_registry),
            "terminal_registry_path": str(tmp_terminal_registry),
            # PET-1087 — the work journal and the device settings the app keeps
            # on the station. Per-test paths: the defaults are the install
            # folder, and a test has no business writing there.
            "journal_path": str(tmp_path / "work-journal.json"),
            "station_settings_path": str(tmp_path / "app-settings.json"),
            # Whether the client app offers offline mode — per test too.
            "offline_offer_path": str(tmp_path / "offline-offer.json"),
            # PET-1304 — the keys of the card operations already started. Per
            # test as well: a claim leaking between tests would refuse a
            # charge that nothing had started.
            "charge_claims_path": str(tmp_path / "charge-claims.json"),
            "printec_recovery_path": str(tmp_path / "printec-recovery.json"),
            # PET-1728 — the browsers paired for fiscal signing, per test.
            "fiscal_pairings_path": str(tmp_path / "fiscal-pairings.json"),
        },
    }


@pytest.fixture
def client(config: dict) -> Iterator[TestClient]:
    """Mount the app in-process with USB / LAN / BT discovery stubbed
    out — every test that needs discovered devices supplies them via
    `monkeypatch` on `src.devices.scan.discover_*`."""
    with patch("src.devices.scan.discover_usb", return_value=[]), \
         patch("src.devices.scan.discover_network", return_value=[]), \
         patch("src.devices.scan.discover_bluetooth", return_value=[]):
        app = create_app(config)
        with TestClient(app) as c:
            yield c
