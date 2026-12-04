"""A terminal whose address moved is found again by its serial number
(PET-1759): the lookup itself, and the field case end to end against the
SSI emulator answering at a new address."""

from __future__ import annotations

import asyncio
import ipaddress
import queue
import threading
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from emulator.base_terminal import DEFAULT_MERCHANT_ID, EmulatorServer, Pending
from emulator.ssi_terminal import SSITerminalEmulator
from src.devices.terminal_registry import TerminalRegistry
from src.models.terminal import (
    TerminalDescriptor,
    TerminalKind,
    TerminalNetworkAddress,
    TerminalRegistrationRequest,
    TerminalTransport,
    make_network_terminal_id,
)
from src.server import create_app
from src.services.terminal_relocation import (
    OUTCOME_MOVED,
    OUTCOME_NO_SERIAL,
    OUTCOME_SWEPT_RECENTLY,
    TerminalRelocator,
    sweep_for_terminal,
)
from src.services.terminals.ssi import SSITerminalAdapter

SERIAL = "VG20014861"


def _at(host: str, serial: str | None = SERIAL, port: int = 3000) -> TerminalDescriptor:
    return TerminalDescriptor(
        id=make_network_terminal_id(host, port, serial),
        transport=TerminalTransport.network,
        label=f"Verifone X990 @ {host}",
        kind=TerminalKind.generic_ssi,
        serial=serial,
        network=TerminalNetworkAddress(host=host, port=port),
    )


def _registry_with(tmp_path: Path, descriptor: TerminalDescriptor) -> TerminalRegistry:
    registry = TerminalRegistry(path=tmp_path / "terminals.json")
    registry.remember_descriptors([descriptor])
    registry.register(TerminalRegistrationRequest(id=descriptor.id))
    return registry


class _Sweeps:
    """A sweep stub that counts its calls and answers `found`."""

    def __init__(self, found: list) -> None:
        self.found = found
        self.calls: list[int] = []

    def __call__(self, port: int, adapter_cls: type, budget_s: float) -> list:
        self.calls.append(port)
        return self.found


def test_an_unasked_lookup_is_not_repeated_within_the_interval_but_an_asked_one_is(
    tmp_path: Path,
) -> None:
    registry = _registry_with(tmp_path, _at("10.0.0.10"))
    terminal_id = registry.first().descriptor.id
    sweeps = _Sweeps([])
    now = [1000.0]
    relocator = TerminalRelocator(sweep=sweeps, clock=lambda: now[0], auto_interval_s=60)

    async def run() -> list[str]:
        outcomes = [(await relocator.relocate(registry, terminal_id, asked=False)).outcome]
        now[0] += 59
        outcomes.append((await relocator.relocate(registry, terminal_id, asked=False)).outcome)
        outcomes.append((await relocator.relocate(registry, terminal_id, asked=True)).outcome)
        now[0] += 61
        outcomes.append((await relocator.relocate(registry, terminal_id, asked=False)).outcome)
        return outcomes

    outcomes = asyncio.run(run())

    assert outcomes[1] == OUTCOME_SWEPT_RECENTLY
    assert len(sweeps.calls) == 3


def test_a_terminal_without_a_serial_number_is_never_swept_for(tmp_path: Path) -> None:
    registry = _registry_with(tmp_path, _at("10.0.0.10", serial=None))
    sweeps = _Sweeps([_at("10.0.0.11", serial=None)])
    relocator = TerminalRelocator(sweep=sweeps)

    relocation = asyncio.run(
        relocator.relocate(registry, registry.first().descriptor.id, asked=True),
    )

    assert relocation.outcome == OUTCOME_NO_SERIAL
    assert sweeps.calls == []
    assert registry.first().descriptor.network.host == "10.0.0.10"


def test_only_the_same_serial_on_the_same_port_moves_the_registration(
    tmp_path: Path,
) -> None:
    registry = _registry_with(tmp_path, _at("10.0.0.10"))
    terminal_id = registry.first().descriptor.id
    sweeps = _Sweeps([
        _at("10.0.0.20", serial="OTHER-SERIAL"),
        _at("10.0.0.21", port=2000),
        _at("10.0.0.22"),
    ])
    relocator = TerminalRelocator(sweep=sweeps)

    relocation = asyncio.run(relocator.relocate(registry, terminal_id, asked=True))

    assert relocation.outcome == OUTCOME_MOVED
    assert relocation.address == "10.0.0.22:3000"
    assert registry.get_registration(terminal_id).descriptor.network.host == "10.0.0.22"


