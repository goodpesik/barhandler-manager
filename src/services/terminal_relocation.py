"""Find a registered network terminal again after its address has changed.

PET-1759. A terminal on a network with DHCP may get a new address after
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
import ipaddress
import logging
import time
from dataclasses import dataclass
from typing import Callable, Dict, Iterable, Optional

from src.devices.terminal_registry import TerminalRegistry
from src.services.device_address import is_local_device_ip
from src.models.terminal import TerminalDescriptor, TerminalTransport

logger = logging.getLogger(__name__)

#: The whole sweep for one terminal, probes included. A payment or a check
#: is waiting on it.
SWEEP_BUDGET_S = 15.0
#: Least time between two sweeps for one terminal that nobody asked for.
AUTO_SWEEP_INTERVAL_S = 60.0
#: Extra wait on top of a sweep budget before the caller stops waiting for
#: the sweep thread, which only checks its budget between steps.
SWEEP_GRACE_S = 2.0
#: Inside a card charge or refund, the failed first attempt plus the lookup
#: end within this many seconds from the start of the operation. The till
#: is waiting on the payment: fit and bar give the whole charge 120 s, and
#: the cardholder needs most of that at the terminal.
PAYMENT_LOOKUP_DEADLINE_S = 20.0
#: Inside a payment, a lookup with less time than this left is not started:
#: a sweep that short would rarely reach the probes.
MIN_PAYMENT_SWEEP_S = 4.0


OUTCOME_MOVED = "moved"
OUTCOME_UNCHANGED = "unchanged"
OUTCOME_NOT_FOUND = "not_found"
OUTCOME_NO_SERIAL = "no_serial"
OUTCOME_NOT_NETWORK = "not_network"
OUTCOME_SWEPT_RECENTLY = "swept_recently"
OUTCOME_FAILED = "failed"
OUTCOME_TERMINAL_BUSY = "busy"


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


def payment_sweep_budget(elapsed_s: float) -> Optional[float]:
    """Seconds a lookup inside a payment may take after the first attempt
    took `elapsed_s`, or None when too little is left to start one."""
    left = min(SWEEP_BUDGET_S, PAYMENT_LOOKUP_DEADLINE_S - elapsed_s)
    return left if left >= MIN_PAYMENT_SWEEP_S else None


def _ipv4(host: str) -> Optional[ipaddress.IPv4Address]:
    try:
        return ipaddress.IPv4Address(host)
    except (ipaddress.AddressValueError, ValueError):
        return None


def _same_or_unreported(stored: Optional[str], found: Optional[str]) -> bool:
    return not stored or not found or stored.strip().casefold() == found.strip().casefold()


def refusal_reason(
    candidate: TerminalDescriptor,
    stored: TerminalDescriptor,
    local_subnets: Iterable[ipaddress.IPv4Network],
) -> Optional[str]:
    """Why the registration may not move to `candidate`, or None if it may.

    A move is allowed into a private (RFC 1918) address, never into the
    shared address space 100.64.0.0/10 (`device_address`, `manual=False`),
    in the /24 of the stored address or of a local interface, and into the loopback only from
    a loopback address (a terminal emulator on this machine). A model or
    kind the protocol reports must be the stored one.
    """
    host = _ipv4(candidate.network.host)
    stored_host = _ipv4(stored.network.host)
    if host is None or stored_host is None:
        return "not an IPv4 address"
    if host.is_loopback:
        address_allowed = stored_host.is_loopback
    else:
        # A public address is never a terminal of the shop's own network, and
        # an answer from there is not trusted with money. An automatic move
        # stays inside RFC 1918: 100.64.0.0/10 is carrier space that may hold
        # other customers' devices, so it is accepted only when typed by hand.
        neighbourhoods = [ipaddress.ip_network(f"{stored_host}/24", strict=False)]
        neighbourhoods.extend(local_subnets)
        address_allowed = is_local_device_ip(
            host, allow_loopback=False, manual=False,
        ) and any(
            host in net for net in neighbourhoods
        )
    if not address_allowed:
        return (
            "the address is not a private one in the stored address's /24 or "
            "a local interface /24 (or a loopback reached from a loopback)"
        )
    if not _same_or_unreported(stored.model, candidate.model):
        return f"it reports model {candidate.model!r}, the stored one is {stored.model!r}"
    # The model stores enum values as plain strings.
    stored_kind = getattr(stored.kind, "value", stored.kind)
    found_kind = getattr(candidate.kind, "value", candidate.kind)
    if not _same_or_unreported(stored_kind, found_kind):
        return f"it is a {found_kind} terminal, the stored one is {stored_kind}"
    return None


def _interface_subnets() -> list:
    from src.devices.scan import _local_subnets

    return _local_subnets()


def sweep_for_terminal(port: int, adapter_cls: type, budget_s: float) -> list:
    """Every terminal answering on `port` in the local subnets, probed with
    `adapter_cls`. Blocking: run it off the event loop."""
    from src.devices.scan import discover_network_terminals

    return discover_network_terminals(
        budget_s=budget_s, port_adapters={port: [adapter_cls]},
    )


def _numeric_host(descriptor: TerminalDescriptor) -> tuple:
    host = _ipv4(descriptor.network.host)
    return (0, int(host), "") if host is not None else (1, 0, descriptor.network.host)


def pick_by_serial(
    found: list, serial: str, port: int, stored_host: Optional[str] = None,
) -> Optional[TerminalDescriptor]:
    """The descriptor of the terminal with this serial number on this port.

    Two answers with the same serial at different addresses (a terminal
    caught between two leases) keep the stored address when it is one of
    them; otherwise the lowest address wins, compared as a number, so the
    same sweep always gives the same answer.
    """
    matches = sorted(
        (
            d for d in found
            if d.serial == serial and d.network is not None
            and d.network.port == port
        ),
        key=lambda d: (d.network.host != stored_host, _numeric_host(d)),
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
        local_subnets: Callable[[], list] = _interface_subnets,
    ) -> None:
        self._sweep = sweep
        self._local_subnets = local_subnets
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
        budget_s: Optional[float] = None,
    ) -> Relocation:
        """Look for the terminal by its serial number and move its
        registration to where it answers.

        `asked` is true when the operator pressed the refresh-address
        button: the sweep then runs even if one ran a moment ago.
        `budget_s` shortens the sweep for a caller with less time (a
        payment). Raises `UnknownTerminal` for an id nobody registered.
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
            budget = self._budget_s if budget_s is None else min(budget_s, self._budget_s)
            return await self._sweep_and_move(registry, terminal_id, asked, budget)

    def _allowed_matches(
        self, found: list, descriptor: TerminalDescriptor,
    ) -> list:
        """The answers with this terminal's serial on its port that the
        registration may move to; each refused one is logged with why."""
        port = descriptor.network.port
        stored_host = descriptor.network.host
        subnets: Optional[list] = None
        allowed = []
        for candidate in found:
            same_terminal = (
                candidate.serial == descriptor.serial
                and candidate.network is not None
                and candidate.network.port == port
            )
            if not same_terminal:
                continue
            if candidate.network.host == stored_host:
                allowed.append(candidate)
                continue
            if subnets is None:
                try:
                    subnets = list(self._local_subnets())
                except Exception as exc:  # noqa: BLE001 — the stored /24 still counts
                    logger.warning("local subnets could not be read: %s", exc)
                    subnets = []
            reason = refusal_reason(candidate, descriptor, subnets)
            if reason is None:
                allowed.append(candidate)
                continue
            logger.warning(
                "terminal %s (s/n %s): an answer with its serial number at %s "
                "is not trusted and the registration is not moved there: %s",
                descriptor.id, descriptor.serial, candidate.network.host, reason,
            )
        return allowed

    async def _sweep_and_move(
        self, registry: TerminalRegistry, terminal_id: str, asked: bool,
        budget_s: float,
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
            found = await asyncio.wait_for(
                asyncio.to_thread(sweep, port, adapter_cls, budget_s),
                timeout=budget_s + SWEEP_GRACE_S,
            )
        except Exception as exc:  # noqa: BLE001 — a failed lookup changes nothing
            logger.warning(
                "terminal %s: the lookup by serial number failed, the stored "
                "address %s stays: %s",
                terminal_id, previous, exc,
            )
            return Relocation(OUTCOME_FAILED, terminal_id, previous)
        registry.note_serials_seen(found)
        match = pick_by_serial(
            self._allowed_matches(found, descriptor), descriptor.serial, port,
            stored_host=descriptor.network.host,
        )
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
