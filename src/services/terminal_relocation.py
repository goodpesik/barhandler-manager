"""Find a registered network terminal again after its address has changed.

PET-1759. A terminal on a mobile hotspot gets a new address from DHCP after
every reconnect. Its id survives the move (it is built from the serial
number, PET-1304), but the address in the registration does not, so every
call goes to an address nobody answers on until the terminal is deleted and
added again.

When a terminal with a known serial number does not answer at its stored
address, the local subnets are swept on the port it is registered on, with
its own protocol, for the same serial number; a match moves the registration
to the new address. The sweep is the discovery code itself, held to
`SWEEP_BUDGET_S`. A sweep the operator did not ask for runs at most once per
`AUTO_SWEEP_INTERVAL_S` for one terminal, so a terminal that is simply
switched off does not cost a sweep on every call made to it.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Callable, Dict, Optional

from src.devices.terminal_registry import TerminalRegistry
from src.models.terminal import TerminalDescriptor, TerminalTransport

logger = logging.getLogger(__name__)

#: The whole sweep for one terminal, probes included. A payment or a check
#: is waiting on it.
SWEEP_BUDGET_S = 15.0
#: Least time between two sweeps for one terminal that nobody asked for.
AUTO_SWEEP_INTERVAL_S = 60.0

OUTCOME_MOVED = "moved"
OUTCOME_UNCHANGED = "unchanged"
OUTCOME_NOT_FOUND = "not_found"
OUTCOME_NO_SERIAL = "no_serial"
OUTCOME_NOT_NETWORK = "not_network"
OUTCOME_SWEPT_RECENTLY = "swept_recently"
OUTCOME_FAILED = "failed"


@dataclass(frozen=True)
class Relocation:
    """What a lookup did. Addresses are `host:port`."""

    outcome: str
    terminal_id: str
    previous_address: Optional[str] = None
    address: Optional[str] = None


def _address(descriptor: TerminalDescriptor) -> Optional[str]:
    net = descriptor.network
    return f"{net.host}:{net.port}" if net is not None else None


def sweep_for_terminal(port: int, adapter_cls: type, budget_s: float) -> list:
    """Every terminal answering on `port` in the local subnets, probed with
    `adapter_cls`. Blocking: run it off the event loop."""
    from src.devices.scan import discover_network_terminals

    return discover_network_terminals(
        budget_s=budget_s, port_adapters={port: [adapter_cls]},
    )


def pick_by_serial(
    found: list, serial: str, port: int,
) -> Optional[TerminalDescriptor]:
    """The descriptor of the terminal with this serial number on this port.

    Two answers with the same serial at different addresses (a terminal
    caught between two leases) are told apart by address so the same sweep
    always gives the same answer.
    """
    matches = sorted(
        (
            d for d in found
            if d.serial == serial and d.network is not None
            and d.network.port == port
        ),
        key=lambda d: d.network.host,
    )
    if len(matches) > 1:
        logger.warning(
            "terminal s/n %s answers at %d addresses on port %d (%s); "
            "taking %s",
            serial, len(matches), port,
            [m.network.host for m in matches], matches[0].network.host,
        )
    return matches[0] if matches else None


class TerminalRelocator:
    """Runs the lookup, one at a time per terminal, and remembers when."""

    def __init__(
        self,
        sweep: Optional[Callable[[int, type, float], list]] = None,
        clock: Callable[[], float] = time.monotonic,
        budget_s: float = SWEEP_BUDGET_S,
        auto_interval_s: float = AUTO_SWEEP_INTERVAL_S,
    ) -> None:
        self._sweep = sweep
        self._clock = clock
        self._budget_s = budget_s
        self._auto_interval_s = auto_interval_s
        self._last_sweep: Dict[str, float] = {}
        self._locks: Dict[str, asyncio.Lock] = {}

    def _swept_recently(self, terminal_id: str) -> bool:
        last = self._last_sweep.get(terminal_id)
        return last is not None and self._clock() - last < self._auto_interval_s

    async def relocate(
        self, registry: TerminalRegistry, terminal_id: str, *, asked: bool,
    ) -> Relocation:
        """Look for the terminal by its serial number and move its
        registration to where it answers.

        `asked` is true when the operator pressed «Оновити адресу»: the
        sweep then runs even if one ran a moment ago. Raises
        `UnknownTerminal` for an id nobody registered.
        """
        reg = registry.get_registration(terminal_id)
        descriptor = reg.descriptor
        terminal_id = descriptor.id
        on_network = (
            descriptor.transport == TerminalTransport.network
            and descriptor.network is not None
        )
        if not on_network:
            return Relocation(OUTCOME_NOT_NETWORK, terminal_id)
        previous = _address(descriptor)
        if not descriptor.serial:
            logger.info(
                "terminal %s at %s has no serial number on record, so it "
                "cannot be looked up at another address; add it again from "
                "a scan to have it followed",
                terminal_id, previous,
            )
            return Relocation(OUTCOME_NO_SERIAL, terminal_id, previous)
        lock = self._locks.setdefault(terminal_id, asyncio.Lock())
        async with lock:
            if not asked and self._swept_recently(terminal_id):
                logger.info(
                    "terminal %s (s/n %s) not answering at %s; not swept "
                    "again, the last sweep for it was under %.0fs ago",
                    terminal_id, descriptor.serial, previous,
                    self._auto_interval_s,
                )
                return Relocation(OUTCOME_SWEPT_RECENTLY, terminal_id, previous)
            self._last_sweep[terminal_id] = self._clock()
            return await self._sweep_and_move(registry, terminal_id, asked)

    async def _sweep_and_move(
        self, registry: TerminalRegistry, terminal_id: str, asked: bool,
    ) -> Relocation:
        reg = registry.get_registration(terminal_id)
        descriptor = reg.descriptor
        previous = _address(descriptor)
        port = descriptor.network.port
        adapter_cls = registry.adapter_class(terminal_id)
        logger.info(
            "terminal %s (s/n %s) looked up by serial number on port %d "
            "(stored address %s, %s)",
            terminal_id, descriptor.serial, port, previous,
            "asked by the operator" if asked else "it did not answer there",
        )
        sweep = self._sweep or sweep_for_terminal
        try:
            found = await asyncio.to_thread(sweep, port, adapter_cls, self._budget_s)
        except Exception as exc:  # noqa: BLE001 — a failed lookup changes nothing
            logger.warning(
                "terminal %s: the lookup by serial number failed, the stored "
                "address %s stays: %s",
                terminal_id, previous, exc,
            )
            return Relocation(OUTCOME_FAILED, terminal_id, previous)
        registry.note_serials_seen(found)
        match = pick_by_serial(found, descriptor.serial, port)
        if match is None:
            logger.warning(
                "terminal %s (s/n %s) not found on port %d in the local "
                "subnets; the stored address %s stays",
                terminal_id, descriptor.serial, port, previous,
            )
            return Relocation(OUTCOME_NOT_FOUND, terminal_id, previous)
        address = _address(match)
        if match.network.host == descriptor.network.host:
            logger.info(
                "terminal %s (s/n %s) answers at its stored address %s",
                terminal_id, descriptor.serial, previous,
            )
            return Relocation(OUTCOME_UNCHANGED, terminal_id, previous, address)
        try:
            registry.move_to_address(terminal_id, match)
        except Exception as exc:  # noqa: BLE001 — same as above
            logger.warning(
                "terminal %s (s/n %s) found at %s, but the registration could "
                "not be stored; it stays at %s: %s",
                terminal_id, descriptor.serial, address, previous, exc,
            )
            return Relocation(OUTCOME_FAILED, terminal_id, previous, address)
        logger.info(
            "terminal %s (s/n %s) moved from %s to %s: found by its serial "
            "number, the registration now points at the new address",
            terminal_id, descriptor.serial, previous, address,
        )
        return Relocation(OUTCOME_MOVED, terminal_id, previous, address)