# ---------- the field case against the SSI emulator ----------


def _auto_approve(decisions: "queue.Queue[Pending]") -> threading.Event:
    stop = threading.Event()

    def run() -> None:
        while not stop.is_set():
            try:
                pending = decisions.get(timeout=0.1)
            except queue.Empty:
                continue
            pending.decision = "a"
            pending.event.set()

    threading.Thread(target=run, daemon=True).start()
    return stop


def test_a_terminal_that_comes_back_at_a_new_address_charges_checks_and_refreshes(
    config: dict, auth_headers: dict, no_lan_sweep_for_moved_terminals,
) -> None:
    """Every 127.0.0.x is this machine on Linux, so one emulator moved from
    one to the next is a terminal on a hotspot getting a new lease. The
    sweep is the real discovery code over 127.0.0.0/29 on the emulator's
    port; nothing of it is stubbed but the list of local subnets."""
    decisions: "queue.Queue[Pending]" = queue.Queue()
    emulator = SSITerminalEmulator(
        decisions=decisions, serial=SERIAL, model="Verifone X990 Pro+",
    )
    server = EmulatorServer("127.0.0.2", 0, emulator)
    try:
        server.start()
    except OSError as exc:  # pragma: no cover — no 127.0.0.2 on this host
        pytest.skip(f"127.0.0.2 cannot be bound here: {exc}")
    if server._server is None:  # pragma: no cover — bind failed in the thread
        server.stop()
        pytest.skip("127.0.0.2 cannot be bound here")
    stop = _auto_approve(decisions)
    # Imported above, before the suite's own stub replaced it.
    no_lan_sweep_for_moved_terminals.side_effect = sweep_for_terminal
    try:
        with patch(
            "src.devices.scan._local_subnets",
            return_value=[ipaddress.ip_network("127.0.0.0/29")],
        ), TestClient(create_app(config)) as client:
            descriptor = asyncio.run(SSITerminalAdapter.probe("127.0.0.2", server.port))
            assert descriptor is not None and descriptor.serial == SERIAL
            client.app.state.terminal_registry.remember_descriptors([descriptor])
            client.post("/terminal/register", headers=auth_headers, json={
                "id": descriptor.id, "default_merchant_id": DEFAULT_MERCHANT_ID,
            })
            # The automatic lookup runs once a minute at most; «Оновити
            # адресу» right after one still runs.
            now = [0.0]
            client.app.state.terminal_relocator = TerminalRelocator(clock=lambda: now[0])

            server.move("127.0.0.3")
            charged = client.post(
                f"/terminal/charge?terminal_id={descriptor.id}", headers=auth_headers,
                json={"amount_kopecks": 24500, "transaction_uid": "pet-card:moved"},
            )
            after_charge = client.get("/terminal", headers=auth_headers).json()

            server.move("127.0.0.4")
            now[0] += 61
            checked = client.post(f"/terminal/{descriptor.id}/ping", headers=auth_headers)

            server.move("127.0.0.5")
            refreshed = client.post(
                f"/terminal/{descriptor.id}/refresh-address", headers=auth_headers,
            )
    finally:
        stop.set()
        server.stop()

    assert charged.status_code == 200, charged.text
    assert charged.json()["result"]["status"] == "ok"
    moved = after_charge["terminals"][0]
    assert moved["descriptor"]["id"] == descriptor.id
    assert moved["descriptor"]["network"]["host"] == "127.0.0.3"
    assert checked.json()["ok"] is True
    assert checked.json()["address_updated"]["to"].startswith("127.0.0.4:")
    assert refreshed.json()["outcome"] == OUTCOME_MOVED
    assert refreshed.json()["terminal"]["descriptor"]["network"]["host"] == "127.0.0.5"
    assert refreshed.json()["terminal"]["previous_hosts"] == [
        "127.0.0.2", "127.0.0.3", "127.0.0.4",
    ]
