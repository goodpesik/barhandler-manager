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
    OUTCOME_FAILED,
    OUTCOME_MOVED,
    OUTCOME_NO_SERIAL,
    OUTCOME_NOT_FOUND,
    OUTCOME_SWEPT_RECENTLY,
    OUTCOME_UNCHANGED,
    TerminalRelocator,
    payment_sweep_budget,
    pick_by_serial,
    sweep_for_terminal,
)
from src.services.terminals.ssi import SSITerminalAdapter

SERIAL = "VG20014861"


def _at(
    host: str, serial: str | None = SERIAL, port: int = 3000,
    model: str | None = None, kind: TerminalKind = TerminalKind.generic_ssi,
) -> TerminalDescriptor:
    return TerminalDescriptor(
        id=make_network_terminal_id(host, port, serial),
        transport=TerminalTransport.network,
        label=f"Verifone X990 @ {host}",
        kind=kind,
        model=model,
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
    relocator = TerminalRelocator(sweep=sweeps, local_subnets=lambda: [])

    relocation = asyncio.run(relocator.relocate(registry, terminal_id, asked=True))

    assert relocation.outcome == OUTCOME_MOVED
    assert relocation.address == "10.0.0.22:3000"
    assert registry.get_registration(terminal_id).descriptor.network.host == "10.0.0.22"


@pytest.mark.parametrize("candidate", [
    _at("203.0.113.7", model="Verifone X990"),  # public
    _at("100.64.9.9", model="Verifone X990"),  # hotspot space, no /24 of ours
    _at("127.0.0.1", model="Verifone X990"),  # loopback from a LAN address
    _at("10.9.9.9", model="Verifone X990"),  # private, but no /24 of ours
    _at("192.168.1.20", model="Ingenico Move/5000"),  # another model
    _at("192.168.1.21", model="Verifone X990", kind=TerminalKind.mono_pos),
], ids=["public", "foreign-hotspot", "loopback", "foreign-private", "model", "kind"])
def test_an_answer_with_the_serial_from_an_untrusted_place_moves_nothing(
    tmp_path: Path, candidate: TerminalDescriptor,
) -> None:
    """Serial is only a claim of whoever answers. Money follows the
    registration, so it moves only to a private address next to us, and
    only to a terminal reporting the same model and kind."""
    registry = _registry_with(tmp_path, _at("192.168.1.10", model="Verifone X990"))
    terminal_id = registry.first().descriptor.id
    relocator = TerminalRelocator(
        sweep=_Sweeps([candidate]),
        local_subnets=lambda: [
            ipaddress.ip_network("192.168.1.0/24"),
            ipaddress.ip_network("100.64.3.0/24"),
            ipaddress.ip_network("203.0.113.0/24"),
        ],
    )

    relocation = asyncio.run(relocator.relocate(registry, terminal_id, asked=True))

    assert relocation.outcome == OUTCOME_NOT_FOUND
    assert registry.get_registration(terminal_id).descriptor.network.host == "192.168.1.10"


@pytest.mark.parametrize("found, interface", [
    ("192.168.43.7", "192.168.43.0/24"),
    ("100.64.3.9", "100.64.3.0/24"),  # a hotspot in the shared address space
], ids=["private", "hotspot"])
def test_a_terminal_moved_to_another_local_interface_subnet_is_followed(
    tmp_path: Path, found: str, interface: str,
) -> None:
    """The hotspot of the same machine: a local /24 of a local interface,
    not the stored one, with the model unreported by the answer."""
    registry = _registry_with(tmp_path, _at("192.168.1.10", model="Verifone X990"))
    terminal_id = registry.first().descriptor.id
    relocator = TerminalRelocator(
        sweep=_Sweeps([_at(found)]),
        local_subnets=lambda: [ipaddress.ip_network(interface)],
    )

    relocation = asyncio.run(relocator.relocate(registry, terminal_id, asked=True))

    assert relocation.outcome == OUTCOME_MOVED
    assert relocation.address == f"{found}:3000"


def test_the_stored_address_is_kept_while_it_still_answers_with_the_serial(
    tmp_path: Path,
) -> None:
    registry = _registry_with(tmp_path, _at("10.0.0.10"))
    terminal_id = registry.first().descriptor.id
    relocator = TerminalRelocator(
        sweep=_Sweeps([_at("10.0.0.9"), _at("10.0.0.10"), _at("10.0.0.100")]),
        local_subnets=lambda: [],
    )

    relocation = asyncio.run(relocator.relocate(registry, terminal_id, asked=True))

    assert relocation.outcome == OUTCOME_UNCHANGED
    assert registry.get_registration(terminal_id).descriptor.network.host == "10.0.0.10"


def test_of_two_new_addresses_the_numerically_lowest_wins() -> None:
    picked = pick_by_serial([_at("10.0.0.100"), _at("10.0.0.9")], SERIAL, 3000)

    assert picked.network.host == "10.0.0.9"


def test_a_lookup_inside_a_payment_gets_only_what_is_left_of_the_deadline() -> None:
    assert payment_sweep_budget(0.0) == 15.0
    assert payment_sweep_budget(15.0) == 5.0
    assert payment_sweep_budget(16.5) is None


def test_a_sweep_that_overruns_its_budget_is_not_waited_for(
    tmp_path: Path, monkeypatch,
) -> None:
    import time as real_time

    from src.services import terminal_relocation

    monkeypatch.setattr(terminal_relocation, "SWEEP_GRACE_S", 0.1)
    registry = _registry_with(tmp_path, _at("10.0.0.10"))
    budgets: list[float] = []

    def slow_sweep(port: int, adapter_cls: type, budget_s: float) -> list:
        budgets.append(budget_s)
        real_time.sleep(1.0)
        return [_at("10.0.0.11")]

    relocator = TerminalRelocator(sweep=slow_sweep, local_subnets=lambda: [])

    async def run():
        # Timed inside the loop: asyncio.run itself waits for the thread.
        started = real_time.monotonic()
        relocation = await relocator.relocate(
            registry, registry.first().descriptor.id, asked=True, budget_s=0.2,
        )
        return relocation, real_time.monotonic() - started

    relocation, waited = asyncio.run(run())

    assert waited < 0.9
    assert budgets == [0.2]
    assert relocation.outcome == OUTCOME_FAILED
    assert registry.first().descriptor.network.host == "10.0.0.10"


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
